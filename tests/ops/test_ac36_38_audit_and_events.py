"""AC-36: 変更系 16 本の append-only 監査と自由文の不保存。
AC-38: event の固定 schema、cursor 再配送、best-effort 生成。"""
from __future__ import annotations

import concurrent.futures
import sqlite3
from datetime import timedelta

import pytest

from agentic_fx.core.improve_supervisor import RepeatResult
from agentic_fx.ops import change_requests
from agentic_fx.store import supervise_requests
from agentic_fx.ops import ErrorCode, OpsError
from agentic_fx.ops.audit import AuditStore
from agentic_fx.ops.events import EventCursor, EventPage, EventSchemaError, EventStore
from agentic_fx.ops import service as service_module
from agentic_fx.ops.service import ENDPOINTS
from agentic_fx.policy_projection import insert_policy
from agentic_fx.store import backlog, improve_directives

from .conftest import APPROVER, OPERATOR, digest_of, wait_job
from .test_ac13_23_backlog_and_reads import _closed_order

REASON = "却下理由の秘密テキスト"
IDEA = "バックログの秘密アイデア"
QUESTION = "質問の秘密テキスト"
POLICY = "方針の秘密テキスト"


class _Improve:
    calls = 0

    def submit_manual(self, *, on_prepared=None):
        _Improve.calls += 1
        return 7


def test_ac38_equal_high_watermark_is_not_a_rewind():
    cursor = EventCursor(position=4, high_watermark=8)

    assert cursor.consume(EventPage([], 8)) == []
    assert cursor.position == 4
    assert cursor.high_watermark == 8
    assert cursor.health_error is False

    assert cursor.consume(EventPage([], 7)) == []
    assert cursor.position == 4
    assert cursor.health_error is True


def _drive_all_mutations(env, service):
    """20 本の変更 endpoint をそれぞれ 1 回ずつ呼び、呼んだ code を返す。"""
    called = []

    def run(code, call):
        called.append(code)
        try:
            reply = call()
        except OpsError:
            return None
        if isinstance(reply, dict) and "job_id" in reply:
            wait_job(service, reply["job_id"])
        return reply

    approve_id = env.make_plugin_approval(name="a1", mission_id=1)
    reject_id = env.make_plugin_approval(name="a2", mission_id=2)
    retry_id = env.make_plugin_approval(name="a3", mission_id=3)
    backlog_id = backlog.add(env.conn, "seed", "user", env.wall())
    order_id = _closed_order(env)
    env.state.update(kill_switch_latched=True)
    generation = env.state.load().kill_switch_generation
    run("ask", lambda: service.ask(OPERATOR, "k-ask", QUESTION))
    run("approve", lambda: service.approve(APPROVER, approve_id, digest_of(env, approve_id)))
    run("reject", lambda: service.reject(APPROVER, reject_id, REASON, payload_sha256=digest_of(env, reject_id)))
    run("retry", lambda: service.retry(APPROVER, retry_id, digest_of(env, retry_id)))
    run("killswitch_reset", lambda: service.reset_kill_switch(APPROVER, generation))
    run("reflection_retry", lambda: service.retry_reflection(
        OPERATOR, "k-ref", order_id, expected_attempts=0, expected_last_attempt_at=None))
    run("improve", lambda: service.improve(OPERATOR, "k-imp"))
    run("backlog_add", lambda: service.add_backlog(OPERATOR, "k-bl", IDEA))
    run("backlog_note", lambda: service.transition_backlog(OPERATOR, backlog_id, "note"))
    run("backlog_reopen", lambda: service.transition_backlog(OPERATOR, backlog_id, "reopen"))
    run("backlog_reject", lambda: service.transition_backlog(OPERATOR, backlog_id, "reject"))
    run("policy", lambda: service.add_policy(OPERATOR, "k-pol", POLICY))
    policy_id = env.conn.execute("SELECT MIN(id) AS id FROM ops_policies").fetchone()["id"]
    run("policy_remove", lambda: service.remove_policy(OPERATOR, "k-prm", policy_id))
    run("policy_reconcile", lambda: service.reconcile_policy(OPERATOR, "k-prc"))
    run("job_cancel", lambda: service.cancel_job(OPERATOR, "missing-job"))
    run("supervise_improve_write", lambda: service.supervise_improve_write(
        APPROVER, "k-sup", {"action": "cancel", "seq": 0}))
    body = {"kind": "policy_add", "text": POLICY + " 依頼", "reason": "理由"}
    run("request_create", lambda: service.request_create(APPROVER, "k-rc", body))
    run("request_decide", lambda: service.request_decide(APPROVER, 1, "reject", "0" * 64))
    run("request_withdraw", lambda: service.request_withdraw(APPROVER, "k-rw", 1))
    run("supervise_task", lambda: service.supervise_task(
        APPROVER, "k-st", {"action": "backlog_add", "text": IDEA + " 依頼"}))
    return called


