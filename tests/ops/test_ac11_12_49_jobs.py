"""AC-11: ask job。AC-12: 手動 improve job と停止。"""
from __future__ import annotations

import concurrent.futures
import threading
import time

import pytest

from agentic_fx.ops import ErrorCode, OpsError
from agentic_fx.ops.contracts import ShellCaller
from agentic_fx.ops.jobs import JobRegistry, JobState
from agentic_fx.ops.service import OpsLimits

from .conftest import APPROVER, OPERATOR, digest_of, hold_plugin_lock, wait_job


class _Slot:
    """mission slot の原子的受理を模す。busy の間は None を返す。"""

    def __init__(self):
        self.busy = False
        self.futures: list[concurrent.futures.Future] = []

    def __call__(self, question):
        if self.busy:
            return None
        future = concurrent.futures.Future()
        self.futures.append(future)
        return future


def test_ac11_ask_is_202_then_running_then_done(ops_env):
    slot = _Slot()
    service = ops_env.service(ask_submitter=slot)
    reply = service.ask(OPERATOR, "k", "相場は？")
    assert reply["state"] == "running"
    assert service.get_job(OPERATOR, reply["job_id"])["state"] == "running"
    slot.futures[0].set_result("回答")
    job = wait_job(service, reply["job_id"])
    assert (job["state"], job["result"]) == ("done", {"answer": "回答"})


def test_ac11_full_slot_creates_no_job_and_is_409(ops_env):
    slot = _Slot()
    slot.busy = True
    service = ops_env.service(ask_submitter=slot)
    with pytest.raises(OpsError) as raised:
        service.ask(OPERATOR, "k", "相場は？")
    assert raised.value.code is ErrorCode.MISSION_BUSY
    assert service.jobs._jobs == {}
    slot.busy = False
    running = service.ask(OPERATOR, "k2", "一つ目")
    with pytest.raises(OpsError) as raised:
        service.ask(OPERATOR, "k3", "二つ目")
    assert raised.value.code is ErrorCode.MISSION_BUSY
    assert list(service.jobs._jobs) == [running["job_id"]]
    assert len(slot.futures) == 1


def test_ac11_ask_past_monotonic_deadline_times_out_and_wall_clock_does_not(ops_env):
    slot = _Slot()
    service = ops_env.service(ask_submitter=slot,
                              limits=OpsLimits(ask_deadline_seconds=60))
    reply = service.ask(OPERATOR, "k", "相場は？")
    ops_env.wall.advance(days=2)
    time.sleep(0.3)
    assert service.get_job(OPERATOR, reply["job_id"])["state"] == "running"
    ops_env.mono.advance(61)
    job = wait_job(service, reply["job_id"])
    assert (job["state"], job["result_code"]) == ("failed", "request_timeout")


class _Improve:
    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def submit_manual(self, *, on_prepared=None):
        self.calls += 1
        if on_prepared is not None:
            on_prepared(17)
        self.started.set()
        self.release.wait(10)
        return 17


def test_ac12_manual_improve_returns_job_with_mission_id_and_second_is_409(ops_env):
    improve = _Improve()
    service = ops_env.service(improve_supervisor=improve)
    reply = service.improve(OPERATOR, "k1")
    assert improve.started.wait(5)
    assert service.get_job(OPERATOR, reply["job_id"])["result"] == {"mission_id": 17}
    with pytest.raises(OpsError) as raised:
        service.improve(OPERATOR, "k2")
    assert raised.value.code is ErrorCode.IMPROVE_RUNNING
    improve.release.set()
    job = wait_job(service, reply["job_id"])
    assert (job["state"], job["result"]) == ("done", {"mission_id": 17})
    assert improve.calls == 1


