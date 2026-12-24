"""AC-9 / AC-25 / AC-26: 決定レーンの一意性、同期失敗、FIFO と容量。"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from agentic_fx.commands import Commands
from agentic_fx.core.contracts import SystemClock
from agentic_fx.ops import ErrorCode, OpsError
from agentic_fx.ops.jobs import DECISION_QUEUE_CAPACITY

from .conftest import APPROVER, digest_of, hold_plugin_lock, wait_job


def _shell(env, service):
    from agentic_fx.activity import ActivityLog
    commands = Commands(conn=env.conn, state_store=env.state, broker=None,
                        trade_loop=None, activity=ActivityLog(env.activity_path),
                        log_dir=env.root / "logs", clock=SystemClock(),
                        plugins_root=env.plugins_root, settings=env.settings)
    commands.use_ops_service(service)
    return commands


def _decision_count(env, approval_id):
    return env.conn.execute(
        "SELECT COUNT(*) AS n FROM plugin_switch_journal WHERE approval_id=?",
        (approval_id,)).fetchone()["n"]


def test_ac9_two_api_approves_decide_once(ops_env):
    service = ops_env.service()
    approval_id = ops_env.make_plugin_approval()
    digest = digest_of(ops_env, approval_id)
    release = hold_plugin_lock(ops_env.plugins_root, "sma")
    try:
        first = service.approve(APPROVER, approval_id, digest)
        with pytest.raises(OpsError) as raised:
            service.approve(APPROVER, approval_id, digest)
        assert raised.value.code is ErrorCode.DECISION_IN_PROGRESS
    finally:
        release()
    assert wait_job(service, first["job_id"])["state"] == "done"
    with pytest.raises(OpsError) as raised:
        service.approve(APPROVER, approval_id, digest)
    assert raised.value.code is ErrorCode.ALREADY_DECIDED
    assert _decision_count(ops_env, approval_id) == 1


def test_approval_succeeds_and_emits_event_without_kind_when_kind_read_is_locked(
        ops_env, monkeypatch):
    """A notification-only kind read must not turn a deployed approval into a failed job."""
    from agentic_fx.ops import service as service_mod

    service = ops_env.service()
    approval_id = ops_env.make_plugin_approval()

    def locked(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(service_mod, "_approval_plugin_kind", locked)
    reply = service.approve(APPROVER, approval_id, digest_of(ops_env, approval_id))
    job = wait_job(service, reply["job_id"])
    event = ops_env.conn.execute(
        "SELECT fields_json FROM ops_events WHERE code='approval_state_changed' "
        "ORDER BY id DESC LIMIT 1").fetchone()

    assert job["state"] == "done"
    assert ops_env.approval(approval_id)["status"] == "approved"
    assert json.loads(event["fields_json"])["plugin_kind"] is None


def test_a_decision_reports_the_outcome_it_made_not_a_later_decision_by_another(
        ops_env, monkeypatch):
    """lock を抜けた後に別の経路が同じ承認を approved にしても、job の結果は自分の呼出しが
    lock 内で確定した outcome のまま (決定を読み直して自分の結果にしない)。"""
    import shutil
    from agentic_fx.plugin import switch
    from agentic_fx.store import approvals

    service = ops_env.service()
    approval_id = ops_env.make_plugin_approval()
    shutil.rmtree(ops_env.plugins_root / "_staging" / "1" / "sma")
    real = switch.approve_candidate

    def then_competitor(*args, **kwargs):
        outcome = real(*args, **kwargs)
        approvals.apply_decision(ops_env.conn, approval_id, "approved",
                                 decided_by="competitor", now=ops_env.wall(), commit=True)
        return outcome

    monkeypatch.setattr(switch, "approve_candidate", then_competitor)
    reply = service.approve(APPROVER, approval_id, digest_of(ops_env, approval_id))
    job = wait_job(service, reply["job_id"])

    assert job["state"] == "failed"
    assert job["result"]["outcome"] == "still_pending"
    assert job["result"]["status"] == "pending"
    assert ops_env.approval(approval_id)["decided_by"] == "competitor"


_TARGET = ".versions/sma/" + "a" * 64


def _outcome(**kw):
    from agentic_fx.plugin import switch
    base = dict(outcome="deployed", name="sma", status="approved", op_id=3, target=_TARGET)
    base.update(kw)
    return switch.ApprovalOutcome(**base)


@pytest.mark.parametrize("kind", ["approve", "retry"])
@pytest.mark.parametrize("outcome,state,code,event_state", [
    (_outcome(), "done", None, "approved"),
    (_outcome(outcome="deployed_after_rollback", rolled_back_op_id=2), "done", None, "approved"),
    (_outcome(outcome="invalidated", status="invalidated", target=None), "done", None,
     "invalidated"),
    (_outcome(outcome="foreign_waiting", status="pending", target=None), "failed",
     "invalid_state", None),
    (_outcome(outcome="legacy_plain_present", status="pending", target=None), "failed",
     "invalid_state", None),
    (_outcome(outcome="still_pending", status="pending", target=None,
              reason="candidate_missing"), "failed", "invalid_state", None),
    (_outcome(outcome="already_decided", status="rejected", target=None), "failed",
     "already_decided", None),
], ids=["deployed", "deployed_after_rollback", "invalidated", "foreign_waiting",
        "legacy_plain_present", "still_pending", "already_decided"])
def test_the_lane_turns_each_switch_outcome_into_one_job_result(ops_env, monkeypatch, kind,
                                                                outcome, state, code,
                                                                event_state):
    """承認も再試行も、switch が lock の中で確定した outcome をそのまま job の結果にする。
    承認に至った outcome だけが done で、通知用の event もそのとき 1 件だけ出る。"""
    from agentic_fx.plugin import switch
    service = ops_env.service()
    approval_id = ops_env.make_plugin_approval()
    monkeypatch.setattr(switch, "approve_candidate" if kind == "approve" else "retry_approval",
                        lambda *a, **kw: outcome)

    reply = getattr(service, kind)(APPROVER, approval_id, digest_of(ops_env, approval_id))
    job = wait_job(service, reply["job_id"])

    assert job["state"] == state
    if code is not None:
        assert job["result_code"] == code
    assert job["result"]["approval_id"] == approval_id
    assert (job["result"]["outcome"], job["result"]["status"]) == (outcome.outcome,
                                                                  outcome.status)
    events = [json.loads(r["fields_json"]) for r in ops_env.conn.execute(
        "SELECT fields_json FROM ops_events WHERE code='approval_state_changed'")]
    assert [e["state"] for e in events] == ([] if event_state is None else [event_state])


_STILL_PENDING_REASONS = ("candidate_missing", "hash_mismatch", "snapshot_invalid",
                          "reverify_failed", "reevaluation_retry_unsupported",
                          "materials_changed")


@pytest.mark.parametrize("kind", ["approve", "retry"])
@pytest.mark.parametrize("reason", _STILL_PENDING_REASONS)
def test_a_decision_held_pending_carries_its_fixed_reason(ops_env, monkeypatch, kind, reason):
    from agentic_fx.plugin import switch
    service = ops_env.service()
    approval_id = ops_env.make_plugin_approval()
    held = _outcome(outcome="still_pending", status="pending", target=None, reason=reason)
    monkeypatch.setattr(switch, "approve_candidate" if kind == "approve" else "retry_approval",
                        lambda *a, **kw: held)

    reply = getattr(service, kind)(APPROVER, approval_id, digest_of(ops_env, approval_id))
    job = wait_job(service, reply["job_id"])

    assert job["state"] == "failed"
    assert job["result"]["reason"] == reason


@pytest.mark.parametrize("kind", ["approve", "retry"])
@pytest.mark.parametrize("reason", ["free text with /home/user/secret", "unknown_word", None])
def test_a_decision_held_pending_never_carries_a_word_outside_the_set(
        ops_env, monkeypatch, kind, reason):
    from agentic_fx.plugin import switch
    service = ops_env.service()
    approval_id = ops_env.make_plugin_approval()
    held = _outcome(outcome="still_pending", status="pending", target=None, reason=reason)
    monkeypatch.setattr(switch, "approve_candidate" if kind == "approve" else "retry_approval",
                        lambda *a, **kw: held)

    reply = getattr(service, kind)(APPROVER, approval_id, digest_of(ops_env, approval_id))
    job = wait_job(service, reply["job_id"])

    assert "reason" not in job["result"]


def test_the_set_of_carried_reasons_is_every_reason_switch_gives_a_pending_outcome():
    """switch が still_pending に付ける reason の全数と、API に載せてよい集合が一致する。"""
    import ast
    from agentic_fx.plugin import switch
    tree = ast.parse(Path(switch.__file__).read_text(encoding="utf-8"))
    found = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "ApprovalOutcome"):
            continue
        keywords = {k.arg: k.value for k in node.keywords}
        outcome = keywords.get("outcome")
        if isinstance(outcome, ast.Constant) and outcome.value == "still_pending":
            reason = keywords["reason"]
            assert isinstance(reason, ast.Constant)
            found.add(reason.value)
    assert found == set(_STILL_PENDING_REASONS)
    assert switch.STILL_PENDING_REASONS == frozenset(_STILL_PENDING_REASONS)


_BLOCKERS = [("unresolved_journal", "UnresolvedJournalError"),
             ("open_deploy_op", "OpenDeployOpError")]
_DECISION_FUNCTIONS = {"approve": "approve_candidate", "retry": "retry_approval",
                       "reject": "reject_candidate"}


def _blocked(monkeypatch, kind, error_name, *, then=None):
    from agentic_fx.plugin import switch

    def blocked(*_args, **_kwargs):
        if then is not None:
            then()
        raise getattr(switch, error_name)("plugin 'sma' op_id=9 /home/user/secret")

    monkeypatch.setattr(switch, _DECISION_FUNCTIONS[kind], blocked)


@pytest.mark.parametrize("kind", ["approve", "retry", "reject"])
@pytest.mark.parametrize("reason,error_name", _BLOCKERS)
def test_a_decision_stopped_by_an_open_operation_is_invalid_state_with_a_fixed_reason(
        ops_env, monkeypatch, kind, reason, error_name):
    service = ops_env.service()
    approval_id = ops_env.make_plugin_approval()
    _blocked(monkeypatch, kind, error_name)

    reply = (service.reject(APPROVER, approval_id, "x", payload_sha256=digest_of(ops_env, approval_id)) if kind == "reject"
             else getattr(service, kind)(APPROVER, approval_id, digest_of(ops_env, approval_id)))
    job = wait_job(service, reply["job_id"])

    assert (job["state"], job["result_code"]) == ("failed", "invalid_state")
    assert job["result"] == {"approval_id": approval_id, "outcome": "still_pending",
                             "status": "pending", "reason": reason}
    assert "secret" not in json.dumps(job)
    assert ops_env.approval(approval_id)["status"] == "pending"
    terminals = [r["result_code"] for r in ops_env.ops_rows() if r["phase"] != "accepted"]
    assert "invalid_state" in terminals and "internal" not in terminals


def test_a_blocked_decision_reports_the_rows_real_status_not_a_guess(ops_env, monkeypatch):
    from agentic_fx.store import approvals
    service = ops_env.service()
    approval_id = ops_env.make_plugin_approval()
    _blocked(monkeypatch, "retry", "UnresolvedJournalError",
             then=lambda: approvals.apply_decision(
                 ops_env.conn, approval_id, "approved", decided_by="competitor",
                 now=ops_env.wall(), commit=True))

    reply = service.retry(APPROVER, approval_id, digest_of(ops_env, approval_id))
    job = wait_job(service, reply["job_id"])

    assert job["result"]["status"] == "approved"
    assert job["result"]["outcome"] == "already_decided"
    assert job["result"]["reason"] == "unresolved_journal"


@pytest.mark.parametrize("kind", ["approve", "reject"])
def test_an_unexpected_error_in_a_decision_fails_the_job_and_leaves_the_request_pending(
        ops_env, monkeypatch, kind):
    from agentic_fx.plugin import switch

    def broken(*_args, **_kwargs):
        raise ValueError("invalid plugin name for lock: 'Upper'")

    monkeypatch.setattr(switch, "approve_candidate" if kind == "approve" else "reject_candidate",
                        broken)
    service = ops_env.service()
    approval_id = ops_env.make_plugin_approval()
    reply = (service.approve(APPROVER, approval_id, digest_of(ops_env, approval_id))
             if kind == "approve" else service.reject(APPROVER, approval_id, "x", payload_sha256=digest_of(ops_env, approval_id)))

    job = wait_job(service, reply["job_id"])

    assert (job["state"], job["result_code"]) == ("failed", "internal")
    assert ops_env.approval(approval_id)["status"] == "pending"


@pytest.mark.parametrize("kind", ["approve", "reject", "retry"])
def test_a_service_without_the_plugin_wiring_fails_the_decision_and_changes_nothing(
        ops_env, kind):
    service = ops_env.service(plugins_root=None)
    approval_id = ops_env.make_plugin_approval()
    digest = digest_of(ops_env, approval_id)

    reply = (service.reject(APPROVER, approval_id, "x", payload_sha256=digest_of(ops_env, approval_id)) if kind == "reject"
             else getattr(service, kind)(APPROVER, approval_id, digest))
    job = wait_job(service, reply["job_id"])

    assert (job["state"], job["result_code"]) == ("failed", "invalid_state")
    row = ops_env.approval(approval_id)
    assert (row["status"], row["reason"]) == ("pending", None)


@pytest.mark.parametrize("form", [
    "approve {aid}", "reject {aid} 理由", "approval retry {aid}", "killswitch reset {gen}",
    "data resume --acknowledge", "stop"])
def test_the_shell_cannot_reach_the_decision_lane_or_the_guard_functions(ops_env, form):
    """ops を注入した shell でも、決定と保護の回復の語は help を返すだけで、
    ops の監査・承認行・journal・状態・activity は変わらない。"""
    from agentic_fx.cli_surface import render_shell_help
    service = ops_env.service()
    shell = _shell(ops_env, service)
    approval_id = ops_env.make_plugin_approval()
    ops_env.state.update(kill_switch_latched=True)
    generation = ops_env.state.load().kill_switch_generation

    def snapshot():
        return ([tuple(r) for r in ops_env.conn.execute("SELECT * FROM approval_requests")],
                [tuple(r) for r in ops_env.conn.execute("SELECT * FROM plugin_switch_journal")],
                [tuple(r) for r in ops_env.conn.execute("SELECT * FROM ops_requests")],
                ops_env.state.load(),
                ops_env.activity_path.read_text() if ops_env.activity_path.exists() else "")

    before = snapshot()
    assert shell.dispatch(form.format(aid=approval_id, gen=generation)) == render_shell_help()
    assert snapshot() == before
    assert service.jobs._jobs == {}


def test_ac25_sync_failures_create_no_job(ops_env):
    service = ops_env.service()
    approval_id = ops_env.make_plugin_approval()
    with pytest.raises(OpsError) as raised:
        service.approve(APPROVER, approval_id, "f" * 64)
    assert raised.value.code is ErrorCode.PAYLOAD_CHANGED
    with pytest.raises(OpsError) as raised:
        service.approve(APPROVER, 9999, "f" * 64)
    assert raised.value.code is ErrorCode.NOT_FOUND
    for missing in (lambda: service.reject(APPROVER, 9999, "理由", payload_sha256="0" * 64),
                    lambda: service.retry(APPROVER, 9999, "f" * 64)):
        with pytest.raises(OpsError) as raised:
            missing()
        assert raised.value.code is ErrorCode.NOT_FOUND
    reply = service.reject(APPROVER, approval_id, payload_sha256=digest_of(ops_env, approval_id))
    wait_job(service, reply["job_id"])
    with pytest.raises(OpsError) as raised:
        service.reject(APPROVER, approval_id, payload_sha256=digest_of(ops_env, approval_id))
    assert raised.value.code is ErrorCode.ALREADY_DECIDED
    # 受理された 1 件以外に job は作られていない。
    assert [j.id for j in service.jobs._jobs.values()] == [reply["job_id"]]


def test_ac25_job_completes_without_polling_and_duplicate_is_in_progress(ops_env):
    service = ops_env.service()
    approval_id = ops_env.make_plugin_approval()
    release = hold_plugin_lock(ops_env.plugins_root, "sma")
    try:
        reply = service.reject(APPROVER, approval_id, "no", payload_sha256=digest_of(ops_env, approval_id))
        with pytest.raises(OpsError) as raised:
            service.reject(APPROVER, approval_id, "no", payload_sha256=digest_of(ops_env, approval_id))
        assert raised.value.code is ErrorCode.DECISION_IN_PROGRESS
    finally:
        release()
    # client は poll しない (切断相当)。job は worker だけで終端まで進む。
    deadline = time.monotonic() + 10
    while ops_env.approval(approval_id)["status"] == "pending" and time.monotonic() < deadline:
        time.sleep(0.02)
    assert ops_env.approval(approval_id)["status"] == "rejected"
    # 承認の決定が commit されてから job が done になるまでは別の step。
    while (service.jobs.lookup(reply["job_id"]).state.value != "done"
           and time.monotonic() < deadline):
        time.sleep(0.02)
    assert service.jobs.lookup(reply["job_id"]).state.value == "done"


def test_ac26_ninth_queued_decision_is_unavailable_and_eight_run_fifo(ops_env):
    service = ops_env.service()
    blocker = ops_env.make_plugin_approval(name="aaa", mission_id=1)
    ids = [ops_env.make_plugin_approval(name=f"p{n}", mission_id=10 + n) for n in range(9)]
    order: list[int] = []
    original = service._decision_action

    def recording(kind, approval_id, digest, reason, decided_by):
        run = original(kind, approval_id, digest, reason, decided_by)

        def wrapped(job):
            order.append(approval_id)
            return run(job)
        return wrapped

    service._decision_action = recording
    release = hold_plugin_lock(ops_env.plugins_root, "aaa")
    try:
        running = service.reject(APPROVER, blocker, payload_sha256=digest_of(ops_env, blocker))
        for _ in range(500):
            if service.jobs.lookup(running["job_id"]).state.value == "running":
                break
            time.sleep(0.01)
        queued = [service.reject(APPROVER, approval_id, payload_sha256=digest_of(ops_env, approval_id))
                  for approval_id in ids[:DECISION_QUEUE_CAPACITY]]
        with pytest.raises(OpsError) as raised:
            service.reject(APPROVER, ids[DECISION_QUEUE_CAPACITY], payload_sha256=digest_of(ops_env, ids[DECISION_QUEUE_CAPACITY]))
        assert raised.value.code is ErrorCode.UNAVAILABLE
    finally:
        release()
    for reply in [running] + queued:
        assert wait_job(service, reply["job_id"])["state"] == "done"
    assert order == [blocker] + ids[:DECISION_QUEUE_CAPACITY]
    assert ops_env.approval(ids[DECISION_QUEUE_CAPACITY])["status"] == "pending"


def _legacy_shell(env, **extra):
    from agentic_fx.activity import ActivityLog
    return Commands(conn=env.conn, state_store=env.state, broker=None,
                    trade_loop=None, activity=ActivityLog(env.activity_path),
                    log_dir=env.root / "logs", clock=SystemClock(),
                    plugins_root=env.plugins_root, settings=env.settings, **extra)


def _shell_routes(env):
    return [r["endpoint"] for r in env.ops_rows()
            if r["phase"] == "accepted" and r["authenticated_principal"] == "shell"]


def _order(env, status, attempts_at=None):
    now = env.wall().isoformat()
    cur = env.conn.execute(
        "INSERT INTO orders(pair,direction,entry_type,horizon,status,created_at,updated_at) "
        "VALUES ('EURUSD','long','market','x',?,?,?)", (status, now, now))
    order_id = int(cur.lastrowid)
    if attempts_at is not None:
        env.conn.execute("INSERT INTO reflection_attempts(order_id,attempts,last_attempt_at,"
                         "last_reason) VALUES (?,?,?,?)", (order_id, 1, attempts_at, "x"))
    env.conn.commit()
    return order_id


def test_shell_through_the_lane_keeps_the_legacy_backlog_and_reflect_texts(ops_env):
    from agentic_fx.store import backlog
    service = ops_env.service()
    lane, legacy = _shell(ops_env, service), _legacy_shell(ops_env)
    selected = []
    for _ in range(2):
        backlog_id = backlog.add(ops_env.conn, "idea", "user", ops_env.wall())
        assert backlog.select_for_mission(ops_env.conn, backlog_id, now=ops_env.wall())
        selected.append(backlog_id)
    at = "2026-10-05T00:00:00+00:00"
    closed = [_order(ops_env, "closed", at), _order(ops_env, "closed", at)]
    still_open = [_order(ops_env, "open"), _order(ops_env, "open")]

    def same(line, ours, theirs):
        expected = legacy.dispatch(line.format(theirs)).replace(f"#{theirs}", f"#{ours}")
        assert lane.dispatch(line.format(ours)) == expected, line

    same("backlog reject {}", *selected)
    same("reflect retry {}", *closed)
    same("reflect retry {}", *still_open)
    assert ops_env.conn.execute("SELECT COUNT(*) AS n FROM reflection_attempts "
                                "WHERE order_id IN (?,?)", tuple(closed)).fetchone()["n"] == 0
    assert sorted(_shell_routes(ops_env)) == ["POST /v1/backlog/{id}/reject",
                                              "POST /v1/reflections/{order_id}/retry"]


def test_shell_policy_backlog_and_improve_go_through_the_lane(ops_env):
    class Improve:
        def submit_manual(self, *, on_prepared=None):
            return 5

    improve = Improve()
    service = ops_env.service(improve_supervisor=improve)
    lane = _legacy_shell(ops_env, improve_supervisor=improve)
    lane.use_ops_service(service)
    assert lane.dispatch("policy add 方針を守る") == "policy に追記しました"
    assert lane.dispatch("backlog add 新しい案").startswith("backlog #")
    assert lane.dispatch("improve").startswith("improve job ")
    assert sorted(_shell_routes(ops_env)) == ["POST /v1/backlog", "POST /v1/improve/runs",
                                              "POST /v1/policy"]
