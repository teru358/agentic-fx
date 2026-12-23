"""注文ごとの通知予約と event を同じ transaction で確定する。"""
from __future__ import annotations

import logging
from datetime import datetime

from agentic_fx.store import order_uncertainties
from agentic_fx.store.db import rollback_or_block
from .datafeed_notices import BATCH_LIMIT, Retries
from .events import EventStore

_log = logging.getLogger(__name__)


def sweep(conn, events: EventStore, now: datetime, *, retries: Retries) -> int:
    if conn.in_transaction or getattr(conn, "commit_blocked", False):
        return 0
    done = failures = 0
    for order_id in order_uncertainties.pending_notices(conn):
        if done >= BATCH_LIMIT:
            break
        key = (order_id,)
        if not retries.due(key, now):
            continue
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT created_at,event_id FROM order_uncertainty_notices WHERE order_id=?",
                (order_id,)).fetchone()
            if row is None or row["event_id"] is not None:
                conn.rollback()
                continue
            event_id = events.insert(
                "guard_state_changed", "instance",
                {"guard_kind": "late_bar", "state": "uncertain", "generation": order_id},
                not_before=datetime.fromisoformat(row["created_at"]))
            order_uncertainties.mark_noticed(conn, order_id, event_id)
            conn.commit()
        except BaseException as exc:
            rollback_or_block(conn)
            if not isinstance(exc, Exception):
                raise
            retries.failed(key, now)
            _log.warning("order_uncertainty_notice_deferred")
            failures += 1
            if failures >= 3 or conn.in_transaction or getattr(conn, "commit_blocked", False):
                return done
            continue
        retries.succeeded(key)
        done += 1
    return done
