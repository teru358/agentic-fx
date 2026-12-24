"""決定の通知の回収。daemon の外の決定も event になり、過去の分と二重は出ない。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.ops import decision_notices
from agentic_fx.ops.events import EventStore
from agentic_fx.store.db import connect, init_db
from agentic_fx.store import plugin_deploy_ops as deploy_store

T0 = datetime(2026, 12, 24, 3, 0, 0, 500000, tzinfo=timezone.utc)
LATER = T0 + timedelta(minutes=10)


@pytest.fixture
def conn(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


@pytest.fixture
def events(conn):
    return EventStore(conn, wall_clock=lambda: LATER)


def _approval(conn, *, status="approved", decided_by="human_cli", at=T0 + timedelta(seconds=1),
              reason=None, payload='{"kind": "strategy", "name": "st"}'):
    cur = conn.execute(
        "INSERT INTO approval_requests(kind,payload_json,status,reason,decided_by,decided_at,"
        "created_at) VALUES ('plugin',?,?,?,?,?,?)",
        (payload, status, reason, decided_by, None if at is None else at.isoformat(),
         T0.isoformat()))
    conn.commit()
    return cur.lastrowid


def _op(conn, *, op_id, kind="disable_symlink", phase="done", actor="human_cli",
        at=T0 + timedelta(seconds=1), revoke_row=None, name="st"):
    hashes = ("h", "a")
    values = {
        "disable_symlink": ("symlink", "absent", "x", None, None, *hashes, None, None),
        "rollback_symlink": ("symlink", "symlink", "x", "y", None, *hashes, "h2", "a2"),
        "retire_plain": ("plain", "retired", None, None, "r", None, None, None, None),
    }[kind]
    conn.execute(
        "INSERT INTO plugin_deploy_ops(op_id,op_kind,name,from_kind,to_kind,from_target,"
        "to_target,retired_path,subject_content_hash,subject_artifact_hash,"
        "target_content_hash,target_artifact_hash,approval_id,revoke,revoke_row_id,force,"
        "phase,fail_reason,notify_attempted,actor,created_at,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,0,?,?,?)",
        (op_id, kind, name, *values, None if revoke_row is None else 1,
         int(revoke_row is not None), revoke_row, phase,
         "syscall_failed" if phase == "needs_retry" else None, actor,
         at.isoformat(), at.isoformat()))
    conn.commit()


def _sweep(conn, events, now=LATER):
    decision_notices.sweep(conn, events, now)
    return [(e["code"], e["ref"], e["fields"]) for e in events.poll(after=0, limit=500).events]


def _enable(conn, events):
    assert _sweep(conn, events, now=T0) == []


def test_a_decision_made_outside_the_daemon_is_announced_once(conn, events):
    _enable(conn, events)
    approval_id = _approval(conn)
    expected = [("approval_state_changed", f"approval:{approval_id}",
                 {"state": "approved", "decision_code": "approve", "decided_by": "human_cli",
                  "plugin_kind": "strategy"})]
    assert _sweep(conn, events) == expected
    assert _sweep(conn, events) == expected


def test_decisions_before_enabling_are_never_announced(conn, events):
    _approval(conn, at=T0 - timedelta(microseconds=1))
    _approval(conn, at=T0 - timedelta(days=3))
    _op(conn, op_id=1, at=T0 - timedelta(seconds=1))
    _op(conn, op_id=2, at=T0 - timedelta(microseconds=1), name="other")
    _enable(conn, events)
    assert _sweep(conn, events) == []
    # 有効化の時刻は動かさない
    later = _approval(conn, at=T0 + timedelta(seconds=2))
    assert [ref for _c, ref, _f in _sweep(conn, events, now=LATER)] == [f"approval:{later}"]


@pytest.mark.parametrize("status", ["pending", "expired", "invalidated"])
def test_only_approvals_and_rejections_are_announced(conn, events, status):
    _enable(conn, events)
    _approval(conn, status=status)
    assert _sweep(conn, events) == []


@pytest.mark.parametrize("decided_by", ["api:ops-bot", "api:ops-web-write", "api:approver",
                                        "shell"])
def test_an_api_decision_waits_for_its_own_event(conn, events, decided_by):
    _enable(conn, events)
    approval_id = _approval(conn, decided_by=decided_by, at=LATER)
    assert _sweep(conn, events, now=LATER + timedelta(seconds=59)) == []
    assert len(_sweep(conn, events, now=LATER + timedelta(seconds=60))) == 1
    assert events.poll(after=0, limit=5).events[0]["ref"] == f"approval:{approval_id}"


def test_an_event_already_emitted_is_not_repeated(conn, events):
    _enable(conn, events)
    approval_id = _approval(conn, status="rejected", decided_by="api:ops-bot")
    events.emit("approval_state_changed", f"approval:{approval_id}",
                {"state": "rejected", "decision_code": "reject", "decided_by": "api:ops-bot",
                 "plugin_kind": None})
    assert len(_sweep(conn, events)) == 1


def test_a_revocation_and_a_reevaluation_are_marked(conn, events):
    _enable(conn, events)
    _approval(conn, status="rejected", reason="revoked_by_operator", payload='{"name": "st"}')
    _approval(conn, payload='{"kind": "strategy", "candidate_origin": "reevaluation"}')
    fields = [f for _c, _r, f in _sweep(conn, events)]
    assert fields[0]["decision_code"] == "revoke" and fields[0]["plugin_kind"] is None
    assert fields[1]["candidate_origin"] == "reevaluation"


@pytest.mark.parametrize("kind,action", [("disable_symlink", "disabled"),
                                         ("rollback_symlink", "rolled_back"),
                                         ("retire_plain", "retired")])
def test_a_local_deploy_operation_is_announced_once(conn, events, kind, action):
    _enable(conn, events)
    _op(conn, op_id=3, kind=kind)
    expected = [("plugin_deploy_changed", "deploy:3",
                 {"action": action, "state": "done", "plugin": "st", "revoked": 0,
                  "decided_by": "human_cli"})]
    assert _sweep(conn, events) == expected
    assert _sweep(conn, events) == expected


def test_an_unfinished_operation_is_announced_again_when_it_finishes(conn, events):
    _enable(conn, events)
    _op(conn, op_id=3, phase="needs_retry")
    assert [f["state"] for _c, _r, f in _sweep(conn, events)] == ["incomplete"]
    conn.execute("UPDATE plugin_deploy_ops SET phase='done', fail_reason=NULL")
    conn.commit()
    assert [f["state"] for _c, _r, f in _sweep(conn, events)] == ["incomplete", "done"]


def test_an_operation_in_progress_or_made_by_an_api_decision_is_silent(conn, events):
    _enable(conn, events)
    _op(conn, op_id=1, phase="intent")
    _op(conn, op_id=2, actor="api:ops-bot", name="other")
    assert _sweep(conn, events) == []


def test_disable_with_revoke_is_one_notice(conn, events):
    _enable(conn, events)
    row = _approval(conn, status="rejected", reason="revoked_by_operator")
    _op(conn, op_id=4, revoke_row=row)
    found = _sweep(conn, events)
    assert [(c, f["revoked"]) for c, _r, f in found] == [("plugin_deploy_changed", 1)]


def test_the_tick_entry_runs_the_sweep(ops_env):
    service = ops_env.service()
    service.emit_pending_notices(improve_enabled=False)
    approval_id = ops_env.raw_approval(payload={"name": "st"})
    now = datetime.now(timezone.utc) + timedelta(days=365)
    ops_env.conn.execute(
        "UPDATE approval_requests SET status='approved', decided_by='human_cli', decided_at=? "
        "WHERE id=?", (now.isoformat(), approval_id))
    ops_env.conn.commit()
    service.emit_pending_notices(improve_enabled=False)
    refs = [r[0] for r in ops_env.conn.execute(
        "SELECT ref FROM ops_events WHERE code='approval_state_changed'")]
    assert refs == [f"approval:{approval_id}"]


def test_the_notices_follow_the_order_of_the_operations(conn, events):
    _enable(conn, events)
    later = _approval(conn, at=T0 + timedelta(seconds=30))
    _op(conn, op_id=1, at=T0 + timedelta(seconds=10))
    earlier = _approval(conn, at=T0 + timedelta(seconds=5))
    assert [ref for _c, ref, _f in _sweep(conn, events)] == [
        f"approval:{earlier}", "deploy:1", f"approval:{later}"]


def test_the_batch_limit_keeps_the_oldest(conn, events, monkeypatch):
    monkeypatch.setattr(decision_notices, "BATCH_LIMIT", 1)
    _enable(conn, events)
    _approval(conn, at=T0 + timedelta(seconds=30))
    _op(conn, op_id=1, at=T0 + timedelta(seconds=10))
    assert [ref for _c, ref, _f in _sweep(conn, events)] == ["deploy:1"]


@pytest.mark.parametrize("phase,expected", [("done", "done"), ("needs_retry", "needs_retry"),
                                            ("foreign", "foreign"), ("intent", "needs_retry")])
def test_a_recovered_reevaluation_rejection_carries_the_stop(conn, events, phase, expected):
    _enable(conn, events)
    at = T0 + timedelta(seconds=1)
    _approval(conn, status="rejected", decided_by="api:ops-bot", at=at, payload=(
        '{"kind": "strategy", "candidate_origin": "reevaluation", "name": "st", '
        '"content_hash": "h", "artifact_hash": "a", "reevaluates_approval_id": null}'))
    _op(conn, op_id=1, at=at, actor="api:ops-bot", phase=phase)
    (_code, _ref, fields), = _sweep(conn, events)
    assert fields["deploy_phase"] == expected and fields["candidate_origin"] == "reevaluation"


def test_a_later_decision_waits_behind_one_still_in_its_grace(conn, events):
    """API の承認が event を出せなかった直後に CLI で停止しても、順は入れ替わらない。"""
    _enable(conn, events)
    approved = T0 + timedelta(seconds=10)
    first = _approval(conn, at=T0 + timedelta(seconds=5))
    second = _approval(conn, decided_by="api:ops-bot", at=approved)
    _op(conn, op_id=1, at=approved + timedelta(seconds=5))
    early = _sweep(conn, events, now=approved + timedelta(seconds=30))
    assert [ref for _c, ref, _f in early] == [f"approval:{first}"]
    later = _sweep(conn, events, now=approved + decision_notices.API_GRACE)
    assert [ref for _c, ref, _f in later] == [
        f"approval:{first}", f"approval:{second}", "deploy:1"]
