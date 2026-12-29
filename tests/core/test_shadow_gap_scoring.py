from datetime import datetime, timedelta, timezone
from dataclasses import replace
import importlib.util
from pathlib import Path
import random
import sys

import pytest

from agentic_fx.core.contracts import Bar
from agentic_fx.core.paper_fills import resolve_shadow, select_limit_entry, day_close_deadline
from agentic_fx.store.ohlcv_slices import SliceRow, open_minutes, QUALITY_OUTAGE

T0 = datetime(2026, 11, 2, 20, 0, tzinfo=timezone.utc)
BEFORE = timedelta(minutes=15)
END = day_close_deadline(T0, BEFORE)

def bar(t, **kw):
    return Bar('USDJPY', '1m', t, kw.get('o', 150), kw.get('h', 150.2), kw.get('l', 149.8), kw.get('c', 150), 1)

def marker(t, reason):
    return SliceRow(t, None, None, None, None, None, 'econ-normalizer', QUALITY_OUTAGE, reason)

def rows(end=END):
    return [bar(t) for t in open_minutes(T0, end)]

def score(rs, kind='market', **kwargs):
    return resolve_shadow(rs, before=BEFORE, direction='long', kind=kind, requested_price=149.5 if kind == 'limit' else None,
                          stop_loss=149, take_profit=None, spread=0, t0=T0, pip_size=.01, **kwargs)

@pytest.mark.parametrize('indexes,expected', [([1], (1, 1)), ([1, 2], (2, 2)), ([0], (1, 1))])
def test_market_missing_skipped(indexes, expected):
    rs = rows()
    for i in indexes: rs[i] = marker(rs[i].ts, 'missing')
    r = score(rs)
    assert (r.result_code, r.insufficient_reason, r.gap_bars, r.gap_longest) == ('day_close', None, *expected)
    assert r.entry_at == T0 + timedelta(minutes=1 if 0 in indexes else 0)

@pytest.mark.parametrize('reason,expected', [('missing','deadline_gap'), ('conflict','conflict'), ('invalid','invalid'), (None,'unknown_gap')])
def test_markers_are_classified(reason, expected):
    rs = rows()
    i = -1 if reason == 'missing' else 1
    rs[i] = marker(rs[i].ts, reason)
    r = score(rs)
    assert (r.result_code, r.insufficient_reason, r.gap_bars, r.gap_longest) == ('data_insufficient', expected, 0, 0)

def test_limit_missing_before_fill_and_expiry_boundary():
    end = T0 + timedelta(hours=4)
    rs = rows(end)
    rs[0] = marker(T0, 'missing')
    rs[1] = bar(T0 + timedelta(minutes=1), l=149.4)
    selection = select_limit_entry(rs, before=BEFORE, t0=T0, requested_price=149.5, direction='long', spread=0)
    assert (selection.gap_bars, selection.gap_longest) == (1, 1)
    r = score(rs, 'limit')
    assert (r.result_code, r.gap_bars, r.gap_longest) == ('day_close', 1, 1)
    rs = rows(end)
    rs[-1] = marker(rs[-1].ts, 'missing')
    rs.append(bar(end, l=149.4))
    r = score(rs, 'limit')
    assert (r.result_code, r.insufficient_reason, r.gap_bars, r.gap_longest) == ('data_insufficient', 'deadline_gap', 0, 0)

def test_earlier_exit_ignores_later_marker():
    rs = rows()
    rs[1] = bar(rs[1].ts, l=148.5)
    rs[2] = marker(rs[2].ts, 'conflict')
    r = score(rs)
    assert (r.result_code, r.insufficient_reason, r.gap_bars, r.gap_longest) == ('sl', None, 0, 0)

def test_no_gap_matches_previous_implementation():
    spec = importlib.util.spec_from_file_location('legacy_paper_fills_v2', Path(__file__).with_name('legacy_paper_fills_v2.py'))
    old = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = old
    spec.loader.exec_module(old)
    rng = random.Random(20261228)
    for kind in ('market', 'limit'):
        for _ in range(30):
            rs = []
            for t in open_minutes(T0, T0 + timedelta(hours=4)):
                o = rng.uniform(149.5, 150.5)
                rs.append(bar(t, o=o, h=o+rng.random()*.3, l=o-rng.random()*.3, c=o))
            args = dict(direction='long', kind=kind, requested_price=149.5 if kind == 'limit' else None,
                        stop_loss=149, take_profit=150.8, spread=.02, t0=T0, pip_size=.01)
            a, b = (resolve_shadow(rs, before=timedelta(minutes=5), **args),
                    old.resolve_shadow(rs, **args))
            for name in ('state','result_code','entry_price','entry_at','exit_price','exit_at','range_end','pnl_pips'):
                assert getattr(a, name) == getattr(b, name)

@pytest.mark.parametrize('exit_kind', ['sl', 'tp'])
def test_protection_matches_scoring_across_gap(exit_kind):
    from agentic_fx.core.order_protection import plan_open, Close
    rs = rows()
    rs[1] = marker(rs[1].ts, 'missing')
    rs[2] = bar(rs[2].ts, l=148.5 if exit_kind == 'sl' else 149.8,
                h=151 if exit_kind == 'tp' else 150.2)
    order = dict(direction='long', stop_loss=149, take_profit=150.5)
    result = resolve_shadow(rs, before=BEFORE, kind='market', requested_price=None, spread=0, t0=T0, pip_size=.01, **order)
    plan = plan_open(order, [r for r in rs if isinstance(r, Bar)], width=timedelta(minutes=1),
                     offsets_fn=lambda b: (0, 0), deadline=END)
    assert isinstance(plan.action, Close)
    assert (result.result_code, result.exit_price, result.exit_at) == (plan.action.reason, plan.action.price, plan.action.price_at + timedelta(minutes=1))
    assert (result.gap_bars, result.gap_longest, plan.missing_bars) == (1, 1, 1)

