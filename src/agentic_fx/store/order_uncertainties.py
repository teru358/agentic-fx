"""後着足との差分と、注文単位の通知予約を保存する。"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Sequence

from agentic_fx.core.late_bars import Difference


def _iso(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("times must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat()


def add(conn: sqlite3.Connection, differences: Sequence[Difference], source: str,
        *, detected_at: datetime) -> None:
    detected = _iso(detected_at)
    for difference in differences:
        bar = difference.bar
        conn.execute(
            "INSERT OR IGNORE INTO order_uncertainties "
            "(order_id,source,bar_time,kind,open,high,low,close,decided_price,decided_at,detected_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (difference.order_id, source, _iso(bar.ts), difference.kind, bar.open, bar.high,
             bar.low, bar.close, difference.decided_price,
             _iso(difference.decided_at) if difference.decided_at is not None else None, detected))
        if difference.kind != "limit":
            conn.execute(
                "INSERT OR IGNORE INTO order_uncertainty_notices (order_id,created_at,event_id) "
                "VALUES (?,?,NULL)", (difference.order_id, detected))


def list_since(conn: sqlite3.Connection, since: datetime) -> list[dict]:
    rows = conn.execute("SELECT * FROM order_uncertainties WHERE detected_at>=? "
                        "ORDER BY detected_at,order_id,source,bar_time", (_iso(since),)).fetchall()
    return [dict(row) for row in rows]


def pending_notices(conn: sqlite3.Connection) -> list[int]:
    rows = conn.execute("SELECT order_id FROM order_uncertainty_notices WHERE event_id IS NULL "
                        "ORDER BY order_id").fetchall()
    return [int(row[0]) for row in rows]


def mark_noticed(conn: sqlite3.Connection, order_id: int, event_id: int) -> None:
    conn.execute("UPDATE order_uncertainty_notices SET event_id=? WHERE order_id=?",
                 (event_id, order_id))