def test_ac12_shutdown_stops_intake_ends_queued_and_joins_converged_running(ops_env):
    improve = _Improve()
    service = ops_env.service(improve_supervisor=improve)
    running = service.improve(OPERATOR, "k1")
    assert improve.started.wait(5)
    approval_id = ops_env.make_plugin_approval()
    release = hold_plugin_lock(ops_env.plugins_root, "sma")
    other = ops_env.make_plugin_approval(name="ema", mission_id=2)
    try:
        lock_wait = service.reject(APPROVER, approval_id, "x", payload_sha256=digest_of(ops_env, approval_id))
        time.sleep(0.2)
        queued = service.reject(APPROVER, other, "x", payload_sha256=digest_of(ops_env, other))

        def finish_later():
            time.sleep(0.3)
            improve.release.set()

        threading.Thread(target=finish_later, daemon=True).start()
        service.shutdown(join_timeout=5)
    finally:
        release()
    with pytest.raises(OpsError) as raised:
        service.add_backlog(OPERATOR, "late", "idea")
    assert raised.value.code is ErrorCode.UNAVAILABLE
    assert service.jobs.lookup(queued["job_id"]).state is JobState.SHUTDOWN
    assert service.jobs.lookup(lock_wait["job_id"]).state is JobState.SHUTDOWN
    # commit 点を越えていた improve は終端まで収束してから join された。
    assert service.jobs.lookup(running["job_id"]).state is JobState.DONE
    assert not any(t.is_alive() for t in service._operation_threads)
    assert ops_env.approval(approval_id)["status"] == "pending"
    assert ops_env.approval(other)["status"] == "pending"


def test_ac12_manual_improve_is_one_across_principals(ops_env):
    improve = _Improve()
    service = ops_env.service(improve_supervisor=improve)
    reply = service.improve(OPERATOR, "k1")
    assert improve.started.wait(5)
    with pytest.raises(OpsError) as raised:
        service.improve(APPROVER, "k2")
    assert raised.value.code is ErrorCode.IMPROVE_RUNNING
    improve.release.set()
    wait_job(service, reply["job_id"])
    assert improve.calls == 1


def test_terminal_jobs_are_kept_up_to_64_and_for_one_hour():
    now = [0.0]
    registry = JobRegistry(monotonic=lambda: now[0])

    def finished(n):
        job = registry.enqueue_single(OPERATOR, None, f"kind{n}", lambda j: {},
                                      deadline_seconds=60, busy_code=ErrorCode.MISSION_BUSY)
        registry.finish(job, state=JobState.DONE)
        now[0] += 1.0
        return job

    jobs = [finished(n) for n in range(65)]
    assert registry.lookup(jobs[0].id) is None
    assert all(registry.lookup(job.id) is job for job in jobs[1:])
    now[0] += 3601.0
    finished(65)
    assert all(registry.lookup(job.id) is None for job in jobs)


def test_queued_decision_can_be_cancelled_and_never_runs(ops_env):
    service = ops_env.service()
    blocker = ops_env.make_plugin_approval()
    other = ops_env.make_plugin_approval(name="ema", mission_id=2)
    release = hold_plugin_lock(ops_env.plugins_root, "sma")
    try:
        running = service.reject(APPROVER, blocker, "x", payload_sha256=digest_of(ops_env, blocker))
        for _ in range(500):
            if service.jobs.lookup(running["job_id"]).state is JobState.RUNNING:
                break
            time.sleep(0.01)
        queued = service.reject(APPROVER, other, "x", payload_sha256=digest_of(ops_env, other))
        assert service.cancel_job(APPROVER, queued["job_id"])["state"] == "cancelled"
    finally:
        release()
    assert wait_job(service, running["job_id"])["state"] == "done"
    assert service.get_job(APPROVER, queued["job_id"])["state"] == "cancelled"
    assert ops_env.approval(other)["status"] == "pending"
    accepted = [r for r in ops_env.ops_rows() if r["phase"] == "accepted"
                and r["job_id"] == queued["job_id"]]
    assert len(accepted) == 1
    ends = [r["result_code"] for r in ops_env.ops_rows()
            if r["target_ref"] == f"audit:{accepted[0]['id']}"]
    assert ends == ["cancelled"]


class _Gate:
    """差し替えた関数に入ったところで止まり、テストが合図するまで進まない。"""

    def __init__(self):
        self.entered, self.go = threading.Event(), threading.Event()

    def wrap(self, original):
        def gated(*args, **kwargs):
            self.entered.set()
            assert self.go.wait(10)
            return original(*args, **kwargs)
        return gated