def test_ac36_every_mutating_endpoint_leaves_accepted_and_one_terminal(ops_env):
    future = concurrent.futures.Future()
    future.set_result("answer")
    service = ops_env.service(ask_submitter=lambda q: future,
                              improve_supervisor=_Improve())
    called = _drive_all_mutations(ops_env, service)
    mutating = sorted(code for code, e in ENDPOINTS.items() if e.mutating)
    assert sorted(called) == mutating and len(mutating) == 20
    rows = ops_env.ops_rows()
    accepted = {r["id"]: r for r in rows if r["phase"] == "accepted"}
    terminals = [r for r in rows if r["phase"] != "accepted"]
    routes = {e.route: code for code, e in ENDPOINTS.items()}
    assert sorted(routes[r["endpoint"]] for r in accepted.values()) == mutating
    by_target = {}
    for row in terminals:
        by_target.setdefault(row["target_ref"], []).append(row)
    for audit_id in accepted:
        assert len(by_target.get(f"audit:{audit_id}", [])) == 1
    # 失敗した要求 (存在しない job の cancel) も終端を持つ。
    phases = {routes[accepted[int(t["target_ref"].split(':')[1])]["endpoint"]]: t["phase"]
              for t in terminals}
    assert phases["job_cancel"] == "failed"
    assert phases["approve"] == "succeeded"
    with pytest.raises(sqlite3.DatabaseError):
        ops_env.conn.execute("UPDATE ops_requests SET phase='failed'")
    with pytest.raises(sqlite3.DatabaseError):
        ops_env.conn.execute("DELETE FROM ops_requests")
    ops_env.conn.rollback()


def test_ac36_free_text_appears_only_where_the_spec_allows(ops_env):
    future = concurrent.futures.Future()
    future.set_result("answer")
    service = ops_env.service(ask_submitter=lambda q: future,
                              improve_supervisor=_Improve())
    _drive_all_mutations(ops_env, service)
    projections = {
        "ops_requests": str([tuple(r) for r in ops_env.ops_rows()]),
        "ops_events": str([tuple(r) for r in ops_env.conn.execute(
            "SELECT * FROM ops_events").fetchall()]),
        "jobs": str([(j.kind, j.state, j.result, j.error_code)
                     for j in service.jobs._jobs.values()]),
        "activity": ops_env.activity_path.read_text(encoding="utf-8"),
    }
    for name, text in projections.items():
        for secret in (REASON, IDEA, QUESTION):
            assert secret not in text, (name, secret)
        if name != "activity":
            assert POLICY not in text, name
    activity_lines = [line for line in projections["activity"].splitlines() if POLICY in line]
    assert len(activity_lines) == 1 and "\tpolicy_added\t" in activity_lines[0]
    reasons = ops_env.conn.execute(
        "SELECT COUNT(*) AS n FROM approval_requests WHERE reason=?", (REASON,)).fetchone()
    assert reasons["n"] == 1


def test_ac36_accepted_commit_failure_means_no_side_effect(ops_env):
    service = ops_env.service()
    ops_env.conn.execute(
        "CREATE TRIGGER refuse_accept BEFORE INSERT ON ops_requests "
        "WHEN NEW.phase='accepted' BEGIN SELECT RAISE(ABORT,'disk full'); END")
    ops_env.conn.commit()
    with pytest.raises(sqlite3.DatabaseError):
        service.add_backlog(OPERATOR, "k", "idea")
    with pytest.raises(sqlite3.DatabaseError):
        service.add_policy(OPERATOR, "k", "policy")
    backlog_id = backlog.add(ops_env.conn, "seed", "user", ops_env.wall())
    with pytest.raises(sqlite3.DatabaseError):
        service.transition_backlog(OPERATOR, backlog_id, "note")
    assert ops_env.conn.execute(
        "SELECT COUNT(*) AS n FROM improvement_backlog").fetchone()["n"] == 1
    assert ops_env.conn.execute("SELECT status FROM improvement_backlog").fetchone()[0] == "open"
    assert not ops_env.policy_path.exists()
    assert ops_env.conn.execute("SELECT COUNT(*) AS n FROM ops_policies").fetchone()["n"] == 0


