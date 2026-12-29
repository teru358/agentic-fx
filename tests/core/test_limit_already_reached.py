from dataclasses import replace

import pytest

from tests.core.test_executor_snapshot import (NOW, QUOTE, _insert_intent, _make_executor,
                                    _open_intent, _start_trade_mission)
from agentic_fx.core.contracts import Quote


@pytest.mark.parametrize('direction,limit,reached', [
    ('long', 148.50, False), ('long', 148.51, True), ('long', 148.52, True),
    ('short', 148.50, False), ('short', 148.49, True), ('short', 148.48, True),
])
@pytest.mark.parametrize('mid', [False, True])
def test_reached_limit(tmp_path, direction, limit, reached, mid):
    ex = _make_executor(tmp_path)
    intent = _open_intent(entry_type='limit', limit_price=limit, expires_in='4h',
                          direction=direction, stop_loss=147 if direction == 'long' else 150,
                          take_profit=150 if direction == 'long' else 147)
    mid_id = _start_trade_mission(ex.conn)
    iid = _insert_intent(ex.conn, mid_id, intent)
    snap = ex.gather_open_snapshot(intent, exposure_pairs=[])
    if mid:
        from agentic_fx.core.sizing import fill_sides
        q = Quote('USDJPY', 148.50, 148.50, NOW, 'test', None)
        snap = replace(snap, quote=q)
        bid, ask = fill_sides(q, ex.settings.risk.pair_rules.get('USDJPY'), snap.spec)
        limit = (ask if direction == 'long' else bid) + (limit - (148.51 if direction == 'long' else 148.49))
        intent = replace(intent, limit_price=limit)
    out = ex.open_from_snapshot(intent, iid, snap, max_snapshot_age_sec=10)
    assert ('limit_already_reached' in out['reasons']) is reached
    if reached:
        assert ex.conn.execute('select count(*) from orders').fetchone()[0] == 0
        assert 'bid=' in (tmp_path / 'activity.log').read_text()


def test_signal_limit_is_not_checked(tmp_path):
    ex = _make_executor(tmp_path)
    intent = _open_intent(entry_type='limit', limit_price=148.52, expires_in='4h')
    mid = _start_trade_mission(ex.conn)
    ex.conn.execute("update missions set trigger='signal:test' where id=?", (mid,))
    iid = _insert_intent(ex.conn, mid, intent)
    snap = ex.gather_open_snapshot(intent, exposure_pairs=[])
    out = ex.open_from_snapshot(intent, iid, snap, max_snapshot_age_sec=10)
    assert 'limit_already_reached' not in out['reasons']


@pytest.mark.parametrize('trigger,has_quote', [('cron', True), ('signal:test', False)])
def test_placed_activity_preserves_signal_text(tmp_path, trigger, has_quote):
    ex = _make_executor(tmp_path)
    intent = _open_intent(entry_type='limit', limit_price=148.20, expires_in='4h', take_profit=149.00)
    mid = _start_trade_mission(ex.conn)
    ex.conn.execute('update missions set trigger=? where id=?', (trigger, mid))
    iid = _insert_intent(ex.conn, mid, intent)
    snap = ex.gather_open_snapshot(intent, exposure_pairs=[])
    assert ex.open_from_snapshot(intent, iid, snap, max_snapshot_age_sec=10)['result'] == 'pending'
    log = (tmp_path / 'activity.log').read_text()
    assert 'limit_placed' in log
    assert ('bid=' in log) is has_quote
    if has_quote:
        assert 'quote_ts=' in log and 'source=' in log and 'captured_at=' in log and 'mid_derived=' in log


def test_gate_rejection_records_quote(tmp_path):
    ex = _make_executor(tmp_path)
    intent = _open_intent(entry_type='limit', limit_price=148.20, expires_in='4h', take_profit=148.21)
    mid = _start_trade_mission(ex.conn)
    iid = _insert_intent(ex.conn, mid, intent)
    snap = ex.gather_open_snapshot(intent, exposure_pairs=[])
    assert ex.open_from_snapshot(intent, iid, snap, max_snapshot_age_sec=10)['result'] == 'rejected'
    assert 'bid=' in (tmp_path / 'activity.log').read_text()
