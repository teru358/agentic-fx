"""決定 (承認・却下・停止・戻し・退避) の記録のうち、まだ event の無いものを ops event にする。

決定は daemon の外の process (`afx plugin …`) でも行われるので、DB に残った行から拾う。
有効にした時刻より前の決定は出さない。同じ決定は ref と state の組で 1 回だけにする。
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone

from agentic_fx.store import alert_state

from . import reevaluation_view

from .events import EventSchemaError, EventStore

_log = logging.getLogger(__name__)

PRODUCER_KEY = alert_state.DECISION_NOTICE_PRODUCER_KEY
BATCH_LIMIT = 50
# 運用 API の決定は、決定の直後に自分で event を出す。それを待ってから拾う (出せなかった分の回収)
API_GRACE = timedelta(seconds=60)
_API_PREFIXES = ("api:", "shell")
# 運用 API の外で行う配備操作の記録者。API の却下が作る停止は、却下の event が伝える
_LOCAL_ACTOR = "human_cli"
_ACTIONS = {"disable_symlink": "disabled", "rollback_symlink": "rolled_back",
            "retire_plain": "retired"}


def _parse_utc(text: object) -> datetime | None:
    if not isinstance(text, str):
        return None
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return None
    if value.tzinfo is None:
        return None
    return value.astimezone(timezone.utc)


def _enabled_at(conn: sqlite3.Connection, now: datetime) -> datetime:
    stored = _parse_utc(alert_state.get(conn, PRODUCER_KEY))
    if stored is not None:
        return stored
    now = now.astimezone(timezone.utc)
    alert_state.set(conn, PRODUCER_KEY, now.isoformat(), now=now)
    return now


def _payload(text: object) -> dict:
    try:
        value = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _approval_events(conn: sqlite3.Connection, since: str, floor: datetime, now: datetime):
    # 期限切れと自動の置き換え (expired / invalidated) は人の決定ではないので知らせない。
    # disable / rollback の --revoke が足す却下の行は、配備操作の通知が伝える
    rows = conn.execute(
        "SELECT a.id,a.status,a.decided_by,a.decided_at,a.reason,a.payload_json "
        "FROM approval_requests a WHERE a.status IN ('approved','rejected') "
        "AND a.decided_at>=? AND NOT EXISTS (SELECT 1 FROM ops_events e "
        "WHERE e.code='approval_state_changed' AND e.ref='approval:' || a.id "
        "AND json_extract(e.fields_json,'$.state')=a.status) "
        "AND NOT EXISTS (SELECT 1 FROM plugin_deploy_ops o WHERE o.revoke_row_id=a.id "
        "AND o.op_kind!='revoke' AND o.phase!='intent') ORDER BY a.id", (since,))
    for row in rows.fetchall():
        decided = _parse_utc(row["decided_at"])
        decided_by = row["decided_by"]
        if decided is None or decided < floor or not isinstance(decided_by, str):
            continue
        if decided_by.startswith(_API_PREFIXES) and now - decided < API_GRACE:
            yield (decided, 0, row["id"]), None, None, None
            continue
        payload = _payload(row["payload_json"])
        if row["reason"] == "revoked_by_operator":
            decision = "revoke"
        else:
            decision = "approve" if row["status"] == "approved" else "reject"
        kind = payload.get("kind")
        fields = {"state": row["status"], "decision_code": decision, "decided_by": decided_by,
                  "plugin_kind": kind if kind in ("strategy", "indicator") else None}
        if payload.get("candidate_origin") == reevaluation_view.ORIGIN:
            fields["candidate_origin"] = reevaluation_view.ORIGIN
            if row["status"] == "rejected":
                phase = reevaluation_view.deploy_phase(conn, payload, row["decided_at"])
                if phase is not None:
                    # 途中で落ちた停止は、人が完了させる必要のある状態と同じ
                    fields["deploy_phase"] = "needs_retry" if phase == "intent" else phase
        yield (decided, 0, row["id"]), "approval_state_changed", f"approval:{row['id']}", fields


def _deploy_events(conn: sqlite3.Connection, since: str, floor: datetime):
    rows = conn.execute(
        "SELECT op_id,op_kind,name,phase,revoke,actor,created_at FROM plugin_deploy_ops "
        "WHERE (actor=? OR request_id IS NOT NULL) AND created_at>=? AND phase!='intent' "
        "AND op_kind!='revoke' ORDER BY op_id", (_LOCAL_ACTOR, since))
    for row in rows.fetchall():
        created = _parse_utc(row["created_at"])
        if created is None or created < floor:
            continue
        state = "done" if row["phase"] == "done" else "incomplete"
        ref = f"deploy:{row['op_id']}"
        if conn.execute(
                "SELECT 1 FROM ops_events WHERE code='plugin_deploy_changed' AND ref=? "
                "AND json_extract(fields_json,'$.state')=?", (ref, state)).fetchone():
            continue
        yield (created, 1, row["op_id"]), "plugin_deploy_changed", ref, {
            "action": _ACTIONS[row["op_kind"]], "state": state, "plugin": row["name"],
            "revoked": int(row["revoke"]), "decided_by": row["actor"]}


def sweep(conn: sqlite3.Connection, events: EventStore, now: datetime) -> int:
    """未通知の決定を event にする。出した件数を返す。"""
    now = now.astimezone(timezone.utc)
    floor = _enabled_at(conn, now)
    # 文字列の比較は秒までの粗い絞り込み。正確な比較は時刻に直して行う
    since = floor.strftime("%Y-%m-%dT%H:%M:%S")
    # 通知の順が実際の操作の順と逆にならないよう、2 つの系列を時刻で並べる
    found = sorted([*_approval_events(conn, since, floor, now),
                    *_deploy_events(conn, since, floor)], key=lambda item: item[0])
    emitted = 0
    for _order, code, ref, fields in found[:BATCH_LIMIT]:
        if code is None:
            break  # 後の決定を先に出すと順が逆になるので、次の回に回す
        try:
            emitted += events.emit_best_effort(code, ref, fields) is not None
        except EventSchemaError:
            _log.warning("decision_notice_skipped reason=schema")
    return emitted
