from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import random

import pytest

from agentic_fx.backtest.excess import Proposal, _score_one
from agentic_fx.core.contracts import Bar


@pytest.mark.parametrize('minutes', [15, 45])
@pytest.mark.parametrize('seed', range(5))
def test_array_matches_individual_scores(monkeypatch, seed, minutes):
    from agentic_fx.backtest import excess
    from agentic_fx.backtest.excess import _ArrayFeed
    monkeypatch.setattr(excess, 'day_close_before', lambda rule: timedelta(minutes=minutes))
    rng = random.Random(seed)
    width = timedelta(minutes=15)
    start = [datetime(2026, 3, 6, tzinfo=timezone.utc), datetime(2026, 10, 30, tzinfo=timezone.utc),
             datetime(2025, 12, 24, tzinfo=timezone.utc), datetime(2025, 12, 31, tzinfo=timezone.utc),
             datetime(2026, 3, 6, tzinfo=timezone.utc)][seed]
    bars = []
    for i in range(4 * 96):
        if rng.random() < .06:
            continue
        o = 100 + rng.uniform(-2, 2)
        bars.append(Bar('USDJPY', '15m', start + i*width, o,
                        o + rng.uniform(0, 3), o - rng.uniform(0, 3), o, 1,
                        spread=rng.choice([None, 0, .1, 3]), spread_estimate=.2))
    by_time = {b.ts: b for b in bars}
    feed = SimpleNamespace(_ordered=bars, latest_completed=lambda t: by_time.get(t-width))
    source = 'mt5' if seed % 2 else 'test'
    array = _ArrayFeed(feed, width, source, None, None)
    seen = set()
    times = [start + i*width for i in range(4*96)]
    for direction in ('long', 'short'):
        for distance in (0, .1, 1, 4, 100):
            proposals = [Proposal('USDJPY', t, direction, 'market', 100 - (1 if direction == 'long' else -1)*distance,
                                  100 + (1 if direction == 'long' else -1)*distance, 100) for t in times]
            if distance == 0:
                from agentic_fx.core import market_hours
                from agentic_fx.core.paper_fills import price_offsets
                chosen = next(b for b in bars if market_hours.is_market_open(b.ts + width))
                spread = chosen.spread if chosen.spread is not None else chosen.spread_estimate
                bid, ask = price_offsets(source, spread)
                entry = chosen.close + (ask if direction == 'long' else bid)
                proposals.append(Proposal('USDJPY', chosen.ts, direction, 'market', entry, entry + 1, chosen.close))
            actual = array.score(proposals)
            for p, result in zip(proposals, actual):
                expected = _score_one(p, feed, width, source, None, None)
                assert result.status == expected.status
                assert result.filled == expected.filled
                if expected.r is not None:
                    assert result.r == pytest.approx(expected.r, abs=1e-12, rel=0)
                seen.add(result.status)
    assert {'scored', 'no_bar', 'crossed', 'unscorable'} <= seen


def test_width_quantiles_have_member_weights():
    from agentic_fx.backtest.excess import _width_groups
    t = datetime(2026, 1, 5, tzinfo=timezone.utc)
    p = Proposal('USDJPY', t, 'long', 'market', 99, 102, 100)
    groups = _width_groups([(p, float(i), float(2*i), 0.) for i in range(11)])
    assert [len(members) for _, members in groups] == [2, 2, 2, 2, 3]
    assert [width for width, _ in groups] == [(0.5, 1), (2.5, 5), (4.5, 9), (6.5, 13), (9, 18)]


@pytest.mark.parametrize('bad_draws,expected', [(200, True), (201, False)])
def test_bootstrap_discards_draws_with_missing_group_baseline(monkeypatch, bad_draws, expected):
    import agentic_fx.backtest.excess as excess
    from agentic_fx.backtest.dataset import HistoryDataset
    from tests.backtest.factories import SETTINGS
    start = datetime(2026, 1, 4, 22, tzinfo=timezone.utc)
    bars = [Bar('USDJPY', '5m', start + timedelta(hours=i), 100, 101, 99, 100, 1, spread=0)
            for i in range(14*24)]
    monkeypatch.setattr(excess, 'BarFeed', lambda *a, **k: SimpleNamespace(_ordered=bars))
    monkeypatch.setattr(excess, '_score_one', lambda p, *a: excess._Result(2., 'scored'))
    monkeypatch.setattr(excess._ArrayFeed, 'score', lambda self, ps, **kw: [
        excess._Result(1., 'scored') if p.decided_at < start+timedelta(days=7)
        else excess._Result(None, 'crossed') for p in ps])
    class Draws:
        def __init__(self, seed): self.i = 0
        def choices(self, population, k):
            self.i += 1
            return [1, 1] if self.i <= bad_draws else [0, 0]
    monkeypatch.setattr(excess.random, 'Random', Draws)
    ps = [Proposal('USDJPY', start+timedelta(hours=1), 'long', 'market', 98, 102, 100)]*15
    ps += [Proposal('USDJPY', start+timedelta(days=7, hours=1), 'long', 'market', 98, 102, 100)]*15
    result = excess.measure_excess(ps, history_conn=None, settings=SETTINGS,
        dataset=HistoryDataset('mt5', '5m'), pairs=['USDJPY'], eval_timeframe='1h',
        start=start, end=start+timedelta(days=14), content_hash='x')
    assert (result['interval'] is not None) is expected
    if expected:
        assert result['interval'] == pytest.approx([1, 1])


