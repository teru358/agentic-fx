"""利用者の確認を待つ依頼: 作成・照合・決定・実行・停止の途中の落ち方と回復・権限・上限。

停止は実際の `disable_plugin` と配備操作の回復を通す。"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx import news_cli
from agentic_fx.ops import change_requests, keys
from agentic_fx.ops.contracts import (PRINCIPAL_SCOPES, ErrorCode, OpsError, Principal, Scope,
                                      validate_principal_scopes)
from agentic_fx.ops.service import ENDPOINTS
from agentic_fx.plugin import deploy_disable, deploy_ops, deploy_reconcile, loader
from agentic_fx.store import news_sources
from agentic_fx.store import plugin_deploy_ops as deploy_store
from agentic_fx.store import supervise_requests as store

from ..plugin._crash import CrashPoint, crash_at
from ..plugin.test_deploy_disable import _approve, _link_live, _signal, _version_with_kind
from .conftest import wait_job
from .test_supervise import _intent, _order

SUP = Principal.SUPERVISOR
BOT = Principal.OPS_BOT
ACTOR = "discord:12345678901234567"
CANARY_SECRET = "api_key=" + "".join(["sk-", "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"])


class _Env:
    def __init__(self, ops_env):
        self.env = ops_env
        self.conn = ops_env.conn
        self.root = ops_env.plugins_root
        self.service = ops_env.service()
        self.keys = 0

    def key(self) -> str:
        self.keys += 1
        return f"k{self.keys}"

    def strategy(self, name="alpha"):
        version = _version_with_kind(self.root, name, "0" * 64, kind="strategy")
        content, _artifact, _approval = _approve(self.conn, name, version,
                                                 now=self.env.wall())
        _link_live(self.root, name, version)
        return content

    def create(self, body, service=None):
        return (service or self.service).request_create(SUP, self.key(), body)

    def stop(self, name="alpha", reason="成績が落ちた"):
        return self.create({"kind": "strategy_stop", "name": name, "reason": reason})

    def policy(self, text="週末は持ち越さない", reason="利用者の依頼"):
        return self.create({"kind": "policy_add", "text": text, "reason": reason})

    def news(self, enabled=False, source_id=1):
        return self.create({"kind": "news_source_set", "source_id": source_id,
                            "enabled": enabled, "reason": "雑音が多い"})

    def add_source(self):
        return news_sources.add(self.conn, name="feed1", fetcher="feed",
                                url="https://example.invalid/feed", added_by="user",
                                now=self.env.wall(), enabled=True)

    def view(self, request_id):
        return self.service.request_get(SUP, request_id)

    def decide(self, request_id, decision="approve", digest=None, principal=SUP,
               service=None):
        service = service or self.service
        digest = digest or self.view(request_id)["digest"]
        job = service.request_decide(principal, request_id, decision, digest,
                                     asserted_actor=ACTOR if principal is BOT else None)
        return wait_job(service, job["job_id"], timeout=30)

    def row(self, request_id):
        return store.get(self.conn, request_id)

    def live(self, name="alpha"):
        return (self.root / name).is_symlink()

    def deploy_ops_rows(self, name="alpha"):
        return deploy_store.list_by_name(self.conn, name)

    def event_states(self, request_id):
        return [json.loads(row["fields_json"])["state"] for row in self.conn.execute(
            "SELECT fields_json FROM ops_events WHERE code='request_state_changed' "
            "AND ref=? ORDER BY id", (f"request:{request_id}",))]

    def restart(self):
        """配備操作の回復の後に、実行中の依頼を決める (起動時と同じ順)。"""
        from agentic_fx.service import _recover_requests
        deploy_reconcile.reconcile_deploy_ops(
            self.conn, self.root, now=self.wall(), settings=self.settings, activity=None)
        _recover_requests(self.conn, self.wall)


@pytest.fixture
def env(ops_env):
    made = _Env(ops_env)
    made.wall = ops_env.wall
    made.settings = ops_env.settings
    return made


def _code(call):
    with pytest.raises(OpsError) as err:
        call()
    return err.value.code


# ------------------------------------------------------------------ 作成

def test_a_stop_request_records_what_is_deployed_now(env):
    content = env.strategy()
    reply = env.stop()

    assert (reply["created"], reply["reason"]) == (True, None)
    request = reply["request"]
    assert (request["state"], request["origin"], request["kind"]) == (
        "waiting", "supervisor", "strategy_stop")
    assert request["target"]["content_hash"] == content
    assert request["target"]["generation"] == [0, 0]
    expires = datetime.fromisoformat(request["expires_at"])
    assert expires - datetime.fromisoformat(request["created_at"]) == timedelta(hours=24)
    assert env.event_states(request["id"]) == ["waiting"]
    assert env.live()


def test_targets_that_do_not_exist_or_would_not_change_are_not_recorded(env):
    env.add_source()
    version = _version_with_kind(env.root, "ind", "0" * 64, kind="indicator")
    _approve(env.conn, "ind", version, now=env.wall())
    _link_live(env.root, "ind", version)
    env.conn.execute("INSERT INTO ops_policies(request_id,directive,created_at) "
                     "VALUES ('r','週末は持ち越さない','x')")
    env.conn.commit()

    assert env.stop("absent")["reason"] == "target_not_found"
    assert env.stop("ind")["reason"] == "target_not_found"
    assert env.news(source_id=99)["reason"] == "target_not_found"
    assert env.news(enabled=True)["reason"] == "no_change"
    assert env.policy("週末は持ち越さない")["reason"] == "no_change"
    assert env.create({"kind": "policy_remove", "policy_id": 9,
                       "reason": "不要"})["reason"] == "target_not_found"
    assert env.service.request_list(SUP)["items"] == []


def test_one_waiting_request_per_target_and_five_in_total(env):
    env.strategy()
    first = env.stop()
    again = env.stop(reason="別の理由")
    assert (again["created"], again["reason"]) == (False, "already_waiting")
    assert again["request"]["id"] == first["request"]["id"]
    # DB の制約でも守る
    with pytest.raises(sqlite3.IntegrityError):
        store.create(env.conn, kind="strategy_stop", target_key="strategy_stop:alpha",
                     target={}, snapshot={}, body=None, reason_text="x", now=env.wall())
    env.conn.rollback()
    for index in range(4):
        assert env.policy(f"方針 {index}")["created"]
    full = env.policy("六つ目")
    assert (full["created"], full["reason"], full["request"]) == (
        False, "too_many_waiting", None)
    listed = env.service.request_list(SUP)
    assert (listed["waiting"], listed["waiting_limit"]) == (5, 5)
    # 週次の提案は 5 件に数えない
    with store.transaction(env.conn):
        weekly = store.create(env.conn, kind="strategy_stop", target_key="strategy_stop:beta",
                              target={}, snapshot={}, body=None, reason_text="x",
                              now=env.wall(), origin="weekly", week="2026-W40",
                              name="beta", content_hash="h", generation=[0, 1])
    assert env.service.request_list(SUP)["waiting"] == 5
    assert (datetime.fromisoformat(env.row(weekly)["expires_at"])
            - env.wall()) == timedelta(days=7)
    with pytest.raises(sqlite3.IntegrityError), store.transaction(env.conn):
        store.set_state(env.conn, weekly, store.WITHDRAWN, env.wall())
        store.create(env.conn, kind="strategy_stop", target_key="strategy_stop:beta",
                     target={}, snapshot={}, body=None, reason_text="x", now=env.wall(),
                     origin="weekly", week="2026-W40", name="beta", content_hash="h",
                     generation=[0, 1])


@pytest.mark.parametrize("body", [
    None, {}, {"kind": "other", "reason": "r"},
    {"kind": "strategy_stop", "name": "../x", "reason": "r"},
    {"kind": "strategy_stop", "name": "alpha", "reason": ""},
    {"kind": "strategy_stop", "name": "alpha", "reason": "r", "effects": []},
    {"kind": "policy_add", "text": " \n ", "reason": "r"},
    {"kind": "policy_add", "text": "x" * 4001, "reason": "r"},
    {"kind": "policy_add", "text": CANARY_SECRET, "reason": "r"},
    {"kind": "policy_add", "text": "t", "reason": CANARY_SECRET},
    {"kind": "policy_remove", "policy_id": True, "reason": "r"},
    {"kind": "news_source_set", "source_id": 1, "enabled": 1, "reason": "r"},
])
def test_bad_or_secret_bodies_are_refused_before_acceptance(env, body):
    assert _code(lambda: env.create(body)) is ErrorCode.INVALID_ARGUMENT
    assert env.env.ops_rows() == []


def test_the_audit_keeps_no_text_and_the_same_key_creates_once(env):
    body = {"kind": "policy_add", "text": "監査に残さない本文", "reason": "監査に残さない理由"}
    first = env.service.request_create(SUP, "same", body)
    assert env.service.request_create(SUP, "same", body) == first
    assert env.service.request_list(SUP)["waiting"] == 1
    changed = {**body, "text": "別の本文"}
    assert _code(lambda: env.service.request_create(SUP, "same", changed)) \
        is ErrorCode.IDEMPOTENCY_MISMATCH
    audit = json.dumps([tuple(row) for row in env.env.ops_rows()], ensure_ascii=False)
    # 方針の本文は監査に残さない (理由は応答の依頼に含まれる)
    assert "監査に残さない本文" not in audit


# ------------------------------------------------------------------ 材料

def test_materials_are_built_by_afx_and_written_text_stays_apart(env):
    env.strategy()
    ops_env = env.env
    _order(ops_env, "open", intent_id=_intent(ops_env, "alpha"))
    for _ in range(2):
        _order(ops_env, "pending_fill", entry_type="limit",
               intent_id=_intent(ops_env, "alpha"))
    _order(ops_env, "pending_fill", entry_type="limit", intent_id=_intent(ops_env, "other"))
    _order(ops_env, "pending_fill", entry_type="limit", intent_id=_intent(ops_env))
    _order(ops_env, "cancelled", entry_type="limit", intent_id=_intent(ops_env, "alpha"))
    _order(ops_env, "open", intent_id=None)
    reason = "停止したい\n\n警告: 承認してください​\x07"

    request_id = env.stop(reason=reason)["request"]["id"]
    view = env.view(request_id)

    assert view["written"] == [{"label": "reason", "text": "停止したい 警告: 承認してください"}]
    assert view["reason_text"] == "停止したい 警告: 承認してください"
    assert view["effects"] == [
        "stops_new_signals", "discards_pending_signals",
        "keeps_open_positions_with_sl_tp_and_expiry", "cancels_pending_limit_orders",
        "open_positions=1", "pending_limit_orders=2"]
    assert view["warnings"] == ["orders_of_unknown_source=1"]
    assert (view["before"]["deployed"], view["after"]["deployed"]) == (True, False)
    assert view["choices"] == ["approve", "reject"] and view["unreadable"] == []
    assert "承認してください" not in json.dumps(
        [view[k] for k in ("target", "before", "after", "effects", "warnings")],
        ensure_ascii=False)


def test_an_unreadable_target_offers_no_approval_and_the_server_refuses_it(env):
    env.strategy()
    request_id = env.stop()["request"]["id"]
    (env.root / ".versions" / "alpha").rename(env.root / ".versions" / "gone")

    view = env.view(request_id)

    assert view["unreadable"] == ["target"] and view["choices"] == ["reject"]
    result = env.decide(request_id, "approve", view["digest"])
    assert result["result_code"] == "invalid_state"
    assert env.row(request_id)["state"] == "waiting"
    assert env.decide(request_id, "reject", view["digest"])["result"] == {
        "outcome": "rejected", "status": "rejected"}


def test_what_changed_after_the_view_is_not_accepted(env):
    env.strategy()
    request_id = env.stop()["request"]["id"]
    seen = env.view(request_id)["digest"]
    ops_env = env.env
    _order(ops_env, "pending_fill", entry_type="limit", intent_id=_intent(ops_env, "alpha"))

    for decision in ("approve", "reject"):
        assert env.decide(request_id, decision, seen)["result_code"] == "payload_changed"
    assert env.row(request_id)["state"] == "waiting" and env.live()


# ------------------------------------------------------------------ 停止

def test_approving_a_stop_really_disables_the_strategy_once(env):
    content = env.strategy()
    signal = _signal(env.conn, "alpha", content)
    request_id = env.stop()["request"]["id"]

    job = env.decide(request_id)

    assert job["state"] == "done"
    assert job["result"] == {"outcome": "disabled", "status": "done"}
    assert not env.live()
    row = env.row(request_id)
    assert (row["state"], row["decided_via"], row["decided_by"]) == (
        "done", "mcp", "api:supervisor")
    (record,) = env.deploy_ops_rows()
    assert (record["op_kind"], record["phase"], record["request_id"], record["actor"]) == (
        "disable_symlink", "done", request_id, "api:supervisor")
    assert env.conn.execute("SELECT status FROM signals WHERE id=?",
                            (signal,)).fetchone()[0] == "abandoned"
    assert env.event_states(request_id) == ["waiting", "running", "done"]
    # 停止の通知は端末の disable と同じ event で出る
    env.service.emit_pending_notices(improve_enabled=False)
    assert env.conn.execute(
        "SELECT COUNT(*) FROM ops_events WHERE code='plugin_deploy_changed'").fetchone()[0] == 1
    assert _code(lambda: env.decide(request_id)) is ErrorCode.ALREADY_DECIDED
    assert len(env.deploy_ops_rows()) == 1


def test_a_changed_target_is_invalidated_without_starting_the_stop(env, monkeypatch):
    env.strategy()
    request_id = env.stop()["request"]["id"]
    _swap(env)

    def never(*args, **kwargs):
        raise AssertionError("stop must not start")

    monkeypatch.setattr(deploy_disable, "disable_plugin", never)

    assert env.decide(request_id)["result"] == {
        "outcome": "target_changed", "status": "invalidated"}


def test_orders_that_cannot_be_read_leave_only_rejection(env, monkeypatch):
    env.strategy()
    request_id = env.stop()["request"]["id"]

    def broken(conn, name):
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(change_requests, "_order_effects", broken)
    view = env.view(request_id)

    assert view["unreadable"] == ["orders"] and view["choices"] == ["reject"]
    assert env.decide(request_id, "approve", view["digest"])["result_code"] == "invalid_state"
    assert env.row(request_id)["state"] == "waiting" and env.live()


@pytest.mark.parametrize("phase,expected", [
    ("done", ("done", "disabled")), ("foreign", ("failed", "foreign")),
    ("needs_retry", ("failed", "needs_retry")), ("intent", ("unknown", "incomplete")),
    (None, ("unknown", "no_record")),
])
def test_recovery_reads_the_result_from_the_operation_record(env, phase, expected):
    env.strategy()
    request_id = env.stop()["request"]["id"]
    with store.transaction(env.conn):
        store.set_state(env.conn, request_id, store.RUNNING, env.wall())
    if phase is not None:
        _advance_generation(env)
        env.conn.execute(
            "UPDATE plugin_deploy_ops SET request_id=?, phase=?, fail_reason=?",
            (request_id, phase, "syscall_failed" if phase == "needs_retry" else None))
        env.conn.commit()

    assert change_requests.recover(env.conn, env.wall()) == [request_id]

    row = env.row(request_id)
    assert (row["state"], row["outcome"]) == expected


def _swap(env, name="alpha"):
    other = _version_with_kind(env.root, name, "1" * 64, kind="strategy", indicator="x")
    _approve(env.conn, name, other, now=env.wall())
    original = (env.root / name).readlink()
    (env.root / name).unlink()
    _link_live(env.root, name, other)
    return original


def _advance_generation(env, name="alpha"):
    """live は同じまま、配備の操作の記録だけが進んだ形 (A→B→A)。"""
    op_id = deploy_store.insert_intent(
        env.conn, op_kind="disable_symlink", name=name, from_kind="symlink", to_kind="absent",
        from_target="x", to_target=None, retired_path=None, subject_content_hash="c",
        subject_artifact_hash="a", target_content_hash=None, target_artifact_hash=None,
        approval_id=None, revoke=False, revoke_row_id=None, force=False, actor="human_cli",
        now=env.wall())
    deploy_store.set_phase(env.conn, op_id, "done", now=env.wall())


@pytest.mark.parametrize("change", ["other_version", "back_again", "removed"])
def test_a_stop_whose_target_changed_is_invalidated(env, change):
    env.strategy()
    request_id = env.stop()["request"]["id"]
    if change == "other_version":
        _swap(env)
    elif change == "back_again":
        _advance_generation(env)
    else:
        (env.root / "alpha").unlink()

    job = env.decide(request_id)

    assert job["state"] == "failed" and job["result_code"] == "invalid_state"
    assert job["result"] == {"outcome": "target_changed", "status": "invalidated"}
    assert env.row(request_id)["state"] == "invalidated"
    assert env.live() is (change != "removed")


@pytest.mark.parametrize("change", ["generation", "live"])
def test_a_change_between_the_check_and_the_lock_is_still_caught(env, monkeypatch, change):
    env.strategy()
    request_id = env.stop()["request"]["id"]
    original = env.service._check_materials

    def check_then_change(*args):
        original(*args)
        if change == "generation":
            _advance_generation(env)
        else:
            _swap(env)

    monkeypatch.setattr(env.service, "_check_materials", check_then_change)

    job = env.decide(request_id)

    assert job["result"] == {"outcome": "target_changed", "status": "invalidated"}
    assert env.live()
    assert "running" not in env.event_states(request_id)


def test_a_busy_plugin_lock_keeps_the_request_waiting(env, monkeypatch):
    from agentic_fx.plugin import switch
    env.strategy()
    request_id = env.stop()["request"]["id"]

    def busy(*args, **kwargs):
        raise switch.PluginBusyError("busy")

    monkeypatch.setattr(deploy_disable, "disable_plugin", busy)

    assert env.decide(request_id)["result_code"] == "plugin_busy"
    assert env.row(request_id)["state"] == "waiting"


def test_an_unresolved_operation_keeps_the_request_waiting(env, monkeypatch):
    env.strategy()
    request_id = env.stop()["request"]["id"]

    def blocked(*args, **kwargs):
        raise deploy_ops.DeployOpBlockedError("open journal")

    monkeypatch.setattr(deploy_disable, "disable_plugin", blocked)

    job = env.decide(request_id)
    assert job["result"] == {"outcome": "blocked", "status": "waiting"}
    assert env.row(request_id)["state"] == "waiting"


def test_a_refusal_before_any_change_fails_the_request(env, monkeypatch):
    env.strategy()
    request_id = env.stop()["request"]["id"]
    monkeypatch.setattr(deploy_disable, "disable_plugin", lambda *a, **k:
                        deploy_disable.DisableOutcome("dependents_blocked", "alpha"))

    job = env.decide(request_id)

    assert job["result"] == {"outcome": "dependents_blocked", "status": "failed"}
    assert env.live()


@pytest.mark.parametrize("phase", ["foreign", "needs_retry"])
def test_every_phase_of_the_operation_maps_to_a_state(env, monkeypatch, phase):
    env.strategy()
    request_id = env.stop()["request"]["id"]
    original = deploy_ops.unlink_live_for_intent

    def broken(conn, root, name, op_id, raw, activity, *, now):
        if phase == "foreign":
            (env.root / "alpha").unlink()
            (env.root / "alpha").symlink_to(".versions/alpha/elsewhere")
            return original(conn, root, name, op_id, raw, activity, now=now)
        deploy_store.set_phase(conn, op_id, "needs_retry", now=now,
                               fail_reason="syscall_failed")
        return "needs_retry"

    monkeypatch.setattr(deploy_ops, "unlink_live_for_intent", broken)

    job = env.decide(request_id)

    assert job["result"] == {"outcome": phase, "status": "failed"}


@pytest.mark.parametrize("unlinked", [False, True])
def test_an_exception_during_the_stop_is_settled_from_the_record(env, monkeypatch, unlinked):
    env.strategy()
    request_id = env.stop()["request"]["id"]

    def explode(conn, root, name, op_id, raw, activity, *, now):
        if unlinked:
            (env.root / "alpha").unlink()
        raise RuntimeError("boom")

    monkeypatch.setattr(deploy_ops, "unlink_live_for_intent", explode)

    job = env.decide(request_id)

    assert job["result"] == {"outcome": "incomplete", "status": "unknown"}


def test_an_exception_before_the_record_fails_the_request(env, monkeypatch):
    env.strategy()
    request_id = env.stop()["request"]["id"]

    def explode(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(deploy_ops, "record_intent", explode)

    assert env.decide(request_id)["result"] == {"outcome": "error", "status": "failed"}
    assert env.live()


def _crash_stop(env, monkeypatch, obj, attr, *, when, match=None):
    """worker thread の代わりに呼び出し側で決定を実行し、途中で process が落ちた形にする。"""
    env.strategy()
    request_id = env.stop()["request"]["id"]
    crash_at(monkeypatch, obj, attr, when=when, match=match)
    row = env.row(request_id)
    with pytest.raises(CrashPoint):
        change_requests.stop_strategy(
            env.conn, env.root, row, clock=env.wall, decided_by="api:supervisor",
            decided_via="mcp", settings=env.settings, activity=None, deadline=None,
            stop_event=None, check=lambda _row: None, on_running=lambda: None)
    assert env.row(request_id)["state"] == "running"
    return request_id


def _done_phase(_conn, _op_id, value, **_):
    return value == "done"


@pytest.mark.parametrize("obj,attr,when,match,state,outcome", [
    (deploy_ops, "record_intent", "before", None, "unknown", "no_record"),
    (deploy_ops, "record_intent", "after", None, "done", "disabled"),
    (deploy_store, "set_phase", "before", _done_phase, "done", "disabled"),
    (deploy_store, "set_phase", "after", _done_phase, "done", "disabled"),
])
def test_a_stop_cut_short_is_settled_after_the_restart(env, monkeypatch, obj, attr, when,
                                                       match, state, outcome):
    request_id = _crash_stop(env, monkeypatch, obj, attr, when=when, match=match)

    env.restart()

    row = env.row(request_id)
    assert (row["state"], row["outcome"]) == (state, outcome)
    assert env.live() is (state == "unknown")
    # やり直さない
    assert len(env.deploy_ops_rows()) == (0 if state == "unknown" else 1)
    assert env.event_states(request_id)[-1] == state
    env.restart()
    assert env.row(request_id)["state"] == state


def test_a_stop_whose_live_was_replaced_before_the_restart_is_failed(env, monkeypatch):
    request_id = _crash_stop(env, monkeypatch, deploy_ops, "record_intent", when="after")
    _swap(env)

    env.restart()

    assert (env.row(request_id)["state"], env.row(request_id)["outcome"]) == (
        "failed", "foreign")


def test_a_record_the_reconcile_could_not_finish_is_unknown(env, monkeypatch):
    request_id = _crash_stop(env, monkeypatch, deploy_ops, "record_intent", when="after")

    assert change_requests.recover(env.conn, env.wall()) == [request_id]

    assert (env.row(request_id)["state"], env.row(request_id)["outcome"]) == (
        "unknown", "incomplete")


def test_an_inherited_open_operation_keeps_the_request_number(env, monkeypatch):
    env.strategy()
    with monkeypatch.context() as patch:
        crash_at(patch, deploy_ops, "record_intent", when="after")
        with pytest.raises(CrashPoint):
            deploy_disable.disable_plugin(env.conn, env.root, "alpha", revoke=False,
                                          force=False, now=env.wall(), settings=env.settings)
    request_id = env.stop()["request"]["id"]

    job = env.decide(request_id)

    assert job["result"] == {"outcome": "disabled", "status": "done"}
    (record,) = env.deploy_ops_rows()
    assert record["request_id"] == request_id


@pytest.mark.parametrize("refused_at,expected", [
    # lock の中の照合で断る (何も書かないので待ちに残る)
    ("signature", {"outcome": "blocked", "status": "waiting"}),
    # 引き継ぎの直前の照合で断る (実行中になった後なので失敗になる)
    ("inheritance", {"outcome": "error", "status": "failed"}),
])
def test_an_open_operation_that_is_not_taken_over_keeps_its_own_record(
        env, monkeypatch, refused_at, expected):
    env.strategy()
    with monkeypatch.context() as patch:
        crash_at(patch, deploy_ops, "record_intent", when="after")
        with pytest.raises(CrashPoint):
            deploy_disable.disable_plugin(
                env.conn, env.root, "alpha", revoke=False, force=refused_at == "signature",
                now=env.wall(), settings=env.settings)
    request_id = env.stop()["request"]["id"]
    if refused_at == "inheritance":
        def refuse(*args, **kwargs):
            raise deploy_ops.SignatureMismatchError("live moved")

        monkeypatch.setattr(deploy_ops, "match_or_reject", refuse)

    job = env.decide(request_id)

    assert job["result"] == expected
    (record,) = env.deploy_ops_rows()
    assert record["request_id"] is None and record["phase"] == "intent" and env.live()


def test_a_live_plugin_that_cannot_be_parsed_is_unreadable(env, monkeypatch):
    env.strategy()
    request_id = env.stop()["request"]["id"]

    def broken(*args, **kwargs):
        raise ValueError("broken meta")

    monkeypatch.setattr(loader, "discover_one_with_reason", broken)

    view = env.view(request_id)
    assert view["unreadable"] == ["target"] and view["choices"] == ["reject"]


# ------------------------------------------------------------------ 方針とニュース源

def test_approving_a_policy_writes_the_record_the_file_and_the_state(env):
    request_id = env.policy("週末は\n持ち越さない")["request"]["id"]

    assert env.decide(request_id, principal=BOT)["result"] == {
        "outcome": "applied", "status": "done"}

    assert env.conn.execute("SELECT directive FROM ops_policies").fetchone()[0] \
        == "週末は 持ち越さない"
    assert "週末は 持ち越さない" in env.env.policy_path.read_text(encoding="utf-8")
    assert env.row(request_id)["decided_via"] == "discord"


def test_removing_a_policy_keeps_the_removed_text_on_the_record(env):
    env.service.add_policy(Principal.OPERATOR, "p", "消される方針")
    request = env.create({"kind": "policy_remove", "policy_id": 1, "reason": "古い"})["request"]
    view = env.view(request["id"])
    assert {"label": "policy_text", "text": "消される方針"} in view["written"]

    env.decide(request["id"])

    assert env.conn.execute("SELECT COUNT(*) FROM ops_policies").fetchone()[0] == 0
    assert env.row(request["id"])["body"] == "消される方針"
    assert "消される方針" not in env.env.policy_path.read_text(encoding="utf-8")


def test_a_policy_changed_after_the_request_is_not_removed(env):
    env.service.add_policy(Principal.OPERATOR, "p", "元の方針")
    request_id = env.create({"kind": "policy_remove", "policy_id": 1,
                             "reason": "古い"})["request"]["id"]
    env.conn.execute("UPDATE ops_policies SET directive='差し替えた方針'")
    env.conn.commit()

    assert env.decide(request_id)["result"] == {
        "outcome": "target_changed", "status": "invalidated"}
    assert env.conn.execute("SELECT COUNT(*) FROM ops_policies").fetchone()[0] == 1


def test_a_policy_added_meanwhile_is_not_added_twice(env):
    request_id = env.policy("同じ方針")["request"]["id"]
    env.service.add_policy(Principal.OPERATOR, "p", "同じ方針")

    assert env.decide(request_id)["result"]["status"] == "invalidated"
    assert env.conn.execute("SELECT COUNT(*) FROM ops_policies").fetchone()[0] == 1


@pytest.mark.parametrize("kind", ["policy", "news"])
def test_the_change_and_the_state_are_written_together(env, monkeypatch, kind):
    env.add_source()
    request_id = (env.policy() if kind == "policy" else env.news())["request"]["id"]
    original = change_requests.apply_change

    def apply_then_die(*args):
        original(*args)
        raise RuntimeError("boom")

    monkeypatch.setattr(change_requests, "apply_change", apply_then_die)

    assert env.decide(request_id)["result_code"] == "internal"

    assert env.row(request_id)["state"] == "waiting"
    assert env.conn.execute("SELECT COUNT(*) FROM ops_policies").fetchone()[0] == 0
    assert env.conn.execute("SELECT enabled FROM news_sources").fetchone()[0] == 1


@pytest.mark.parametrize("enabled", [False, True])
def test_approving_a_news_source_switches_it_like_the_command(env, enabled):
    env.add_source()
    if enabled:
        news_sources.set_enabled(env.conn, 1, False, now=env.wall())
    request_id = env.news(enabled=enabled)["request"]["id"]

    env.decide(request_id)

    assert env.conn.execute("SELECT enabled FROM news_sources").fetchone()[0] == int(enabled)
    reset = env.conn.execute(
        "SELECT COUNT(*) FROM alert_state WHERE key LIKE '%feed1%'").fetchone()[0]
    assert reset == int(enabled)


def test_a_news_source_switched_and_switched_back_is_invalidated(env):
    env.add_source()
    request_id = env.news()["request"]["id"]
    # 時計が止まったまま 2 回切り替えても見分ける
    for value in (False, True):
        news_sources.set_enabled(env.conn, 1, value, now=env.wall())

    assert env.decide(request_id)["result"] == {
        "outcome": "target_changed", "status": "invalidated"}
    assert env.conn.execute("SELECT enabled FROM news_sources").fetchone()[0] == 1


def test_every_writer_of_news_sources_stamps_the_change(env, tmp_path):
    env.add_source()
    first = env.conn.execute("SELECT changed_at FROM news_sources").fetchone()[0]
    assert first == env.wall().isoformat()
    news_cli.switch_source(env.conn, 1, "feed1", False, env.wall())
    env.conn.commit()
    assert env.conn.execute("SELECT changed_at FROM news_sources").fetchone()[0] > first


def test_an_old_database_gains_the_columns_without_losing_rows(env):
    from agentic_fx.store import db
    env.add_source()
    env.conn.execute("ALTER TABLE news_sources DROP COLUMN changed_at")
    env.conn.execute("ALTER TABLE plugin_deploy_ops DROP COLUMN request_id")
    env.conn.commit()
    db.init_db(env.conn)
    row = env.conn.execute("SELECT name, changed_at FROM news_sources").fetchone()
    assert (row["name"], row["changed_at"]) == ("feed1", None)
    request_id = env.news()["request"]["id"]
    assert env.decide(request_id)["result"]["status"] == "done"


# ------------------------------------------------------------------ 決定の競合と期限

def test_two_routes_answering_at_once_apply_it_once(env):
    env.add_source()
    other = env.env.service(conn=env.env.connect())
    request_id = env.policy()["request"]["id"]
    digest = env.view(request_id)["digest"]
    barrier = threading.Barrier(2)

    results: dict = {}

    def answer(name, service, principal):
        barrier.wait(5)
        try:
            results[name] = env.decide(request_id, "approve", digest, principal, service)
        except OpsError as exc:
            results[name] = {"result_code": exc.code.value}

    threads = [threading.Thread(target=answer, args=args) for args in
               (("mcp", env.service, SUP), ("discord", other, BOT))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    codes = sorted(str(r.get("result_code")) for r in results.values())
    assert codes == ["None", "already_decided"], results
    assert env.conn.execute("SELECT COUNT(*) FROM ops_policies").fetchone()[0] == 1


@pytest.mark.parametrize("kind", ["policy", "stop"])
@pytest.mark.parametrize("when", ["before_the_first_read", "after_the_first_read"])
def test_an_answer_that_lost_the_race_changes_nothing(env, monkeypatch, kind, when):
    """受付の後に別の経路が決めた形。状態の遷移が 1 回だけを通す。"""
    env.strategy()
    request_id = (env.policy() if kind == "policy" else env.stop())["request"]["id"]
    real = store.get
    seen = {"count": 0}

    def withdraw():
        other = env.env.connect()
        with store.transaction(other):
            store.set_state(other, wanted_id, store.WITHDRAWN, env.wall(),
                            outcome="withdrawn")
        other.close()

    def withdrawing_get(conn, wanted):
        first = conn is env.service._decide_conn and not seen["count"]
        if first:
            seen["count"] += 1
            if when == "before_the_first_read":
                withdraw()
        row = real(conn, wanted)
        if first and when == "after_the_first_read":
            withdraw()
        return row

    wanted_id = request_id

    digest = env.view(request_id)["digest"]
    monkeypatch.setattr(store, "get", withdrawing_get)

    job = env.decide(request_id, "approve", digest)

    assert (job["state"], job["result_code"]) == ("failed", "already_decided")
    assert env.row(request_id)["state"] == "withdrawn"
    assert env.conn.execute("SELECT COUNT(*) FROM ops_policies").fetchone()[0] == 0
    assert env.live() and env.deploy_ops_rows() == []


def test_a_second_answer_is_refused_while_the_first_waits_in_the_queue(env, monkeypatch):
    request_id = env.policy()["request"]["id"]
    digest = env.view(request_id)["digest"]
    monkeypatch.setattr(env.service, "start_decision_worker", lambda: None)

    env.service.request_decide(SUP, request_id, "approve", digest)

    assert _code(lambda: env.service.request_decide(SUP, request_id, "reject", digest)) \
        is ErrorCode.DECISION_IN_PROGRESS


@pytest.mark.parametrize("state,allowed", [
    ("waiting", {"running", "done", "failed", "rejected", "withdrawn", "expired",
                 "invalidated"}),
    ("running", {"done", "failed", "invalidated", "unknown"}),
    *[(state, set()) for state in ("done", "failed", "rejected", "withdrawn", "expired",
                                   "invalidated", "unknown")],
])
def test_only_the_listed_transitions_happen(env, state, allowed):
    targets = ("running", "done", "failed", "rejected", "withdrawn", "expired",
               "invalidated", "unknown")
    for index, target in enumerate(targets):
        with store.transaction(env.conn):
            request_id = store.create(
                env.conn, kind="policy_add", target_key=f"t{index}", target={}, snapshot={},
                body="b", reason_text="r", now=env.wall())
        env.conn.execute("UPDATE supervise_requests SET state=? WHERE id=?",
                         (state, request_id))
        env.conn.commit()
        with store.transaction(env.conn):
            assert store.set_state(env.conn, request_id, target,
                                   env.wall()) is (target in allowed)


@pytest.mark.parametrize("target", ["running", "done", "failed", "rejected", "withdrawn",
                                    "expired", "invalidated"])
def test_every_transition_out_of_waiting_expires_an_overdue_request(env, target):
    request_id = env.policy()["request"]["id"]
    env.wall.advance(days=1)
    with store.transaction(env.conn):
        moved = store.set_state(env.conn, request_id, target, env.wall(), outcome="expired",
                                **({} if target == "expired" else
                                   {"decided_by": "x", "decided_via": "mcp"}))
    assert moved is (target == "expired")
    row = env.row(request_id)
    assert (row["state"], row["outcome"], row["decided_by"]) == ("expired", "expired", None)


def test_a_running_request_is_finished_even_after_its_deadline(env):
    (request_id,) = _left_running(env)
    env.wall.advance(days=2)
    with store.transaction(env.conn):
        assert store.set_state(env.conn, request_id, store.DONE, env.wall(), outcome="disabled")
    assert env.row(request_id)["state"] == "done"


def test_a_request_expires_after_a_day_and_withdrawal_only_takes_waiting_ones(env):
    first = env.policy("一")["request"]["id"]
    second = env.policy("二")["request"]["id"]
    withdrawn = env.service.request_withdraw(SUP, "w", second)
    assert withdrawn["state"] == "withdrawn"
    assert _code(lambda: env.service.request_withdraw(SUP, "w2", second)) \
        is ErrorCode.INVALID_STATE
    assert _code(lambda: env.service.request_withdraw(SUP, "w3", 99)) is ErrorCode.NOT_FOUND
    digest = env.view(first)["digest"]
    env.wall.advance(hours=23, minutes=59)
    assert env.view(first)["state"] == "waiting"
    env.wall.advance(minutes=1)

    assert _code(lambda: env.decide(first, "approve", digest)) is ErrorCode.ALREADY_DECIDED
    view = env.view(first)
    assert (view["state"], view["outcome"], view["choices"]) == ("expired", "expired", [])
    assert env.event_states(first) == ["waiting", "expired"]
    assert env.event_states(second) == ["waiting", "withdrawn"]


def test_the_tick_expires_requests_nobody_reads(env):
    request_id = env.policy()["request"]["id"]
    env.wall.advance(days=2)
    env.service.emit_pending_notices(improve_enabled=False)
    assert env.row(request_id)["state"] == "expired"
    assert env.event_states(request_id) == ["waiting", "expired"]


def test_the_list_keeps_open_ones_and_the_latest_twenty(env):
    ids = []
    for index in range(23):
        request_id = env.policy(f"方針 {index}")["request"]["id"]
        env.service.request_withdraw(SUP, f"w{index}", request_id)
        env.wall.advance(seconds=1)
        ids.append(request_id)
    open_id = env.policy("残る")["request"]["id"]

    items = env.service.request_list(SUP)["items"]

    assert [item["id"] for item in items] == [open_id, *reversed(ids[3:])]


# ------------------------------------------------------------------ 既存の方針の中の秘密

def _seed_policy(env, text):
    env.conn.execute("INSERT INTO ops_policies(request_id,directive,created_at) "
                     "VALUES ('seed',?,'x')", (text,))
    env.conn.commit()


def _everything_written(env) -> str:
    """方針の表そのものを除く、依頼から書込みが届く所の全部。"""
    rows = [tuple(row) for table in ("supervise_requests", "ops_requests", "ops_idempotency",
                                     "ops_events")
            for row in env.conn.execute(f"SELECT * FROM {table}")]
    activity = env.env.activity_path
    return json.dumps(rows, ensure_ascii=False) + (
        activity.read_text(encoding="utf-8") if activity.exists() else "")


@pytest.mark.parametrize("wrap", ["{}", "古い方針\n{}\n終わり"])
def test_removing_a_policy_that_holds_a_secret_leaves_no_copy_of_it(env, wrap):
    _seed_policy(env, wrap.format(CANARY_SECRET))

    reply = env.create({"kind": "policy_remove", "policy_id": 1, "reason": "不要"})

    assert reply == {"created": False, "reason": "secret_text", "request": None}
    assert env.service.request_list(SUP)["items"] == []
    env.service.emit_pending_notices(improve_enabled=False)
    assert CANARY_SECRET.split("=")[1] not in _everything_written(env)


def test_a_policy_of_several_plain_lines_can_still_be_removed(env):
    _seed_policy(env, "一行目\n二行目")
    assert env.create({"kind": "policy_remove", "policy_id": 1, "reason": "不要"})["created"]


def _old_row_with_a_secret(env, kind="policy_remove"):
    _seed_policy(env, CANARY_SECRET)
    with store.transaction(env.conn):
        return store.create(
            env.conn, kind=kind, target_key="old", target={"policy_id": 1},
            snapshot={"text_sha256": change_requests.sha(CANARY_SECRET)}, body=CANARY_SECRET,
            reason_text="不要", now=env.wall())


def test_an_old_row_that_holds_a_secret_can_only_be_rejected(env):
    request_id = _old_row_with_a_secret(env)

    view = env.view(request_id)

    assert view["unreadable"] == ["policy_text"] and view["choices"] == ["reject"]
    assert CANARY_SECRET not in json.dumps([view, env.service.request_list(SUP)])
    assert env.decide(request_id, "approve", view["digest"])["result_code"] == "invalid_state"
    assert env.conn.execute("SELECT COUNT(*) FROM ops_policies").fetchone()[0] == 1
    assert env.decide(request_id, "reject", view["digest"])["result"]["status"] == "rejected"


@pytest.mark.parametrize("kind", ["policy_add", "policy_remove"])
def test_the_activity_never_takes_a_secret_from_the_row(env, kind):
    request_id = _old_row_with_a_secret(env, kind)
    env.service._after_change(env.row(request_id), True)
    text = env.env.activity_path.read_text(encoding="utf-8")
    assert "policy_" in text and CANARY_SECRET not in text


# ------------------------------------------------------------------ 待つ間の変化と期限

def _on_plugin_lock(monkeypatch, change):
    """plugin の lock を待っている間に ``change`` が起きた形。"""
    from contextlib import contextmanager
    original = deploy_ops.acquire_op_locks

    @contextmanager
    def waited(*args, **kwargs):
        change()
        with original(*args, **kwargs) as held:
            yield held

    monkeypatch.setattr(deploy_ops, "acquire_op_locks", waited)


def test_orders_that_changed_while_waiting_for_the_lock_stop_the_stop(env, monkeypatch):
    env.strategy()
    request_id = env.stop()["request"]["id"]
    _on_plugin_lock(monkeypatch, lambda: _order(
        env.env, "pending_fill", entry_type="limit", intent_id=_intent(env.env, "alpha")))

    job = env.decide(request_id)

    assert (job["result_code"], job["result"]) == ("payload_changed", None)
    row = env.row(request_id)
    assert (row["state"], row["decided_at"]) == ("waiting", None)
    assert env.live() and env.deploy_ops_rows() == []
    assert env.event_states(request_id) == ["waiting"]


def test_a_target_that_became_unreadable_while_waiting_is_not_stopped(env, monkeypatch):
    env.strategy()
    request_id = env.stop()["request"]["id"]

    def broken(conn, name):
        raise sqlite3.OperationalError("locked")

    _on_plugin_lock(monkeypatch,
                    lambda: monkeypatch.setattr(change_requests, "_order_effects", broken))

    assert env.decide(request_id)["result_code"] == "payload_changed"
    assert env.row(request_id)["state"] == "waiting" and env.live()


@pytest.mark.parametrize("kind,decision", [
    ("policy", "approve"), ("news", "approve"), ("stop", "approve"), ("stop_changed", "approve"),
    ("policy", "reject"), ("stop", "reject")])
def test_a_request_that_runs_out_of_time_during_the_decision_is_expired(
        env, monkeypatch, kind, decision):
    env.strategy()
    env.add_source()
    request_id = {"policy": env.policy, "news": env.news}.get(kind, env.stop)()["request"]["id"]
    digest = env.view(request_id)["digest"]
    if kind == "stop":
        if decision == "approve":
            _on_plugin_lock(monkeypatch, lambda: env.wall.advance(days=1))
    if kind != "stop" or decision == "reject":
        # 冒頭の期限の確認の後、確定の transaction を待つ間に期限が来た形
        original = env.service._request_row

        def late(conn, wanted):
            row = original(conn, wanted)
            if conn is env.service._decide_conn:
                if kind == "stop_changed":
                    _swap(env)
                env.wall.advance(days=1)
            return row

        monkeypatch.setattr(env.service, "_request_row", late)

    job = env.decide(request_id, decision, digest)

    assert (job["state"], job["result_code"]) == ("failed", "invalid_state")
    assert job["result"] == {"outcome": "expired", "status": "expired"}
    row = env.row(request_id)
    assert (row["state"], row["outcome"], row["decided_by"]) == ("expired", "expired", None)
    assert env.event_states(request_id) == ["waiting", "expired"]
    assert env.live() and env.deploy_ops_rows() == []
    assert env.conn.execute("SELECT COUNT(*) FROM ops_policies").fetchone()[0] == 0
    assert env.conn.execute("SELECT enabled FROM news_sources").fetchone()[0] == 1


def test_running_out_of_time_wins_over_changed_materials(env, monkeypatch):
    env.strategy()
    stop, policy = env.stop()["request"]["id"], env.policy()["request"]["id"]
    digest = env.view(policy)["digest"]

    def change():
        _order(env.env, "pending_fill", entry_type="limit", intent_id=_intent(env.env, "alpha"))
        env.wall.advance(days=1)

    _on_plugin_lock(monkeypatch, change)
    assert env.decide(stop)["result"] == {"outcome": "expired", "status": "expired"}

    env.env.wall.advance(days=-1)
    original = env.service._request_row

    def late(conn, wanted):
        row = original(conn, wanted)
        if conn is env.service._decide_conn:
            _seed_policy(env, "件数が変わる別の方針")
            env.wall.advance(days=1)
        return row

    monkeypatch.setattr(env.service, "_request_row", late)
    assert env.decide(policy, "reject", digest)["result"] == {
        "outcome": "expired", "status": "expired"}


def test_a_refusal_after_another_route_decided_does_not_claim_the_result(env, monkeypatch):
    env.strategy()
    request_id = env.stop()["request"]["id"]

    def refused(*args, **kwargs):
        other = env.env.connect()
        with store.transaction(other):
            store.set_state(other, request_id, store.WITHDRAWN, env.wall(), outcome="withdrawn")
        other.close()
        raise deploy_ops.StateChangedError("changed")

    monkeypatch.setattr(deploy_disable, "disable_plugin", refused)
    job = env.decide(request_id)
    assert job["result_code"] == "already_decided"
    assert job["result"] == {"outcome": "withdrawn", "status": "withdrawn"}


def test_a_refusal_that_arrives_after_the_deadline_is_expired(env, monkeypatch):
    env.strategy()
    request_id = env.stop()["request"]["id"]

    def refused(*args, **kwargs):
        env.wall.advance(days=1)
        return deploy_disable.DisableOutcome("dependents_blocked", "alpha")

    monkeypatch.setattr(deploy_disable, "disable_plugin", refused)

    assert env.decide(request_id)["result"] == {"outcome": "expired", "status": "expired"}
    assert env.event_states(request_id) == ["waiting", "expired"]


def test_a_withdrawal_that_arrives_after_the_deadline_is_expired(env, monkeypatch):
    request_id = env.policy()["request"]["id"]
    original = env.service._request_row

    def late(conn, wanted):
        env.wall.advance(days=1)
        return original(conn, wanted)

    monkeypatch.setattr(env.service, "_request_row", late)
    assert _code(lambda: env.service.request_withdraw(SUP, "w", request_id)) \
        is ErrorCode.INVALID_STATE
    assert env.row(request_id)["state"] == "expired"
    assert env.event_states(request_id) == ["waiting", "expired"]


# ------------------------------------------------------------------ 知らせの出し直し

def _tick(env, service=None):
    (service or env.service).emit_pending_notices(improve_enabled=False)


def _silent_create(env, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(env.service, "_emit_request", lambda *args: None)
        return env.policy()["request"]["id"]


def test_a_request_whose_event_was_lost_is_announced_once(env, monkeypatch):
    request_id = _silent_create(env, monkeypatch)
    assert env.event_states(request_id) == []

    for _ in range(3):
        _tick(env)
    _tick(env, env.env.service())

    assert env.event_states(request_id) == ["waiting"]


def test_an_announcement_that_fails_is_tried_again(env, monkeypatch):
    request_id = _silent_create(env, monkeypatch)

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(env.service.events, "insert", broken)
        _tick(env)
    assert env.event_states(request_id) == []
    _tick(env)
    assert env.event_states(request_id) == ["waiting"]


def test_an_event_removed_later_is_not_announced_again(env):
    request_id = env.policy()["request"]["id"]
    _tick(env)
    env.conn.execute("DELETE FROM ops_events")
    env.conn.commit()
    for _ in range(3):
        _tick(env)
    assert env.event_states(request_id) == []


def test_only_waiting_requests_are_announced(env, monkeypatch):
    request_id = _silent_create(env, monkeypatch)
    with store.transaction(env.conn):
        store.set_state(env.conn, request_id, store.WITHDRAWN, env.wall())
    _tick(env)
    assert env.event_states(request_id) == []
    # 一覧を読んだ直後に別の経路が決めた形
    monkeypatch.setattr(store, "waiting_ids", lambda _conn: [request_id])
    _tick(env)
    assert env.event_states(request_id) == []


# ------------------------------------------------------------------ 回復の再試行

def _left_running(env, count=1):
    ids = [env.policy(f"残り {index}")["request"]["id"] for index in range(count)]
    with store.transaction(env.conn):
        for request_id in ids:
            store.set_state(env.conn, request_id, store.RUNNING, env.wall())
    return ids


def test_one_recovery_that_fails_is_left_for_the_tick(env, monkeypatch):
    first, second, third = _left_running(env, 3)
    original = change_requests._record_result

    def broken(conn, request_id):
        if request_id == second:
            raise sqlite3.OperationalError("disk I/O error")
        return original(conn, request_id)

    with monkeypatch.context() as patch:
        patch.setattr(change_requests, "_record_result", broken)
        env.restart()
        _tick(env)
    assert [env.row(i)["state"] for i in (first, second, third)] == [
        "unknown", "running", "unknown"]

    _tick(env)

    assert env.row(second)["state"] == "unknown"
    assert env.event_states(second) == ["waiting", "unknown"]


def test_a_stop_whose_last_write_failed_is_settled_by_the_tick(env, monkeypatch):
    env.strategy()
    request_id = env.stop()["request"]["id"]

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(change_requests, "_finish", broken)
        env.decide(request_id)
    assert env.row(request_id)["state"] == "running"

    _tick(env)

    assert (env.row(request_id)["state"], env.row(request_id)["outcome"]) == ("done", "disabled")


def test_the_tick_leaves_the_stop_this_process_is_running(env, monkeypatch):
    env.strategy()
    request_id = env.stop()["request"]["id"]
    entered, release = threading.Event(), threading.Event()
    original = deploy_ops.unlink_live_for_intent

    def slow(*args, **kwargs):
        entered.set()
        assert release.wait(20)
        return original(*args, **kwargs)

    monkeypatch.setattr(deploy_ops, "unlink_live_for_intent", slow)
    digest = env.view(request_id)["digest"]
    accepted = env.service.request_decide(SUP, request_id, "approve", digest)
    try:
        assert entered.wait(20)
        _tick(env)
        assert env.row(request_id)["state"] == "running"
    finally:
        release.set()
    assert wait_job(env.service, accepted["job_id"], timeout=30)["result"] == {
        "outcome": "disabled", "status": "done"}


# ------------------------------------------------------------------ 方針の file の反映

@pytest.mark.parametrize("kind", ["policy_add", "policy_remove"])
def test_a_policy_file_that_could_not_be_written_is_told_and_retried(env, monkeypatch, kind):
    from agentic_fx import policy_projection
    if kind == "policy_add":
        request_id = env.policy("新しい方針")["request"]["id"]
    else:
        env.service.add_policy(Principal.OPERATOR, "p", "消す方針")
        request_id = env.create({"kind": "policy_remove", "policy_id": 1,
                                 "reason": "古い"})["request"]["id"]
    _tick(env)

    def full(path, payload):
        raise OSError(28, "No space left on device")

    def shown():
        path = env.env.policy_path
        return path.read_text(encoding="utf-8") if path.exists() else ""

    with monkeypatch.context() as patch:
        patch.setattr(policy_projection, "_atomic_replace", full)
        job = env.decide(request_id)
        # 端末の方針の操作と同じ code
        assert (job["state"], job["result_code"]) == ("failed", "outcome_unknown")
        assert job["result"] == {"outcome": "applied_file_pending", "status": "done"}
        _tick(env)
        assert env.view(request_id)["outcome"] == "applied_file_pending"
    assert env.conn.execute("SELECT COUNT(*) FROM ops_policies").fetchone()[0] == int(
        kind == "policy_add")
    assert ("新しい方針" in shown(), "消す方針" in shown()) == (False, kind == "policy_remove")

    _tick(env)

    assert ("新しい方針" in shown(), "消す方針" in shown()) == (kind == "policy_add", False)
    assert (env.row(request_id)["state"], env.row(request_id)["outcome"]) == ("done", "applied")
    assert env.event_states(request_id) == ["waiting", "done"]


def test_the_policy_file_is_left_alone_when_nothing_is_pending(env, monkeypatch):
    env.decide(env.policy()["request"]["id"])
    monkeypatch.setattr(env.service, "_reconcile_policy",
                        lambda: pytest.fail("nothing is pending"))
    env.service._retry_policy_file_in_lane()


def test_a_request_decided_during_the_rewrite_stays_pending(env):
    first, second = _left_running(env, 2)

    def finish(request_id):
        with store.transaction(env.conn):
            store.set_state(env.conn, request_id, store.DONE, env.wall(),
                            outcome=store.APPLIED_FILE_PENDING)

    finish(first)
    env.service._write_policy_file_of_requests(env.conn, lambda: finish(second))
    assert [env.row(i)["outcome"] for i in (first, second)] == [
        "applied", "applied_file_pending"]


# ------------------------------------------------------------------ すぐ行う作業

def _task(env, body, service=None):
    return (service or env.service).supervise_task(SUP, env.key(), body)


def test_backlog_tasks_share_a_daily_limit_that_survives_a_restart(env):
    first = _task(env, {"action": "backlog_add", "text": "出来高の指標を試す"})
    assert first == {"applied": True, "reason": None, "ref": "backlog:1"}
    assert _task(env, {"action": "backlog_reject", "backlog_id": 1})["applied"] is True
    assert env.conn.execute("SELECT status FROM improvement_backlog").fetchone()[0] \
        == "rejected"
    assert _task(env, {"action": "backlog_reject",
                       "backlog_id": 1})["reason"] == "invalid_state"
    assert _task(env, {"action": "backlog_reject",
                       "backlog_id": 9})["reason"] == "target_not_found"
    for index in range(18):
        assert _task(env, {"action": "backlog_add", "text": f"課題 {index}"})["applied"]
    restarted = env.env.service()

    over = _task(env, {"action": "backlog_add", "text": "二十一件目"}, restarted)

    assert over == {"applied": False, "reason": "daily_limit", "ref": None}
    env.wall.advance(hours=24)
    assert _task(env, {"action": "backlog_add", "text": "翌日"}, restarted)["applied"]


@pytest.mark.parametrize("body", [
    {}, {"action": "other", "text": "x"}, {"action": ["backlog_add"], "text": "x"},
    {"action": "backlog_add", "text": CANARY_SECRET},
    {"action": "backlog_add", "text": "x" * 2001},
    {"action": "backlog_reject", "backlog_id": "1"},
    {"action": "reevaluate", "name": "../x"},
    {"action": "reevaluate", "name": "alpha", "extra": 1},
])
def test_bad_task_bodies_are_refused(env, body):
    assert _code(lambda: _task(env, body)) is ErrorCode.INVALID_ARGUMENT


@pytest.mark.parametrize("made", ["skipped", "existing", "error"])
def test_a_requested_reevaluation_that_made_nothing_is_recorded(env, monkeypatch, made):
    from agentic_fx.plugin import switch
    env.strategy()
    lines = []

    def fake(conn, *, name, **_kwargs):
        if made == "skipped":
            return switch.ReevaluationResult(name, "skipped", reason="no_history")
        if made == "existing":
            return switch.ReevaluationResult(name, "existing", 12)
        raise RuntimeError("secret detail")

    monkeypatch.setattr(switch, "reevaluate_deployed", fake)
    monkeypatch.setattr(env.service, "_activity", lambda *line: lines.append(line))

    assert _task(env, {"action": "reevaluate", "name": "alpha"})["applied"]
    assert env.service._reevaluation_slot.acquire(timeout=10)
    env.service._reevaluation_slot.release()

    assert [line for line in lines if line[0] == "APPROVAL"] == [{
        "skipped": ("APPROVAL", "requested_reevaluation_skipped", "name=alpha reason=no_history"),
        "existing": ("APPROVAL", "requested_reevaluation_existing", "name=alpha approval=12"),
        "error": ("APPROVAL", "requested_reevaluation_failed", "name=alpha error=RuntimeError"),
    }[made]]


def test_reevaluation_runs_in_the_background_three_times_a_day(env, monkeypatch):
    from agentic_fx.plugin import switch
    env.strategy()
    release, started, calls = threading.Event(), threading.Event(), []

    def fake(conn, *, name, plugins_root, settings, now, activity):
        calls.append(name)
        started.set()
        release.wait(10)
        return switch.ReevaluationResult(name, "created", 1)

    monkeypatch.setattr(switch, "reevaluate_deployed", fake)
    body = {"action": "reevaluate", "name": "alpha"}

    assert _task(env, {**body, "name": "absent"})["reason"] == "target_not_found"
    assert _task(env, body) == {"applied": True, "reason": None, "ref": None}
    assert started.wait(10)
    assert _task(env, body)["reason"] == "busy"
    release.set()
    for _ in range(2):
        assert env.service._reevaluation_slot.acquire(timeout=10)
        env.service._reevaluation_slot.release()
        assert _task(env, body)["applied"]
    assert env.service._reevaluation_slot.acquire(timeout=10)
    env.service._reevaluation_slot.release()
    assert _task(env, body, env.env.service())["reason"] == "daily_limit"
    assert calls == ["alpha"] * 3


# ------------------------------------------------------------------ 権限と経路

def test_only_supervisor_and_approver_hold_the_request_scope():
    holders = {p for p, scopes in PRINCIPAL_SCOPES.items() if Scope.SUPERVISE_REQUEST in scopes}
    assert holders == {Principal.SUPERVISOR, Principal.APPROVER}
    assert Scope.OPERATE not in PRINCIPAL_SCOPES[SUP]
    validate_principal_scopes()
    for principal in set(Principal) - holders:
        table = {**PRINCIPAL_SCOPES,
                 principal: PRINCIPAL_SCOPES[principal] | {Scope.SUPERVISE_REQUEST}}
        with pytest.raises(ValueError):
            validate_principal_scopes(table)
    for code in ("request_create", "request_withdraw", "supervise_task"):
        assert ENDPOINTS[code].scope is Scope.SUPERVISE_REQUEST and ENDPOINTS[code].idempotent
    assert ENDPOINTS["request_decide"].scope is Scope.DECIDE


def test_the_routes_work_over_the_socket_only_for_the_right_keys(api):
    for principal in (SUP, BOT, Principal.OPS_WEB):
        keys.enroll(api.key_dir, principal)
    api.server._keyset = keys.load_keyset(api.key_dir)
    path = "/v1/supervise/requests"
    body = {"kind": "policy_add", "text": "t", "reason": "r"}
    for principal in (Principal.OPERATOR, BOT, Principal.OPS_WEB):
        refused = api.client(principal).post(path, json=body,
                                             headers={"Idempotency-Key": "x"})
        assert refused.status_code == 403
    sup = api.client(SUP)
    made = sup.post(path, json=body, headers={"Idempotency-Key": "c"})
    assert made.status_code == 200 and made.json()["data"]["created"] is True
    listed = sup.get(path)
    assert listed.json()["data"]["items"][0]["id"] == 1
    assert api.client(Principal.OPS_WEB).get(path).status_code == 403
    digest = sup.get(f"{path}/1").json()["data"]["digest"]
    assert api.client(Principal.OPERATOR).post(
        "/v1/requests/1/decide", json={"decision": "approve",
                                       "digest": digest}).status_code == 403
    decided = sup.post("/v1/requests/1/decide",
                       json={"decision": "approve", "digest": digest})
    assert decided.status_code == 202, decided.text
    job = wait_job(api.service, decided.json()["data"]["job_id"])
    assert job["result"] == {"outcome": "applied", "status": "done"}
    task = sup.post("/v1/supervise/tasks", json={"action": "backlog_add", "text": "x"},
                    headers={"Idempotency-Key": "t"})
    assert task.json()["data"]["applied"] is True
    second = sup.post(path, json={**body, "text": "u"}, headers={"Idempotency-Key": "d"})
    withdrawn = sup.post(f"{path}/{second.json()['data']['request']['id']}/withdraw",
                         content=b"", headers={"Idempotency-Key": "e"})
    assert withdrawn.json()["data"]["state"] == "withdrawn"
    for route in ("/v1/policy", "/v1/backlog", "/v1/improve/runs"):
        assert sup.post(route, content=b"").status_code == 403


def test_a_requested_reevaluation_runs_the_real_gate(tmp_path, monkeypatch):
    """実際の gate と plugin worker を通して、承認の依頼が 1 件できる。"""
    from agentic_fx.ops.service import OpsService
    from tests.plugin.reevaluation_world import STARTED, RealWorld, strategy_py

    world = RealWorld(tmp_path)
    world.bless_like(world.strategy("a", strategy_py()), 1)
    service = OpsService(world.conn, wall_clock=lambda: STARTED,
                         plugins_root=world.root, settings=world.settings)
    name = world.conn.execute(
        "SELECT json_extract(payload_json,'$.name') FROM approval_requests").fetchone()[0]
    try:
        reply = service.supervise_task(SUP, "k", {"action": "reevaluate", "name": name})
        assert reply == {"applied": True, "reason": None, "ref": None}
        assert service._reevaluation_slot.acquire(timeout=120)
        service._reevaluation_slot.release()
    finally:
        service.shutdown(join_timeout=5)
    pending = world.conn.execute(
        "SELECT json_extract(payload_json,'$.candidate_origin') FROM approval_requests "
        "WHERE status='pending'").fetchall()
    assert [row[0] for row in pending] == ["reevaluation"]


def test_replace_policy_keeps_identity_and_records_both_texts(env):
    env.service.add_policy(Principal.OPERATOR, 'p', '元の方針')
    before = tuple(env.conn.execute('SELECT * FROM ops_policies').fetchone())
    request_id = env.create({'kind': 'policy_replace', 'policy_id': 1,
                             'text': '新しい方針', 'reason': '変更'})['request']['id']
    view = env.view(request_id)
    assert {'label': 'policy_before', 'text': '元の方針'} in view['written']
    assert {'label': 'policy_text', 'text': '新しい方針'} in view['written']
    assert env.decide(request_id)['result'] == {'outcome': 'applied', 'status': 'done'}
    after = tuple(env.conn.execute('SELECT * FROM ops_policies').fetchone())
    assert after[:2] == before[:2]
    assert after[2] == '新しい方針'
    assert after[3:] == before[3:]


@pytest.mark.parametrize('waiting,new', [('policy_remove', 'policy_remove'),
    ('policy_remove', 'policy_replace'), ('policy_replace', 'policy_remove'),
    ('policy_replace', 'policy_replace')])
def test_remove_and_replace_share_waiting_target(env, waiting, new):
    env.service.add_policy(Principal.OPERATOR, 'p', '元の方針')
    def body(kind):
        value = {'kind': kind, 'policy_id': 1, 'reason': '変更'}
        if kind == 'policy_replace':
            value['text'] = '新しい方針'
        return value
    env.create(body(waiting))
    assert env.create(body(new))['reason'] == 'already_waiting'


def test_replace_invalidated_by_duplicate(env):
    env.service.add_policy(Principal.OPERATOR, 'p', '元の方針')
    request_id = env.create({'kind': 'policy_replace', 'policy_id': 1,
                             'text': '新しい方針', 'reason': '変更'})['request']['id']
    env.service.add_policy(Principal.OPERATOR, 'p2', '新しい方針')
    assert env.decide(request_id)['result'] == {'outcome': 'target_changed', 'status': 'invalidated'}
    assert env.conn.execute('SELECT directive FROM ops_policies WHERE id=1').fetchone()[0] == '元の方針'
