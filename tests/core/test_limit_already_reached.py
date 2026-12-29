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
                          direction=direction, stop_loss=148 if direction == 'long' else 149,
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
    assert out['result'] == 'pending' and out['reasons'] == []
    assert ex.conn.execute('select status from orders').fetchone()[0] == 'pending_fill'
    activity = (tmp_path / 'activity.log').read_text()
    assert 'limit_placed' in activity and 'bid=' not in activity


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


def test_econ_window_takes_precedence_over_reached_limit(tmp_path):
    ex = _make_executor(tmp_path)
    intent = _open_intent(entry_type='limit', limit_price=148.52, expires_in='4h')
    mid = _start_trade_mission(ex.conn)
    iid = _insert_intent(ex.conn, mid, intent)
    snap = ex.gather_open_snapshot(intent, exposure_pairs=[])
    result = ex.open_from_snapshot(intent, iid, snap, max_snapshot_age_sec=10,
                                   econ_window=(True, (1,)))
    assert 'economic event avoidance window active' in result['reasons'][0]
    assert ex.conn.execute('select reject_category from trade_intents where id=?', (iid,)).fetchone()[0] == 'econ_window'
    from agentic_fx.loops.trade_loop import gate_reject_streak
    assert gate_reject_streak(ex.conn)[1] == 0


def test_reached_limit_still_latches_drawdown(tmp_path):
    from agentic_fx.core.accounting import record_snapshot
    ex = _make_executor(tmp_path)
    record_snapshot(ex.conn, now=NOW, balance=970_000, equity=970_000)
    intent = _open_intent(entry_type='limit', limit_price=148.52, expires_in='4h')
    mid = _start_trade_mission(ex.conn)
    iid = _insert_intent(ex.conn, mid, intent)
    snap = ex.gather_open_snapshot(intent, exposure_pairs=[])
    result = ex.open_from_snapshot(intent, iid, snap, max_snapshot_age_sec=10)
    assert any('kill switch: drawdown' in reason for reason in result['reasons'])
    assert ex.state.load().kill_switch_latched


@pytest.mark.parametrize('pair,mid', [('USDJPY', '148.12'), ('USDJPY', '150.37'),
                                       ('USDJPY', '137.81'), ('EURUSD', '1.06712'),
                                       ('EURUSD', '1.10237'), ('EURUSD', '0.98781')])
@pytest.mark.parametrize('direction', ['long', 'short'])
@pytest.mark.parametrize('ahead', [False, True])
def test_decimal_mid_quote_exact_and_point_one_pip(tmp_path, pair, mid, direction, ahead):
    from decimal import Decimal
    from tests.core.test_risk_gate import _ctx, _intent, SPEC, IDENTITY_JPY, USD_TO_JPY
    from agentic_fx.core.contracts import ConversionRate
    pip = Decimal('0.01') if pair == 'USDJPY' else Decimal('0.0001')
    price = Decimal(mid)
    side = price + pip / 2 if direction == 'long' else price - pip / 2
    limit = side + ((-pip / 10 if direction == 'long' else pip / 10) if ahead else 0)
    spec = SPEC if pair == 'USDJPY' else replace(SPEC, symbol=pair, pip_size=float(pip), base_currency='EUR', quote_currency='USD')
    quote = Quote(pair, float(price), float(price), NOW, 'test', None)
    intent = _intent(pair=pair, direction=direction, limit_price=float(limit),
                     stop_loss=float(limit + (-40 if direction == 'long' else 40) * pip),
                     take_profit=float(limit + (100 if direction == 'long' else -100) * pip))
    context = _ctx(spec=spec, quote=quote, now=NOW,
                   quote_to_account=IDENTITY_JPY if pair == 'USDJPY' else ConversionRate(148.51, 'USD', 'JPY', (NOW,)),
                   base_to_account=USD_TO_JPY if pair == 'USDJPY' else ConversionRate(160, 'EUR', 'JPY', (NOW,)))
    ex = _make_executor(tmp_path)
    iid = _insert_intent(ex.conn, _start_trade_mission(ex.conn), intent)
    result = ex._evaluate_and_execute_open(intent, iid, context, check_limit_reached=True)
    assert result['result'] == ('pending' if ahead else 'rejected'), result
    assert ('limit_already_reached' in result['reasons']) is (not ahead)
