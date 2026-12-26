"""daemon の停止で打ち切った取引判断の記録。

実 WorkerRunner と実の子 process を使う。LLM の代わりは、要求を受けたまま
返さない localhost の server。
"""
import os
import signal
import subprocess
import threading
import time
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock

import pytest

import agentic_fx.runners.worker_runner as wr_mod
from agentic_fx.core.contracts import FixedClock
from agentic_fx.runners.base import MissionResult
from agentic_fx.runners.worker_runner import WorkerRunner
from agentic_fx.store import plugin_deploy_ops as deploy_ops
from agentic_fx.store.db import connect, init_db
from tests.store.test_plugin_deploy_ops import _insert_direct
from tests.loops.test_trade_loop import NOW, SETTINGS, _loop
from tests.loops.test_trade_loop_signal import _add_signal, _status


@pytest.fixture
def hanging_llm():
    requested, release = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def _hang(self):
            requested.set()
            release.wait(60)
            self.close_connection = True

        do_GET = do_POST = _hang

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.block_on_close = False
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", requested
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(5)


def _real_loop(tmp_path, monkeypatch, base_url, *, llm_timeout_sec=60):
    root = tmp_path / "root"
    conn, loop, _, _ = _loop(tmp_path, [], conn=_db(root))
    settings = SETTINGS.model_copy(update={
        "llama_swap": SETTINGS.llama_swap.model_copy(update={
            "base_url": base_url, "timeout_sec": llm_timeout_sec}),
        "worker": SETTINGS.worker.model_copy(update={
            "worker_startup_timeout_sec": 30.0, "worker_grace_sec": 20.0,
            "worker_terminate_grace_sec": 2.0})})
    loop.settings = settings
    stop = threading.Event()
    loop.runner = WorkerRunner(root=root, settings=settings, clock=FixedClock(NOW),
                               rag=MagicMock(), stop_event=stop)
    children = []
    real_popen = subprocess.Popen

    def spy(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(wr_mod.subprocess, "Popen", spy)
    notices = []
    loop.notifier.send = notices.append
    return conn, loop, stop, children, notices


def _db(root):
    (root / "data").mkdir(parents=True)
    return connect(root / "data" / "agentic.db")


def _run_and_interrupt(loop, trigger, requested, interrupt):
    errors = []

    def act():
        try:
            assert requested.wait(30), "判断が LLM まで届いていない"
            interrupt()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=act, daemon=True)
    thread.start()
    started = time.monotonic()
    loop.run_once(trigger)
    thread.join(5)
    assert not errors, errors
    assert time.monotonic() - started < 40


def _assert_stopped(conn, tmp_path, notices):
    assert conn.execute("SELECT status FROM missions").fetchone()[0] == "stopped"
    log = (tmp_path / "a.log").read_text(encoding="utf-8")
    assert "mission_stopped" in log and "mission_failed" not in log
    assert not notices


def test_stop_during_a_running_decision_is_recorded_as_stopped(
        tmp_path, monkeypatch, hanging_llm):
    url, requested = hanging_llm
    conn, loop, stop, _, notices = _real_loop(tmp_path, monkeypatch, url)

    _run_and_interrupt(loop, "cron", requested, stop.set)

    _assert_stopped(conn, tmp_path, notices)


def test_child_terminated_before_the_stop_flag_is_still_stopped(
        tmp_path, monkeypatch, hanging_llm):
    """unit の停止は子にも SIGTERM を送るので、子の終了が合図より先に見え得る。"""
    url, requested = hanging_llm
    conn, loop, stop, children, notices = _real_loop(tmp_path, monkeypatch, url)

    def interrupt():
        os.kill(children[0].pid, signal.SIGTERM)
        time.sleep(0.3)
        stop.set()

    _run_and_interrupt(loop, "cron", requested, interrupt)

    _assert_stopped(conn, tmp_path, notices)


def test_child_terminated_without_a_stop_is_a_failure(
        tmp_path, monkeypatch, hanging_llm):
    url, requested = hanging_llm
    conn, loop, _, children, notices = _real_loop(tmp_path, monkeypatch, url)

    _run_and_interrupt(loop, "cron", requested,
                       lambda: os.kill(children[0].pid, signal.SIGTERM))

    assert conn.execute("SELECT status FROM missions").fetchone()[0] == "failed"
    assert "mission_failed" in (tmp_path / "a.log").read_text(encoding="utf-8")
    assert notices


