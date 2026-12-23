"""接触・不明の停止通知は、通常の停止通知とは別の event になる。

通常の停止の記録 (epoch, stopped, '') と接触の記録 (epoch, stopped, 'contact') は、同じ epoch に
並んでも一方が他方に吸収されない。実 sqlite と実 EventStore で動かし、期待値は設計の表から手で書く。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentic_fx.ops import datafeed_notices
from agentic_fx.store import alert_state

UTC = timezone.utc
FLOOR = datetime(2026, 10, 5, 0, 0, tzinfo=UTC)


@pytest.fixture
def rig(ops_env):
    service = ops_env.service(datafeed_notices=True)
    return SimpleNamespace(env=ops_env, service=service, conn=ops_env.conn)


def _notice(conn, epoch, state, *, at, key=""):
    conn.execute(
        "INSERT INTO datafeed_outage_notices(epoch, notice_state, request_key, occurred_at, event_id) "
        "VALUES (?,?,?,?,NULL)", (epoch, state, key, at.isoformat()))
    conn.commit()


def _events(conn):
    out = []
    for row in conn.execute("SELECT fields_json FROM ops_events WHERE code='guard_state_changed' "
                            "ORDER BY id"):
        fields = json.loads(row["fields_json"])
        if fields["guard_kind"] == "data_feed":
            out.append((fields["state"], fields["generation"]))
    return out


def _link(conn, epoch, state, key):
    return conn.execute(
        "SELECT event_id FROM datafeed_outage_notices WHERE epoch=? AND notice_state=? "
        "AND request_key=?", (epoch, state, key)).fetchone()["event_id"]


def _sweep(rig):
    rig.service.emit_pending_notices(improve_enabled=False)


def _enabled(rig):
    _sweep(rig)
    assert alert_state.get(rig.conn, datafeed_notices.PRODUCER_KEY) is not None


def test_old_contact_notices_are_left_unemitted(rig):
    _enabled(rig)
    _notice(rig.conn, 4, "stopped", key="contact", at=FLOOR + timedelta(minutes=1))
    _notice(rig.conn, 4, "stopped", at=FLOOR + timedelta(minutes=1))
    _sweep(rig)
    assert _events(rig.conn) == [("stopped", 4)]
    assert _link(rig.conn, 4, "stopped", "contact") is None