def test_ac36_activity_failure_does_not_fail_the_request(ops_env):
    class Broken:
        def write(self, *args, **kwargs):
            raise OSError("disk")

    service = ops_env.service(activity_log=Broken())
    assert service.add_backlog(OPERATOR, "k", "idea")["id"] > 0
    assert [r["phase"] for r in ops_env.ops_rows()] == ["accepted", "succeeded"]


def test_ac36_audit_connections_commit_with_synchronous_full(ops_env):
    # 呼び出し元が throughput 寄りの設定にしていても、監査の commit 点は FULL にする。
    ops_env.conn.execute("PRAGMA synchronous=NORMAL")
    decide = ops_env.connect()
    decide.execute("PRAGMA synchronous=OFF")
    service = ops_env.service(decide_conn=decide)
    assert ops_env.conn.execute("PRAGMA synchronous").fetchone()[0] == 2
    assert service._decide_conn.execute("PRAGMA synchronous").fetchone()[0] == 2


# ------------------------------------------------------------------ AC-38


def _emit_terminal(store, n):
    return store.emit("ops_request_terminal", f"audit:{n}", {
        "endpoint_code": "backlog_add", "result_code": "ok",
        "authenticated_principal": "operator"})


def test_ac38_cursor_redelivers_same_ids_and_client_deduplicates(ops_env):
    store = EventStore(ops_env.conn, wall_clock=ops_env.wall)
    ids = [_emit_terminal(store, n) for n in range(5)]
    page = store.poll(after=0, limit=3)
    assert [e["id"] for e in page.events] == ids[:3]
    assert store.poll(after=0, limit=3).events == page.events
    assert [e["id"] for e in store.poll(after=ids[2], limit=10).events] == ids[3:]
    cursor = EventCursor()
    assert [e["id"] for e in cursor.consume(page)] == ids[:3]
    assert cursor.consume(page) == []
    assert [e["id"] for e in cursor.consume(store.poll(after=0, limit=10))] == ids[3:]
    assert cursor.position == ids[-1]


@pytest.mark.parametrize("limit", [0, 501, "10"])
def test_ac38_limit_is_bounded(ops_env, limit):
    store = EventStore(ops_env.conn, wall_clock=ops_env.wall)
    with pytest.raises(OpsError) as raised:
        store.poll(after=0, limit=limit)
    assert raised.value.code is ErrorCode.INVALID_ARGUMENT
    assert len(store.poll(after=0, limit=500).events) == 0


def test_ac38_high_watermark_regression_does_not_advance_cursor():
    cursor = EventCursor()
    cursor.consume(EventPage([{"id": 5, "ts": "", "code": "x", "ref": "", "fields": {}}], 5))
    assert cursor.consume(EventPage([{"id": 6, "ts": "", "code": "x", "ref": "", "fields": {}}],
                                    3)) == []
    assert cursor.health_error is True
    assert cursor.position == 5


def test_ac38_insert_failure_keeps_operation_and_reports_health_later(ops_env):
    service = ops_env.service()
    ops_env.conn.execute(
        "CREATE TRIGGER refuse_event BEFORE INSERT ON ops_events "
        "BEGIN SELECT RAISE(ABORT,'events down'); END")
    ops_env.conn.commit()
    first = service.add_backlog(OPERATOR, "k1", "idea")
    assert first["id"] > 0
    assert ops_env.conn.execute("SELECT COUNT(*) AS n FROM ops_events").fetchone()["n"] == 0
    ops_env.conn.execute("DROP TRIGGER refuse_event")
    ops_env.conn.commit()
    service.add_backlog(OPERATOR, "k2", "idea 2")
    codes = [r["code"] for r in ops_env.conn.execute("SELECT code FROM ops_events ORDER BY id")]
    assert codes == ["ops_request_terminal", "event_stream_health"]
    health = ops_env.conn.execute(
        "SELECT fields_json FROM ops_events WHERE code='event_stream_health'").fetchone()
    assert '"failure_count":1' in health["fields_json"]
    # 生成されなかった event は ops_requests との突き合わせでのみ分かる。
    assert len([r for r in ops_env.ops_rows() if r["phase"] == "succeeded"]) == 2