def test_child_crash_taken_after_the_stop_flag_is_a_failure(
        tmp_path, monkeypatch, hanging_llm):
    """SIGTERM 以外の死は、合図が立っていても停止の打ち切りにしない。"""
    url, requested = hanging_llm
    conn, loop, stop, children, _ = _real_loop(tmp_path, monkeypatch, url)

    def interrupt():
        os.kill(children[0].pid, signal.SIGKILL)
        children[0].wait(5)
        stop.set()

    _run_and_interrupt(loop, "cron", requested, interrupt)

    assert conn.execute("SELECT status FROM missions").fetchone()[0] == "failed"


def test_stop_before_the_child_is_ready_is_recorded_as_stopped(tmp_path, monkeypatch):
    conn, loop, stop, _, notices = _real_loop(tmp_path, monkeypatch, "http://127.0.0.1:1")
    stop.set()

    loop.run_once("cron")

    _assert_stopped(conn, tmp_path, notices)


def test_real_timeout_stays_timeout(tmp_path, monkeypatch, hanging_llm):
    url, _ = hanging_llm
    conn, loop, _, _, notices = _real_loop(tmp_path, monkeypatch, url,
                                           llm_timeout_sec=2)

    loop.run_once("cron")

    assert conn.execute("SELECT status FROM missions").fetchone()[0] == "timeout"
    assert notices


def test_stopped_signal_decision_requeues_the_signal_without_counting(
        tmp_path, monkeypatch, hanging_llm):
    url, requested = hanging_llm
    conn, loop, stop, _, notices = _real_loop(tmp_path, monkeypatch, url)
    signal_id = _add_signal(conn)

    _run_and_interrupt(loop, "signal", requested, stop.set)

    _assert_stopped(conn, tmp_path, notices)
    row = _status(conn, signal_id)
    assert (row["status"], row["requeue_count"], row["claimed_by_mission_id"]) == (
        "pending", 0, None)


_STOPPED = MissionResult("timeout", None, [], stopped=True)


def _signal_run(tmp_path, result, *, count=0, during=None):
    """claim 済みの signal を持ったまま `result` で終わる判断を 1 回走らせる。"""
    conn, loop, runner, _ = _loop(tmp_path, [result])
    signal_id = _add_signal(conn)
    conn.execute("UPDATE signals SET requeue_count=? WHERE id=?", (count, signal_id))
    conn.commit()
    if during is not None:
        real = runner.run

        def run(mission):
            during(conn, loop, signal_id)
            return real(mission)

        runner.run = run
    loop.run_once("signal")
    return conn.execute(
        "SELECT status, requeue_count, abandon_reason, claimed_by_mission_id "
        "FROM signals WHERE id=?", (signal_id,)).fetchone()


def test_stop_returns_a_signal_at_the_requeue_limit_to_pending(tmp_path):
    limit = SETTINGS.plugin.signal_requeue_max

    row = _signal_run(tmp_path, _STOPPED, count=limit)

    assert tuple(row) == ("pending", limit, None, None)


def test_stop_is_kept_when_a_later_step_raises(tmp_path):
    def break_watch(conn, loop, signal_id):
        def end(mission_id):
            raise RuntimeError("watch")

        loop.watch.end = end

    row = _signal_run(tmp_path, _STOPPED, during=break_watch)

    assert tuple(row) == ("pending", 0, None, None)


@pytest.mark.parametrize("trigger", ["cron", "signal"])
def test_stop_status_is_kept_when_a_later_step_raises(tmp_path, trigger):
    conn, loop, _, _ = _loop(tmp_path, [_STOPPED])
    if trigger == "signal":
        _add_signal(conn)

    def end(mission_id):
        raise RuntimeError("watch")

    loop.watch.end = end
    try:
        loop.run_once(trigger)
    except RuntimeError:
        pass

    assert [r[0] for r in conn.execute("SELECT status FROM missions")] == ["stopped"]


@pytest.mark.parametrize("linked", [True, False])
def test_the_notice_names_why_the_signal_ended(tmp_path, linked):
    conn, loop, _, _ = _loop(tmp_path, [])
    signal_id = _add_signal(conn)
    conn.execute("UPDATE signals SET status='claimed', requeue_count=99 WHERE id=?",
                 (signal_id,))
    if linked:
        deploy_ops.link_signals(
            conn, _insert_direct(conn, phase="done"), [(signal_id, "claimed")])
    conn.commit()

    message, _ = loop._requeue_signal({"id": signal_id, "plugin": "p"})

    assert ("配備の変更" in message, "上限超過" in message) == (linked, not linked)