def test_pair_weights_and_weekly_baselines_are_recomputed(monkeypatch):
    import agentic_fx.backtest.excess as excess
    from agentic_fx.backtest.dataset import HistoryDataset
    from tests.backtest.factories import SETTINGS
    start = datetime(2026, 1, 4, 22, tzinfo=timezone.utc)
    def feed(conn, pair, **kwargs):
        bars = [Bar(pair, '5m', start+timedelta(hours=i), 100, 101, 99, 100, 1, spread=0)
                for i in range(14*24)]
        return SimpleNamespace(_ordered=bars)
    monkeypatch.setattr(excess, 'BarFeed', feed)
    monkeypatch.setattr(excess, '_score_one', lambda p, *args: excess._Result(5 if p.pair == 'USDJPY' else 9, 'scored'))
    monkeypatch.setattr(excess._ArrayFeed, 'score', lambda self, ps, **kw: [
        excess._Result((1 if p.pair == 'USDJPY' else 3) + (2 if p.decided_at >= start+timedelta(days=7) else 0), 'scored') for p in ps])
    class Draws:
        def __init__(self, seed): self.i = 0
        def choices(self, population, k):
            self.i += 1
            return [0, 0] if self.i % 2 else [1, 1]
    monkeypatch.setattr(excess.random, 'Random', Draws)
    ps = []
    for pair, counts in [('USDJPY', (8, 2)), ('EURUSD', (2, 18))]:
        for week, count in enumerate(counts):
            ps.extend([Proposal(pair, start+timedelta(days=7*week, hours=1), 'long', 'market', 98, 102, 100)]*count)
    result = excess.measure_excess(ps, history_conn=None, settings=SETTINGS,
        dataset=HistoryDataset('mt5', '5m'), pairs=['USDJPY', 'EURUSD'], eval_timeframe='1h',
        start=start, end=start+timedelta(days=14), content_hash='x')
    assert result['value'] == pytest.approx(16/3 - 240/239)
    assert result['interval'] == pytest.approx([3.8, 4.4])


def test_spread_filled_share_counts_entered_candidates():
    import sqlite3
    from agentic_fx.backtest.dataset import HistoryDataset
    from agentic_fx.backtest.excess import measure_excess
    from tests.backtest.factories import SETTINGS
    start = datetime(2026, 1, 5, tzinfo=timezone.utc)
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE ohlcv_history (symbol, interval, bar_time, open, high, low, close, volume, source, spread)')
    conn.executemany('INSERT INTO ohlcv_history VALUES (?,?,?,?,?,?,?,?,?,?)', [
        ('USDJPY', '5m', (start+timedelta(minutes=5*i)).isoformat(), 100, 103, 97, 100, 1, 'mt5', None if i % 2 else 0)
        for i in range(400)])
    ps = [Proposal('USDJPY', start+timedelta(minutes=5*i), 'long', 'market', 98, 102, 100) for i in range(30)]
    result = measure_excess(ps, history_conn=conn, settings=SETTINGS, dataset=HistoryDataset('mt5', '5m'),
        pairs=['USDJPY'], eval_timeframe='1h', start=start, end=start+timedelta(minutes=5*400), content_hash='x')
    assert result['scored'] == 30
    assert result['spread_filled_share'] == pytest.approx(.5)


def test_five_width_groups_use_medians_and_member_counts(monkeypatch):
    import agentic_fx.backtest.excess as excess
    from agentic_fx.backtest.dataset import HistoryDataset
    from tests.backtest.factories import SETTINGS
    start = datetime(2026, 1, 5, tzinfo=timezone.utc)
    bars = [Bar('USDJPY', '5m', start+timedelta(hours=i), 100, 101, 99, 100, 1, spread=0) for i in range(48)]
    monkeypatch.setattr(excess, 'BarFeed', lambda *args, **kwargs: SimpleNamespace(_ordered=bars))
    monkeypatch.setattr(excess, '_score_one', lambda *args: excess._Result(10, 'scored'))
    widths_seen = []
    def baseline(self, proposals, **kw):
        widths_seen.append(proposals[0].signal_close - proposals[0].stop_loss)
        return [excess._Result(p.signal_close - p.stop_loss, 'scored') for p in proposals]
    monkeypatch.setattr(excess._ArrayFeed, 'score', baseline)
    ps = [Proposal('USDJPY', start+timedelta(hours=1), 'long', 'market', 100-i, 100+i, 100)
          for i in range(1, 32)]
    result = excess.measure_excess(ps, history_conn=None, settings=SETTINGS,
        dataset=HistoryDataset('mt5', '5m'), pairs=['USDJPY'], eval_timeframe='1h',
        start=start, end=start+timedelta(days=2), content_hash='x')
    assert widths_seen == pytest.approx([3.5, 9.5, 15.5, 21.5, 28])
    assert result['by_direction']['long']['baseline_r'] == pytest.approx(16)
    assert result['value'] == pytest.approx(-6)