@pytest.mark.parametrize("code,fields", [
    ("ops_request_terminal", {"endpoint_code": "x", "result_code": "ok",
                              "authenticated_principal": "operator", "extra": "1"}),
    ("approval_state_changed", {"state": "rejected", "decision_code": "reject",
                                "decided_by": "理由を含む自由文"}),
    ("job_state_changed", {"job_kind": "ask", "state": "done", "result_code": "two words"}),
    ("guard_state_changed", {"guard_kind": "kill_switch", "state": "x", "generation": 1.5}),
    ("service_health_changed", {"component_code": "api"}),
    ("event_stream_health", {"failure_count": 1, "first_failed_at": "a" * 65,
                             "last_failed_at": None}),
    ("free_text", {}),
])
def test_ac38_every_code_rejects_out_of_schema_fields_and_free_text(ops_env, code, fields):
    store = EventStore(ops_env.conn, wall_clock=ops_env.wall)
    with pytest.raises(EventSchemaError):
        store.emit(code, "ref", fields)
    with pytest.raises(EventSchemaError):
        store.emit_best_effort(code, "ref", fields)
    assert ops_env.conn.execute("SELECT COUNT(*) AS n FROM ops_events").fetchone()["n"] == 0


def test_terminal_is_appended_only_once_per_accepted_request(ops_env):
    store = AuditStore(ops_env.conn, wall_clock=ops_env.wall)
    accepted = store.accept(endpoint="POST /v1/backlog", principal=OPERATOR, asserted_actor=None,
                            peer_pid=None, peer_exe=None, body={}, target_ref="backlog")
    assert store.terminal(accepted.audit_id, code="ok", response={}) is True
    assert store.terminal(accepted.audit_id, code="internal", response={}) is False
    terminals = [(r["target_ref"], r["result_code"]) for r in ops_env.ops_rows()
                 if r["phase"] != "accepted"]
    assert terminals == [(f"audit:{accepted.audit_id}", "ok")]


_VALID_FIELDS = {
    "news_source_freshness": {"name": "boj", "state": "stale", "days": 10, "line_days": 4,
                              "empty": 0},
    "ops_request_terminal": {"endpoint_code": "policy", "result_code": "ok",
                             "authenticated_principal": "operator"},
    "approval_state_changed": {"state": "rejected", "decision_code": "reject",
                               "decided_by": "api:approver"},
    "job_state_changed": {"job_kind": "ask", "state": "done", "result_code": "ok"},
    "guard_state_changed": {"guard_kind": "kill_switch", "state": "released",
                            "generation": 2},
    "service_health_changed": {"component_code": "api", "health_code": "ok"},
    "event_stream_health": {"failure_count": 1, "first_failed_at": None,
                            "last_failed_at": None},
}
_VALID_REF = {
    "news_source_freshness": "news:4",
    "ops_request_terminal": "audit:12",
    "approval_state_changed": "approval:3",
    "job_state_changed": "job:" + "0123456789abcdef" * 2,
    "guard_state_changed": "instance",
    "service_health_changed": "instance",
    "event_stream_health": "instance",
}


@pytest.mark.parametrize("code", sorted(_VALID_FIELDS))
def test_ac38_each_code_accepts_only_its_identifier_as_ref(ops_env, code):
    store = EventStore(ops_env.conn, wall_clock=ops_env.wall)
    assert store.emit(code, _VALID_REF[code], _VALID_FIELDS[code]) >= 1
    others = [ref for other, ref in _VALID_REF.items() if ref != _VALID_REF[code]]
    for ref in ["却下理由の秘密テキスト", "two words", "audit:", "x" * 65, "",
                "audit:1\n", "Audit:1", "job:" + "g" * 32, *others]:
        with pytest.raises(EventSchemaError):
            store.emit(code, ref, _VALID_FIELDS[code])
        with pytest.raises(EventSchemaError):
            store.emit_best_effort(code, ref, _VALID_FIELDS[code])
    assert ops_env.conn.execute("SELECT COUNT(*) AS n FROM ops_events").fetchone()["n"] == 1