def test_protection_limit_fill_across_gap():
    from agentic_fx.core.order_protection import plan_pending, Fill
    rs = rows(T0 + timedelta(hours=4))
    rs[1] = marker(rs[1].ts, 'missing')
    rs[2] = bar(rs[2].ts, l=149.4)
    order = dict(direction='long', requested_price=149.5)
    selection = select_limit_entry(rs, before=BEFORE, t0=T0, spread=0, **order)
    plan = plan_pending(order, [r for r in rs if isinstance(r, Bar)], width=timedelta(minutes=1),
                        offsets_fn=lambda b: (0, 0), expires_at=T0 + timedelta(hours=4), may_fill=lambda b, p: True)
    assert isinstance(plan.action, Fill)
    assert (selection.fill_bar, selection.entry_price, selection.gap_bars) == (plan.action.bar, plan.action.price, plan.missing_bars)

def test_missing_then_conflict_does_not_count_unconfirmed_missing():
    rs = rows()
    rs[1] = marker(rs[1].ts, 'missing')
    rs[2] = marker(rs[2].ts, 'conflict')
    r = score(rs)
    assert (r.insufficient_reason, r.gap_bars, r.gap_longest) == ('conflict', 0, 0)

def test_limit_does_not_fill_after_expiry():
    end = T0 + timedelta(hours=4)
    rs = rows(end) + [bar(end, l=149.4)]
    r = score(rs, 'limit')
    assert (r.result_code, r.insufficient_reason, r.gap_bars, r.gap_longest) == ('no_fill', None, 0, 0)


def test_unrecoverable_is_not_retained():
    from agentic_fx.datafeed.econ_bars import NormalizedBars
    data = NormalizedBars((), 0, False, unrecoverable=True, range_start=T0, range_end=END)
    r = score(data)
    assert (r.result_code, r.insufficient_reason, r.gap_bars, r.gap_longest) == ('data_insufficient', 'not_retained', 0, 0)


def test_counts_stop_at_exit_and_track_separate_runs():
    rs = rows()
    for i in (1, 3, 4, 7):
        rs[i] = marker(rs[i].ts, 'missing')
    rs[6] = bar(rs[6].ts, l=148.5)
    r = score(rs)
    assert (r.result_code, r.insufficient_reason, r.gap_bars, r.gap_longest) == ('sl', None, 3, 2)


@pytest.mark.parametrize('reason,expected', [('conflict', 'conflict'), ('invalid', 'invalid'), (None, 'unknown_gap')])
def test_limit_entry_rejects_non_missing_markers(reason, expected):
    rs = rows(T0 + timedelta(hours=4))
    rs[0] = marker(rs[0].ts, reason)
    r = score(rs, 'limit')
    assert (r.result_code, r.insufficient_reason, r.gap_bars, r.gap_longest) == ('data_insufficient', expected, 0, 0)


@pytest.mark.parametrize('index,reason,expected,bars', [
    (0, 'missing', 'day_close', 0),
    (0, 'conflict', 'day_close', 0),
    (2, 'missing', 'day_close', 1),
    (3, 'missing', 'day_close', 1),
    (3, 'conflict', 'data_insufficient', 0),
])
def test_stored_entry_gap_positions(index, reason, expected, bars):
    rs = rows()
    rs[index] = marker(rs[index].ts, reason)
    r = score(rs, stored_entry=(150, T0 + timedelta(minutes=2)))
    assert (r.result_code, r.gap_bars) == (expected, bars)


def test_stored_limit_entry_bar_cannot_take_profit():
    rs = rows()
    rs[2] = bar(rs[2].ts, h=151)
    r = resolve_shadow(rs, before=BEFORE, direction='long', kind='limit', requested_price=150,
                       stop_loss=149, take_profit=150.5, spread=0, t0=T0,
                       pip_size=.01, stored_entry=(150, T0 + timedelta(minutes=2)))
    assert r.result_code == 'day_close'


@pytest.mark.parametrize('start', [
    datetime(2026, 11, 2, 21, 50, tzinfo=timezone.utc),
    datetime(2026, 11, 2, 22, 1, tzinfo=timezone.utc),
    datetime(2026, 11, 1, 21, 55, tzinfo=timezone.utc),
])
@pytest.mark.parametrize('direction', ['long', 'short'])
@pytest.mark.parametrize('stored', [False, True])
def test_legacy_matches_across_rollover_and_weekend(start, direction, stored):
    spec = importlib.util.spec_from_file_location('legacy_extra', Path(__file__).with_name('legacy_paper_fills_v2.py'))
    old = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = old
    spec.loader.exec_module(old)
    minutes = open_minutes(start, start + timedelta(hours=28))
    rs = [bar(t) for t in minutes]
    args = dict(direction=direction, kind='market', requested_price=None,
                stop_loss=149 if direction == 'long' else 151,
                take_profit=None, spread=.02, t0=start, pip_size=.01,
                stored_entry=(150, minutes[0]) if stored else None)
    a, b = (resolve_shadow(rs, before=timedelta(minutes=5), **args),
                    old.resolve_shadow(rs, **args))
    for name in ('state', 'result_code', 'entry_price', 'entry_at', 'exit_price',
                 'exit_at', 'range_end', 'pnl_pips'):
        assert getattr(a, name) == getattr(b, name)
