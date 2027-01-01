"""更新が止まったニュース源の、状態の行と通知の書込み。

収集側は通知の記録を直接扱わないので、この関数を起動側から渡す。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime

from agentic_fx.store import alert_state, news_freshness

from .events import EventStore

CODE = "news_source_freshness"


def record(conn: sqlite3.Connection, source, articles,
           now: datetime) -> news_freshness.Notice | None:
    """源の行を読み直し、状態の行と通知を 1 つの transaction で書く。

    ``source`` は取得を始めた時の源の行。その後に変えられた源には書かない。
    """
    conn.execute("BEGIN IMMEDIATE")
    current = conn.execute("SELECT enabled, changed_at FROM news_sources WHERE id=?",
                           (source["id"],)).fetchone()
    if (current is None or not current["enabled"]
            or current["changed_at"] != source["changed_at"]):
        conn.rollback()
        return None
    key = news_freshness.key(source["id"])
    row, notice = news_freshness.next_row(
        news_freshness.parse(alert_state.get(conn, key)), changed_at=source["changed_at"],
        fetcher=source["fetcher"], articles=articles, now=now)
    alert_state.set(conn, key, news_freshness.encode(row), now=now, commit=False)
    if notice is not None:
        EventStore(conn, wall_clock=lambda: now).insert(
            CODE, f"news:{source['id']}", news_freshness.event_fields(source["name"], notice))
    conn.commit()
    return notice
