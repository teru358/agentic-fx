"""paper (RECORD_ONLY) の daemon は kill switch の reset を state に届かせない。

approver 鍵で API を直接叩いても、その要求によって state・marker・世代・HWM・台帳・guard event は
変わらない。受付と終端の監査行は残る。LATCH (paper 以外の broker) は従来どおり。"""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from agentic_fx.core.paper_dd import PaperDDHealth
from agentic_fx.ops.contracts import ErrorCode, OpsError, Principal
from agentic_fx.ops.service import ENDPOINTS

from ._kill_switch_ledger_rig import NOW, add_ledger_row, rig as _ledger_rig  # noqa: F401

STATES = ("unlatched", "latched", "marker")
GENERATIONS = ("same", "other")


def _prepare(env, state_name):
    """kill switch の state を作り、(世代) を返す。台帳 1 行・snapshot も用意する。"""
    env.wall.now = NOW
    if state_name != "unlatched":
        env.state.update(kill_switch_latched=True)
    generation = env.state.load().kill_switch_generation
    if state_name == "marker":
        env.state._write_marker(generation)
    return generation


def _observed(env):
    conn = env.conn
    files = {path.name: path.read_bytes()
             for path in sorted(env.state._path.parent.iterdir())
             if path.is_file() and path.name.startswith(env.state._path.stem)}
    return {
        "files": files,
        "marker": env.state.reconcile_marker(),
        "snapshots": [tuple(r) for r in conn.execute("SELECT * FROM account_snapshots")],
        "rebases": [tuple(r) for r in conn.execute("SELECT * FROM kill_switch_hwm_rebases")],
        "trips": [tuple(r) for r in conn.execute("SELECT * FROM paper_dd_trips")],
        "guard": [tuple(r) for r in conn.execute(
            "SELECT * FROM ops_events WHERE code='guard_state_changed'")],
    }


def _requests(env, name):
    endpoint = ENDPOINTS[name].route
    return [dict(r) for r in env.conn.execute(
        "SELECT phase,result_code,response_json FROM ops_requests WHERE endpoint=? ORDER BY id",
        (endpoint,))]


class _Forbidden:
    """触れたら失敗にする state store の代わり。"""

    def __getattr__(self, name):
        raise AssertionError(f"state store touched: {name}")


def _forbid_state(service, monkeypatch):
    calls = []

    def guard_step(*args, **kwargs):
        calls.append("guard_step")
        raise AssertionError("guard step reached")

    monkeypatch.setattr(service, "_guard_step", guard_step)
    service._state_store = _Forbidden()
    return calls


def _record_only_service(env, **extra):
    return env.service(paper_dd_health=PaperDDHealth(threading.RLock()), **extra)


@pytest.mark.parametrize("state_name", STATES)
@pytest.mark.parametrize("generation_kind", GENERATIONS)
def test_a_record_only_service_refuses_reset_without_touching_state(
        ops_env, monkeypatch, state_name, generation_kind):
    env = ops_env
    generation = _prepare(env, state_name)
    service = _record_only_service(env)
    assert service.record_only is True
    store = env.state
    before = _observed(env)
    calls = _forbid_state(service, monkeypatch)
    try:
        with pytest.raises(OpsError) as caught:
            service.reset_kill_switch(
                Principal.APPROVER, generation if generation_kind == "same" else generation + 7)
    finally:
        service._state_store = store
    assert caught.value.code is ErrorCode.INVALID_STATE
    assert caught.value.detail == "record_only"
    assert calls == []
    assert _observed(env) == before
    rows = _requests(env, "killswitch_reset")
    assert [r["phase"] for r in rows] == ["accepted", "failed"]
    assert rows[1]["result_code"] == "invalid_state"
    assert json.loads(rows[1]["response_json"])["error"]["detail"] == "record_only"


@pytest.mark.parametrize("health_state", ["unverified", "ok", "failed"])
def test_the_refusal_does_not_depend_on_the_account_record_health(ops_env, health_state):
    env = ops_env
    generation = _prepare(env, "latched")
    lock = threading.RLock()
    health = PaperDDHealth(lock)
    with lock:
        if health_state == "ok":
            health.record_valid(NOW)
        elif health_state == "failed":
            health.record_failure(NOW, "disk full")
    assert health.snapshot()["state"] == health_state
    service = env.service(paper_dd_health=health)
    before = _observed(env)
    with pytest.raises(OpsError) as caught:
        service.reset_kill_switch(Principal.APPROVER, generation)
    assert caught.value.code is ErrorCode.INVALID_STATE
    assert caught.value.detail == "record_only"
    assert _observed(env) == before


def test_the_refusal_leaves_the_ledger_rows_unchanged(ops_env, monkeypatch):
    env = ops_env
    env.wall.now = NOW
    env.state.update(kill_switch_latched=True)
    from ._kill_switch_ledger_rig import _order, _snapshot, LOSS, START
    from datetime import timedelta
    _snapshot(env.conn, NOW - timedelta(hours=12), balance=START, equity=START, hwm=START)
    _order(env.conn, "closed", pnl=-LOSS)
    _snapshot(env.conn, NOW - timedelta(minutes=1), balance=START - LOSS,
              equity=START - LOSS, hwm=START)
    add_ledger_row(SimpleNamespace(env=env, conn=env.conn, state=env.state))
    service = _record_only_service(env)
    before = _observed(env)
    assert before["rebases"]
    with pytest.raises(OpsError):
        service.reset_kill_switch(Principal.APPROVER, 1)
    assert _observed(env) == before


def test_the_refusal_over_the_real_uds_carries_the_detail_and_changes_nothing(
        api, ops_env):
    env = ops_env
    generation = _prepare(env, "marker")
    api.service._paper_dd_health = PaperDDHealth(threading.RLock())
    before = _observed(env)
    client = api.client(Principal.APPROVER)
    response = client.post("/v1/killswitch/reset", json={"expected_generation": generation})
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "invalid_state" and error["detail"] == "record_only"
    assert _observed(env) == before
    rows = _requests(env, "killswitch_reset")
    assert [r["phase"] for r in rows] == ["accepted", "failed"]
    status = client.get("/v1/status").json()["data"]["kill_switch"]
    assert status["record_only"] is True


# ---------------------------------------------------------------- LATCH は従来どおり

def test_a_latch_service_still_resets(ops_env):
    env = ops_env
    generation = _prepare(env, "latched")
    service = env.service()
    assert service.record_only is False
    with pytest.raises(OpsError) as stale:
        service.reset_kill_switch(Principal.APPROVER, generation + 3)
    assert stale.value.code is ErrorCode.GENERATION_MISMATCH and stale.value.detail is None
    assert env.state.load().kill_switch_latched is True
    released = service.reset_kill_switch(Principal.APPROVER, generation)
    assert released["latched"] is False
    assert env.state.load().kill_switch_latched is False


def test_a_latch_service_refuses_a_reset_while_a_marker_is_pending(ops_env):
    env = ops_env
    generation = _prepare(env, "marker")
    service = env.service()
    with pytest.raises(OpsError) as caught:
        service.reset_kill_switch(Principal.APPROVER, generation)
    assert caught.value.code is ErrorCode.INVALID_STATE and caught.value.detail is None
    assert env.state.reconcile_marker() is not None
    assert env.state.load().kill_switch_latched is True
