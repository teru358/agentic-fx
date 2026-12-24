"""AC-13: selected の backlog は人手遷移を受けない。
AC-23: kill switch がラッチ中でも GET / reject / ask / jobs / killswitch reset は API で通る。"""
from __future__ import annotations

import concurrent.futures
import json

import pytest

from agentic_fx.ops import ErrorCode, OpsError
from agentic_fx.store import backlog
from agentic_fx.store import approvals as approvals_store
from agentic_fx.ops import client

from .conftest import APPROVER, OPERATOR, digest_of, wait_job


@pytest.mark.parametrize("action", ["reject", "reopen", "note"])
def test_ac13_selected_backlog_transition_is_409_and_row_unchanged(ops_env, action):
    service = ops_env.service()
    backlog_id = backlog.add(ops_env.conn, "idea", "user", ops_env.wall())
    assert backlog.select_for_mission(ops_env.conn, backlog_id, now=ops_env.wall())
    before = tuple(ops_env.conn.execute(
        "SELECT * FROM improvement_backlog WHERE id=?", (backlog_id,)).fetchone())
    ops_env.wall.advance(minutes=1)
    with pytest.raises(OpsError) as raised:
        service.transition_backlog(OPERATOR, backlog_id, action)
    assert raised.value.code is ErrorCode.INVALID_STATE
    after = tuple(ops_env.conn.execute(
        "SELECT * FROM improvement_backlog WHERE id=?", (backlog_id,)).fetchone())
    assert after == before


def test_ac13_allowed_transitions_follow_the_state_machine(ops_env):
    service = ops_env.service()
    backlog_id = backlog.add(ops_env.conn, "idea", "user", ops_env.wall())
    assert service.transition_backlog(OPERATOR, backlog_id, "note")["status"] == "note"
    assert service.transition_backlog(OPERATOR, backlog_id, "reopen")["status"] == "open"
    row = ops_env.conn.execute("SELECT status,last_result FROM improvement_backlog WHERE id=?",
                               (backlog_id,)).fetchone()
    assert (row["status"], row["last_result"]) == ("open", "human_reopened")
    with pytest.raises(OpsError) as raised:
        service.transition_backlog(OPERATOR, 9999, "reject")
    assert raised.value.code is ErrorCode.NOT_FOUND


def _latched_env(ops_env):
    ops_env.state.update(kill_switch_latched=True)
    return ops_env.state.load().kill_switch_generation


def test_ac23_reads_reject_ask_jobs_and_reset_pass_while_latched(ops_env):
    future = concurrent.futures.Future()
    future.set_result("answer")
    service = ops_env.service(ask_submitter=lambda question: future)
    approval_id = ops_env.make_plugin_approval()
    generation = _latched_env(ops_env)
    assert service.status(OPERATOR)["kill_switch"]["latched"] is True
    assert service.approval_list(OPERATOR)["approvals"][0]["id"] == approval_id
    assert service.approval_detail(OPERATOR, approval_id)["status"] == "pending"
    assert service.whoami(OPERATOR)["authenticated_principal"] == "operator"
    assert service.events_after(OPERATOR, after=0, limit=10)["high_watermark"] >= 0
    reply = service.reject(APPROVER, approval_id, "no",
                           payload_sha256=digest_of(ops_env, approval_id))
    assert wait_job(service, reply["job_id"])["state"] == "done"
    asked = service.ask(OPERATOR, "k-ask", "質問")
    assert wait_job(service, asked["job_id"])["state"] == "done"
    assert service.get_job(OPERATOR, asked["job_id"])["state"] == "done"
    # reset はラッチ中でも受け付けられ、世代が違えば 409 generation_mismatch で無変更。
    with pytest.raises(OpsError) as raised:
        service.reset_kill_switch(APPROVER, generation + 5)
    assert raised.value.code is ErrorCode.GENERATION_MISMATCH
    assert ops_env.state.load().kill_switch_latched is True


def test_approval_detail_and_client_renderer_describe_a_revocation_without_candidate_fields(ops_env):
    approval_id = approvals_store.create(
        ops_env.conn, "plugin", {"name": "sma", "content_hash": "a" * 64,
                                   "artifact_hash": "b" * 64}, ops_env.wall())
    approvals_store.apply_decision(
        ops_env.conn, approval_id, "approved", decided_by="operator", now=ops_env.wall())
    revoke_id = approvals_store.append_revocation(
        ops_env.conn, "sma", "a" * 64, now=ops_env.wall(), actor="operator")
    row = ops_env.conn.execute(
        "SELECT payload_json,reason,status FROM approval_requests WHERE id=?", (revoke_id,)).fetchone()
    assert row["status"] == "rejected" and row["reason"] == "revoked_by_operator"
    assert json.loads(row["payload_json"]) == {
        "name": "sma", "content_hash": "a" * 64, "artifact_hash": "b" * 64,
        "revokes_approval_id": approval_id}

    detail = ops_env.service().approval_detail(OPERATOR, revoke_id)

    assert detail["status"] == "rejected"
    assert detail["reason"] == "revoked_by_operator"
    assert "revoked_by_operator" in client.format_approval_detail(detail)


def _closed_order(env):
    now = env.wall().isoformat()
    cur = env.conn.execute(
        "INSERT INTO orders(pair,direction,entry_type,horizon,status,created_at,updated_at) "
        "VALUES ('EURUSD','long','market','x','closed',?,?)", (now, now))
    env.conn.commit()
    return int(cur.lastrowid)
