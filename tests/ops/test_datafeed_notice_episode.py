"""state machine が書いた記録を、同じ DB の ops sweep が順に event にする (配線の通し)。

machine と ops は別の接続。時刻は水曜の開場中の実時刻の例で、期待値は設計の表から手で書いた。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from agentic_fx.datafeed.outage import OutageStateMachine

from tests.datafeed.test_outage_notices import KEY, WIDTHS, _open_position, _tick

UTC = timezone.utc
START = datetime(2026, 10, 7, 9, 0, tzinfo=UTC)


def _machine(env, **kw):
    conn = env.connect()
    machine = OutageStateMachine(conn, hard_keys=frozenset({KEY}), interval_widths=WIDTHS,
                                 grace=timedelta(seconds=30), storage_source="mt5-live", **kw)
    return conn, machine


def _start_stop(conn, machine, now):
    """建玉ありの停止中 (degraded、epoch 1) を直接用意する。停止に至る観測の経路は遷移表の
    test が確かめるので、ここは記録から event までの配線に絞る。"""
    machine._ensure_row(now - timedelta(minutes=1))
    _tick(conn, machine, now - timedelta(minutes=3))
    conn.execute(
        "UPDATE datafeed_outage_state SET state='degraded', epoch=1, entered_degraded_at=?, "
        "pending_human_confirmation=1, updated_at=? WHERE id=1", (now.isoformat(), now.isoformat()))
    conn.execute(
        "INSERT INTO datafeed_outage_gap (pair, interval, epoch, gap_start, replay_through, "
        "source) VALUES ('USDJPY', '1m', 1, ?, NULL, 'mt5-live')",
        ((now - timedelta(minutes=2)).isoformat(),))
    conn.commit()
    machine._reset_ready_streak = False


def _guard_events(conn):
    out = []
    for row in conn.execute("SELECT fields_json FROM ops_events ORDER BY id"):
        fields = json.loads(row["fields_json"])
        out.append((fields["state"], fields["generation"]))
    return out


def test_stop_and_stable_recovery_emit_once_across_connections(ops_env):
    ops_env.wall.now = START
    service = ops_env.service(datafeed_notices=True)
    conn, machine = _machine(ops_env)
    _open_position(conn, START)
    for minute in range(11):
        _tick(conn, machine, START + timedelta(minutes=minute), failed=True)
    for minute in range(11, 17):
        _tick(conn, machine, START + timedelta(minutes=minute))
    ops_env.wall.now = START + timedelta(minutes=17)
    service.emit_pending_notices(improve_enabled=False)
    assert _guard_events(ops_env.conn) == [("stopped", 1), ("resumed", 1)]
    service.emit_pending_notices(improve_enabled=False)
    assert _guard_events(ops_env.conn) == [("stopped", 1), ("resumed", 1)]
