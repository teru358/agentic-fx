"""前回の service が正常に終わったかの印 (alert_state の 1 行)。

起動で「実行中」にし、正常な停止だけが戻す。戻っていなければ前回は異常終了で、
知らせは 1 時間に 1 回まで、間の回数を次の知らせに添える。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta

from agentic_fx.store import alert_state

_NOTICE_INTERVAL = timedelta(hours=1)


def _load(conn: sqlite3.Connection) -> dict:
    """読めない・壊れた印は、記録が無いのと同じに扱う。"""
    state = {"running": False, "run_id": None, "notified_at": None, "suppressed": 0}
    try:
        raw = json.loads(alert_state.get(conn, alert_state.SERVICE_RUN_KEY) or "{}")
        state["running"] = raw.get("running") is True
        if isinstance(raw.get("run_id"), str):
            state["run_id"] = raw["run_id"]
        if raw.get("notified_at") is not None:
            at = datetime.fromisoformat(raw["notified_at"])
            if at.tzinfo is not None:
                state["notified_at"] = at
        if type(raw.get("suppressed")) is int and raw["suppressed"] > 0:
            state["suppressed"] = raw["suppressed"]
    except (ValueError, TypeError, AttributeError):
        pass
    return state


def _save(conn: sqlite3.Connection, state: dict, now: datetime) -> None:
    at = state["notified_at"]
    alert_state.set(conn, alert_state.SERVICE_RUN_KEY, json.dumps(
        {**state, "notified_at": None if at is None else at.isoformat()}), now=now,
        commit=False)


@contextmanager
def _write_txn(conn: sqlite3.Connection):
    """読んでから書くまでを 1 つの書込み transaction にする。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def mark_started(conn: sqlite3.Connection, now: datetime, run_id: str) -> int | None:
    """実行中の印を書く。今知らせるなら、前の知らせから黙った回数。知らせないなら None。"""
    with _write_txn(conn):
        state = _load(conn)
        notice = None
        if state["running"]:
            last = state["notified_at"]
            # 時計が戻って前回が未来に見えるときは、黙り続けないよう知らせる
            if last is None or now < last or now - last >= _NOTICE_INTERVAL:
                notice = state["suppressed"]
                state.update(notified_at=now, suppressed=0)
            else:
                state["suppressed"] += 1
        state.update(running=True, run_id=run_id)
        _save(conn, state, now)
    return notice


def mark_clean(conn: sqlite3.Connection, now: datetime, run_id: str) -> None:
    """この実行が書いた印だけを戻す。"""
    with _write_txn(conn):
        state = _load(conn)
        if state["run_id"] != run_id:
            return
        state["running"] = False
        _save(conn, state, now)