def test_ac38_stream_health_after_a_failure_is_recorded_against_the_instance(ops_env):
    store = EventStore(ops_env.conn, wall_clock=ops_env.wall)
    original = store.emit
    calls = {"n": 0}

    def flaky(code, ref, fields, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("disk I/O error")
        return original(code, ref, fields, **kwargs)

    store.emit = flaky
    assert store.emit_best_effort("ops_request_terminal", "audit:1",
                                  _VALID_FIELDS["ops_request_terminal"]) is None
    assert store.emit_best_effort("ops_request_terminal", "audit:2",
                                  _VALID_FIELDS["ops_request_terminal"]) is not None
    refs = [(r["code"], r["ref"]) for r in ops_env.conn.execute(
        "SELECT code,ref FROM ops_events ORDER BY id")]
    assert refs == [("ops_request_terminal", "audit:2"), ("event_stream_health", "instance")]


class _SeamState:
    """kill switch の副作用の入口で hook を呼ぶ StateStore 包み。"""

    def __init__(self, inner, hook):
        self.inner, self.hook = inner, hook

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def reset_kill_switch(self, *args, **kwargs):
        self.hook("killswitch_reset")
        return self.inner.reset_kill_switch(*args, **kwargs)


class _Seams:
    """副作用の入口で、別接続から accepted 行が既に読めるかを記録する。"""

    def __init__(self, env):
        self.env = env
        self.seen: dict[str, list[int]] = {}

    def __call__(self, code: str) -> None:
        reader = sqlite3.connect(self.env.db_path)
        try:
            count = reader.execute(
                "SELECT COUNT(*) FROM ops_requests WHERE endpoint=? AND phase='accepted'",
                (ENDPOINTS[code].route,)).fetchone()[0]
        finally:
            reader.close()
        self.seen.setdefault(code, []).append(count)


def _seamed_call(env, monkeypatch, code):
    from agentic_fx.plugin import switch
    seams = _Seams(env)
    approval_id = env.make_plugin_approval()
    env.state.update(kill_switch_latched=True)
    generation = env.state.load().kill_switch_generation
    order_id = _closed_order(env)
    env.conn.execute(
        "INSERT INTO reflection_attempts(order_id,attempts,last_attempt_at,last_reason) "
        "VALUES (?,?,?,?)", (order_id, 1, "2026-10-05T00:00:00+00:00", "r"))
    backlog_id = backlog.add(env.conn, "seed", "user", env.wall())
    policy_id = insert_policy(env.conn, "既存方針", request_id="seed", now=env.wall())
    env.conn.commit()
    with supervise_requests.transaction(env.conn):
        request_id = supervise_requests.create(
            env.conn, kind="policy_add", target_key="seed", target={}, snapshot={},
            body="b", reason_text="r", now=env.wall())

    future = concurrent.futures.Future()
    future.set_result("answer")

    def ask_submitter(_question):
        seams("ask")
        return future

    class _Improve:
        def submit_manual(self, *, on_prepared=None):
            seams("improve")
            return 1

        def submit_repeat(self, **kwargs):
            return RepeatResult("max_runs", 0, None)

    service = env.service(ask_submitter=ask_submitter, improve_supervisor=_Improve(),
                          state_store=_SeamState(env.state, seams))
    # 決定は approve / retry が approve_candidate、reject が reject_candidate を通る。
    for name, seam in (("approve_candidate", None), ("reject_candidate", "reject")):
        original = getattr(switch, name)

        def wrapped(*args, _original=original, _seam=seam, **kwargs):
            seams(_seam or service.jobs.lookup(_current_job[0]).kind)
            return _original(*args, **kwargs)
        monkeypatch.setattr(switch, name, wrapped)
    for name in ("add", "transition"):
        original = getattr(backlog, name)

        def wrapped(*args, _original=original, _name=name, **kwargs):
            seams("backlog_add" if _name == "add" else code)
            return _original(*args, **kwargs)
        monkeypatch.setattr(backlog, name, wrapped)
    original_reconcile = service_module.reconcile_policy_file

    def reconcile_seam(*args, **kwargs):
        if code in ("policy", "policy_remove", "policy_reconcile"):
            seams(code)
        return original_reconcile(*args, **kwargs)
    monkeypatch.setattr(service_module, "reconcile_policy_file", reconcile_seam)
    original_create = improve_directives.create

    def create(*args, **kwargs):
        seams("supervise_improve_write")
        return original_create(*args, **kwargs)
    monkeypatch.setattr(improve_directives, "create", create)
    digest = change_requests.materials(
        env.conn, None, supervise_requests.get(env.conn, request_id))["digest"]
    for owner, attr, endpoint_code in (
            (change_requests, "register", "request_create"),
            (change_requests, "materials", "request_decide"),
            (supervise_requests, "set_state", "request_withdraw"),
            (supervise_requests, "record_task", "supervise_task")):
        def guarded(*args, _original=getattr(owner, attr), _code=endpoint_code, **kwargs):
            if code == _code:
                seams(_code)
            return _original(*args, **kwargs)
        monkeypatch.setattr(owner, attr, guarded)
    original_cancel = service.jobs.cancel

    def cancel(*args, **kwargs):
        seams("job_cancel")
        return original_cancel(*args, **kwargs)
    monkeypatch.setattr(service.jobs, "cancel", cancel)
    # policy 系の最初の副作用は action 先頭の reconcile なので、その入口 (上の包み) で捕まえる。
    # reflection retry の最初の副作用は DB 書込みなので trigger で入口を捕まえる。
    env.conn.create_function("seam", 1, lambda code: seams(code) or 0)
    env.conn.execute("CREATE TEMP TRIGGER seam_reflection BEFORE DELETE ON reflection_attempts "
                     "BEGIN SELECT seam('reflection_retry'); END")
    env.conn.commit()

    _current_job: list[str] = [""]
    calls = {
        "ask": lambda: service.ask(OPERATOR, "k", "q"),
        "improve": lambda: service.improve(OPERATOR, "k"),
        "approve": lambda: service.approve(APPROVER, approval_id, digest_of(env, approval_id)),
        "retry": lambda: service.retry(APPROVER, approval_id, digest_of(env, approval_id)),
        "reject": lambda: service.reject(APPROVER, approval_id, "x", payload_sha256=digest_of(env, approval_id)),
        "killswitch_reset": lambda: service.reset_kill_switch(APPROVER, generation),
        "reflection_retry": lambda: service.retry_reflection(
            OPERATOR, "k", order_id, expected_attempts=1,
            expected_last_attempt_at="2026-10-05T00:00:00+00:00"),
        "backlog_add": lambda: service.add_backlog(OPERATOR, "k", "idea"),
        "backlog_note": lambda: service.transition_backlog(OPERATOR, backlog_id, "note"),
        "backlog_reject": lambda: service.transition_backlog(OPERATOR, backlog_id, "reject"),
        "backlog_reopen": lambda: service.transition_backlog(OPERATOR, backlog_id, "reopen"),
        "policy": lambda: service.add_policy(OPERATOR, "k", "方針"),
        "policy_remove": lambda: service.remove_policy(OPERATOR, "k", policy_id),
        "policy_reconcile": lambda: service.reconcile_policy(OPERATOR, "k"),
        "job_cancel": lambda: service.cancel_job(OPERATOR, "missing"),
        "supervise_improve_write": lambda: service.supervise_improve_write(
            APPROVER, "k", {"action": "start", "seq": 0, "objective": "指標", "max_runs": 1,
                            "runs": 1,
                            "deadline_at": (env.wall() + timedelta(days=1)).isoformat()}),
        "request_create": lambda: service.request_create(
            APPROVER, "k", {"kind": "policy_add", "text": "t", "reason": "r"}),
        "request_withdraw": lambda: service.request_withdraw(APPROVER, "k", request_id),
        "request_decide": lambda: service.request_decide(APPROVER, request_id, "reject",
                                                         digest),
        "supervise_task": lambda: service.supervise_task(
            APPROVER, "k", {"action": "backlog_add", "text": "x"}),
    }
    original_take = service.jobs.take_next_decision

    def take():
        job = original_take()
        if job is not None:
            _current_job[0] = job.id
        return job
    monkeypatch.setattr(service.jobs, "take_next_decision", take)
    try:
        reply = calls[code]()
    except OpsError:
        reply = None
    if isinstance(reply, dict) and "job_id" in reply:
        wait_job(service, reply["job_id"])
    return seams, calls


@pytest.mark.parametrize("code", sorted(c for c, e in ENDPOINTS.items() if e.mutating))
def test_ac36_accepted_is_durable_before_the_first_side_effect(ops_env, monkeypatch, code):
    seams, calls = _seamed_call(ops_env, monkeypatch, code)
    assert set(calls) == {c for c, e in ENDPOINTS.items() if e.mutating}
    assert seams.seen.get(code), f"side-effect seam for {code} was not reached"
    assert seams.seen[code] == [1] * len(seams.seen[code]), seams.seen


@pytest.mark.parametrize("kind", ["ask", "ask_failed", "improve", "reject", "reject_failed"])
def test_terminal_row_exists_before_the_job_is_seen_terminal(ops_env, kind):
    # polling で終端状態が見えた時点で、監査の終端行が別接続から読めること。
    future = concurrent.futures.Future()
    if kind == "ask_failed":
        future.set_exception(RuntimeError("boom"))
    else:
        future.set_result("answer")
    service = ops_env.service(ask_submitter=lambda q: future, improve_supervisor=_Improve())
    seen = []
    original = service.jobs.finish

    def observed_finish(job, **kwargs):
        reader = ops_env.connect()
        try:
            row = reader.execute(
                "SELECT phase FROM ops_requests WHERE target_ref=?",
                (f"audit:{job.audit_id}",)).fetchone()
        finally:
            reader.close()
        seen.append(None if row is None else row["phase"])
        return original(job, **kwargs)

    service.jobs.finish = observed_finish
    if kind in ("ask", "ask_failed"):
        reply = service.ask(OPERATOR, "k-ask", QUESTION)
    elif kind == "improve":
        reply = service.improve(OPERATOR, "k-imp")
    else:
        approval = ops_env.make_plugin_approval(name="p1", mission_id=1)
        if kind == "reject_failed":
            def failing(_job):
                raise OpsError(ErrorCode.INVALID_STATE)
            service._execute_decision = failing
        reply = service.reject(APPROVER, approval, REASON, payload_sha256=digest_of(ops_env, approval))
    job = wait_job(service, reply["job_id"])
    failed = kind.endswith("_failed")
    expected = "failed" if failed else "succeeded"
    assert job["state"] == ("failed" if failed else "done")
    assert seen == [expected]


def _terminal_phases(ops_env, audit_id):
    reader = ops_env.connect()
    try:
        return [r["phase"] for r in reader.execute(
            "SELECT phase FROM ops_requests WHERE target_ref=?",
            (f"audit:{audit_id}",)).fetchall()]
    finally:
        reader.close()


@pytest.mark.parametrize("kind,fault", [("ask", "lane"), ("ask", "insert"),
                                        ("reject", "insert")])
def test_job_whose_terminal_audit_cannot_be_written_is_not_done(ops_env, monkeypatch,
                                                                 kind, fault):
    # 終端行を書けない job を done にすると「done なら終端行がある」が崩れる。
    future = concurrent.futures.Future()
    future.set_result("answer")
    state = {"armed": False}

    def submitter(_question):
        state["armed"] = True
        return future

    service = ops_env.service(ask_submitter=submitter, improve_supervisor=_Improve())
    if fault == "lane":
        original_lane = service._ops_lane

        def lane(deadline):
            if state["armed"]:
                raise OpsError(ErrorCode.DATABASE_BUSY)
            return original_lane(deadline)

        monkeypatch.setattr(service, "_ops_lane", lane)
    else:
        target = service.audit if kind == "ask" else service._decide_audit

        def broken(*_args, **_kwargs):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(target, "terminal", broken)
    if kind == "ask":
        reply = service.ask(OPERATOR, "k-audit", QUESTION)
    else:
        approval = ops_env.make_plugin_approval(name="p1", mission_id=1)
        reply = service.reject(APPROVER, approval, REASON, payload_sha256=digest_of(ops_env, approval))
    job = wait_job(service, reply["job_id"])
    assert (job["state"], job["result_code"]) == ("failed", "audit_write_failed")
    audit_id = service.jobs.lookup(reply["job_id"]).audit_id
    assert _terminal_phases(ops_env, audit_id) == []
    monkeypatch.undo()
    service.recover_after_journal()
    assert _terminal_phases(ops_env, audit_id) == ["outcome_unknown"]
