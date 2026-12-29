from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.core import paper_fills, sizing
from agentic_fx.core.contracts import Bar
from agentic_fx.core.order_protection import close_at_open, plan_open, plan_late, plan_pending
from agentic_fx.datafeed.price_provider import _SPECS
from agentic_fx.store import signal_shadow
from tests.backtest.factories import SETTINGS

T = datetime(2026, 7, 22, 12, tzinfo=timezone.utc)
M = timedelta(minutes=1)


def bar(o=100, h=101, l=99, spread=.04):
    return Bar('USDJPY', '1m', T, o, h, l, o, 1, spread=spread)


def test_offsets_use_source_and_shared_tolerant_maximum():
    rule, spec = SETTINGS.risk.pair_rules['USDJPY'], _SPECS['USDJPY']
    for observed, want, source in [(None, .01, 'configured'), (.004, .01, 'configured'),
                                   (.01 + 5e-9, .01, 'configured'),
                                   (.01000001, .01, 'configured'),
                                   (.01 + 2e-8, .01 + 2e-8, 'measured'),
                                   (.04, .04, 'measured')]:
        spread, selected = sizing.bar_spread(bar(spread=observed), rule, spec)
        assert spread == want
        assert selected == source
        for origin, offsets in [('mt5', (0, want)), ('mt5-live', (0, want)),
                                ('unknown', (-want / 2, want / 2))]:
            assert paper_fills.price_offsets(origin, spread) == offsets
    assert sizing.bar_spread(bar(spread=.04), None, spec, fallback=.08)[0] == .04
    assert sizing.bar_spread(bar(spread=None), None, spec, fallback=.08)[0] == .08


@pytest.mark.parametrize('offsets', [(0, .04), (-.02, .02)])
@pytest.mark.parametrize('direction', ['long', 'short'])
def test_limit_boundary_and_favourable_gap(offsets, direction):
    bid, ask = offsets
    price = 99 + ask if direction == 'long' else 101 + bid
    order = {'direction': direction, 'requested_price': price}
    assert paper_fills.check_limit_fill(order, bar(), offsets) == price
    gap = bar(o=98, h=99, l=97) if direction == 'long' else bar(o=102, h=103, l=101)
    assert paper_fills.check_limit_fill(order, gap, offsets) == gap.open + (ask if direction == 'long' else bid)
    missed = {**order, 'requested_price': price + (-.001 if direction == 'long' else .001)}
    assert paper_fills.check_limit_fill(missed, bar(), offsets) is None


@pytest.mark.parametrize('offsets', [(0, .04), (-.02, .02)])
@pytest.mark.parametrize('direction', ['long', 'short'])
def test_stop_target_prices_and_gap_use_exit_side_once(offsets, direction):
    bid, ask = offsets
    shift = bid if direction == 'long' else ask
    sl = 99 + shift if direction == 'long' else 101 + shift
    tp = 101 + shift if direction == 'long' else 99 + shift
    order = {'direction': direction, 'stop_loss': sl, 'take_profit': tp}
    assert paper_fills.exit_hits(order, bar(), offsets) == (True, True)
    assert paper_fills.check_exit(order, bar(), offsets) == ('sl', sl)
    gap = bar(o=98, h=99, l=97) if direction == 'long' else bar(o=102, h=103, l=101)
    assert paper_fills.check_exit(order, gap, offsets) == ('sl', gap.open + shift)
    target_only = bar(l=100) if direction == 'long' else bar(h=100)
    assert paper_fills.check_exit(order, target_only, offsets) == ('tp', tp)
    assert paper_fills.check_exit(order, target_only, offsets, entry_same_bar=True) is None
    assert close_at_open(order, bar(), offsets, T, M).price == 100 + shift


def test_each_bar_and_late_bar_use_their_own_spread():
    first = bar(h=100.5, l=99.5, spread=.01)
    second = replace(first, ts=T + M, spread=.20)
    order = {'direction': 'short', 'stop_loss': 100.6, 'take_profit': None}
    offsets_fn = lambda b: paper_fills.price_offsets('mt5', b.spread)
    plan = plan_open(order, [first, second], width=M, offsets_fn=offsets_fn, deadline=None)
    assert plan.action.reason == 'sl'
    assert plan.action.price == 100.6
    assert plan.action.price_at == T + M
    late = plan_late(order, [second], width=M, offsets_fn=offsets_fn,
                     first=T, applied_through=T + M, deadline=None, fill_bar_time=None)
    assert late == plan.action
    pending = {'direction': 'long', 'requested_price': 99.6}
    got = plan_pending(pending, [second], width=M, offsets_fn=offsets_fn,
                       expires_at=None, may_fill=lambda b, p: True)
    assert got.action is None


@pytest.mark.parametrize('source,shift', [('mt5', 0), ('unknown', -.02)])
def test_plan_deadline_uses_first_bar_exit_side(source, shift):
    order = {'direction': 'long', 'stop_loss': 98, 'take_profit': 102}
    got = plan_open(order, [bar()], width=M, offsets_fn=lambda b: paper_fills.price_offsets(source, .04), deadline=T)
    assert got.action.price == 100 + shift
    assert got.action.reason == 'day_rollover'


@pytest.mark.parametrize("stored_at", [timedelta(seconds=30), timedelta(minutes=-1)],
                         ids=["off_grid", "before_the_observation"])
def test_a_stored_entry_without_its_minute_is_settled_as_insufficient(stored_at):
    t0 = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
    day_end = datetime(2026, 7, 22, 21, 0, tzinfo=timezone.utc)
    rows = [Bar("USDJPY", "1m", t0 + timedelta(minutes=i), 148, 148.1, 147.9, 148, 1)
            for i in range((day_end - t0) // timedelta(minutes=1))]
    result = paper_fills.resolve_shadow(
        rows, direction="long", kind="market", requested_price=None, stop_loss=147.0,
        take_profit=149.0, spread=0.01, t0=t0, pip_size=0.01,
        stored_entry=(148.0, t0 + stored_at), before=timedelta(minutes=15))
    assert result.result_code == signal_shadow.RESULT_DATA_INSUFFICIENT
    assert result.state == signal_shadow.STATE_RESOLVED
    assert (result.entry_price, result.entry_at) == (148.0, t0 + stored_at)