def test_ac12_decision_accepted_while_shutting_down_is_not_left_queued(ops_env):
    gated = _Gate()
    service = ops_env.service()
    service._preflight_decision = gated.wrap(service._preflight_decision)
    approval_id = ops_env.make_plugin_approval()
    outcome = {}

    def submit():
        try:
            outcome["reply"] = service.approve(APPROVER, approval_id,
                                               digest_of(ops_env, approval_id))
        except OpsError as exc:
            outcome["code"] = exc.code

    thread = threading.Thread(target=submit)
    thread.start()
    assert gated.entered.wait(5)
    service.shutdown(join_timeout=1.0)
    gated.go.set()
    thread.join(5)
    assert not thread.is_alive()
    assert outcome == {"code": ErrorCode.UNAVAILABLE}
    assert [j for j in service.jobs._jobs.values() if j.state is JobState.QUEUED] == []
    rows = ops_env.ops_rows()
    assert [(r["phase"], r["result_code"]) for r in rows] == [
        ("accepted", None), ("failed", "unavailable")]
    assert ops_env.approval(approval_id)["status"] == "pending"


@pytest.mark.parametrize("kind", ["ask", "improve"])
def test_ac12_single_job_accepted_while_shutting_down_is_refused(ops_env, kind):
    class _Improve:
        def submit_manual(self, *, on_prepared=None):
            return 1

    gate = _Gate()
    service = ops_env.service(ask_submitter=_Slot(), improve_supervisor=_Improve())
    outcome = {}

    def submit():
        try:
            if kind == "ask":
                outcome["reply"] = service.ask(OPERATOR, "k", "q")
            else:
                outcome["reply"] = service.improve(OPERATOR, "k")
        except OpsError as exc:
            outcome["code"] = exc.code

    if kind == "ask":
        service.jobs.has_active = gate.wrap(service.jobs.has_active)
    else:
        service.jobs.enqueue_single = gate.wrap(service.jobs.enqueue_single)
    thread = threading.Thread(target=submit)
    thread.start()
    assert gate.entered.wait(5)
    service.shutdown(join_timeout=1.0)
    gate.go.set()
    thread.join(5)
    assert not thread.is_alive()
    assert outcome == {"code": ErrorCode.UNAVAILABLE}
    assert [j for j in service.jobs._jobs.values() if j.kind == kind] == []
    rows = ops_env.ops_rows()
    assert [(r["phase"], r["result_code"]) for r in rows] == [
        ("accepted", None), ("failed", "unavailable")]


def test_ac12_request_waiting_for_the_ops_lane_is_refused_after_shutdown(ops_env):
    service = ops_env.service()
    outcome = {}
    service._ops_lock.acquire()

    def submit():
        try:
            service.add_backlog(OPERATOR, "k", "idea", deadline=ops_env.mono() + 5)
        except OpsError as exc:
            outcome["code"] = exc.code

    thread = threading.Thread(target=submit)
    try:
        thread.start()
        time.sleep(0.1)
        service._accepting = False
    finally:
        service._ops_lock.release()
    thread.join(5)
    assert outcome == {"code": ErrorCode.UNAVAILABLE}
    assert ops_env.ops_rows() == []


def test_requests_are_accepted_while_the_kill_switch_is_latched(ops_env):
    improve = _Improve()
    improve.release.set()
    service = ops_env.service(improve_supervisor=improve)
    approval_id = ops_env.make_plugin_approval()
    ops_env.state.update(kill_switch_latched=True)
    generation = ops_env.state.load().kill_switch_generation
    shell = ShellCaller.SHELL
    service.add_backlog(shell, "k-bl", "idea")
    service.add_policy(shell, "k-pol", "方針")
    service.reset_kill_switch(APPROVER, generation)
    reply = service.approve(APPROVER, approval_id, digest_of(ops_env, approval_id))
    assert wait_job(service, reply["job_id"])["state"] == "done"
    reply = service.improve(shell, "k-imp")
    assert wait_job(service, reply["job_id"])["state"] == "done"
    # job の終端行は done の合図の後に書かれるので、揃うまで待つ。
    deadline = time.monotonic() + 5
    while True:
        codes = [r["result_code"] for r in ops_env.ops_rows() if r["phase"] != "accepted"]
        if len(codes) == 5 or time.monotonic() > deadline:
            break
        time.sleep(0.01)
    assert codes == ["ok"] * 5


def test_ac11_finished_ask_frees_the_slot_for_the_next_one(ops_env):
    slot = _Slot()
    service = ops_env.service(ask_submitter=slot)
    first = service.ask(OPERATOR, "k1", "一つ目")
    slot.futures[0].set_result("回答")
    assert wait_job(service, first["job_id"])["state"] == "done"
    second = service.ask(OPERATOR, "k2", "二つ目")
    assert second["state"] == "running"
    assert second["job_id"] != first["job_id"]