@pytest.mark.parametrize("status", ["timeout", "failed"])
def test_a_failure_without_a_stop_still_counts(tmp_path, status):
    row = _signal_run(tmp_path, MissionResult(status, None, []))

    assert tuple(row) == ("pending", 1, None, None)


def test_stop_does_not_revive_a_signal_that_went_stale(tmp_path):
    def later(conn, loop, signal_id):
        loop.clock = FixedClock(NOW + timedelta(days=10))

    row = _signal_run(tmp_path, _STOPPED, during=later)

    assert tuple(row) == ("abandoned", 0, "freshness_expired", None)


def test_stop_does_not_revive_a_deploy_linked_signal(tmp_path):
    def link(conn, loop, signal_id):
        deploy_ops.link_signals(
            conn, _insert_direct(conn, phase="done"), [(signal_id, "claimed")])

    row = _signal_run(tmp_path, _STOPPED, during=link)

    assert tuple(row) == ("abandoned", 0, "deploy_linked", None)


def test_a_timeout_returned_before_the_stop_is_not_relabelled(tmp_path):
    conn, loop, runner, _ = _loop(tmp_path, [MissionResult("timeout", None, [])])

    loop.run_once("cron")

    assert conn.execute("SELECT status FROM missions").fetchone()[0] == "timeout"


def test_ask_keeps_the_runner_status(tmp_path):
    conn, loop, _, _ = _loop(tmp_path, [MissionResult("timeout", None, [], stopped=True)])

    loop.ask_once("状況は")

    assert conn.execute("SELECT status FROM missions").fetchone()[0] == "timeout"


def test_readers_show_stopped_as_its_own_terminal(tmp_path):
    from datetime import timedelta

    from agentic_fx.loops import econ_signal_report as report
    from agentic_fx.ops.client import format_status
    from agentic_fx.store import missions

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    mid = missions.start(conn, "trade", "local", "m", NOW)
    missions.finish(conn, mid, "stopped", None, [], NOW)

    counts = report.mission_status_counts(
        conn, since=NOW - timedelta(hours=1), until=NOW + timedelta(hours=1))
    assert (counts["stopped"], counts["other"], counts["failed"]) == (1, 0, 0)
    assert "stopped=1" in "\n".join(report.format_econ_lines(
        {"missions_latest_day": counts}))
    assert "停止で打ち切り" in report.display_mission_status("stopped")
    assert "trade:stopped (停止で打ち切り" in format_status(
        {"mission": {"loop": "trade", "status": "stopped",
                     "started_at": NOW.isoformat()}})


def test_stopped_mission_is_not_a_dispatch_time_sample(tmp_path):
    from datetime import timedelta

    from agentic_fx.signal_admission import WaitBudgetEvaluator
    from agentic_fx.store import missions

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    for offset, status, seconds in ((0, "completed", 100), (600, "stopped", 3)):
        started = NOW + timedelta(seconds=offset)
        mid = missions.start(conn, "trade", "local", "m", started)
        missions.finish(conn, mid, status, None, [],
                        started + timedelta(seconds=seconds))
    evaluator = WaitBudgetEvaluator(
        conn=conn, settings=SETTINGS, strategies_fn=list, activity=MagicMock(),
        now_fn=lambda: NOW)

    assert evaluator._dispatch_seconds(NOW - timedelta(days=1)) == [100.0]


def test_a_dispatch_with_a_stopped_reflection_is_not_a_sample(tmp_path):
    from agentic_fx.signal_admission import WaitBudgetEvaluator
    from agentic_fx.store import missions

    conn = connect(tmp_path / "t.db")
    init_db(conn)
    for loop, offset, status, seconds in (
            ("trade", 0, "completed", 100), ("reflection", 110, "completed", 40),
            ("trade", 600, "completed", 200), ("reflection", 810, "completed", 20),
            ("reflection", 840, "stopped", 3)):
        started = NOW + timedelta(seconds=offset)
        mid = missions.start(conn, loop, "local", "m", started)
        missions.finish(conn, mid, status, None, [],
                        started + timedelta(seconds=seconds))
    evaluator = WaitBudgetEvaluator(
        conn=conn, settings=SETTINGS, strategies_fn=list, activity=MagicMock(),
        now_fn=lambda: NOW)

    assert evaluator._dispatch_seconds(NOW - timedelta(days=1)) == [150.0]
