from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentic_fx.backtest.excess import Proposal, _score_one
from agentic_fx.core.contracts import Bar

T = datetime(2026, 1, 7, 12, tzinfo=timezone.utc)
W = timedelta(minutes=5)


def bar(at, o=100, h=101, l=99, c=100):
    return Bar('USDJPY', '5m', at, o, h, l, c, 1, spread=0)


def test_one_trade_sl_precedes_tp():
    feed = SimpleNamespace(_ordered=[bar(T), bar(T + W, h=103, l=97)])
    feed.latest_completed = lambda t: feed._ordered[0]
    p = Proposal('USDJPY', T, 'long', 'market', 98, 102, 100)
    result = _score_one(p, feed, W, 'test', None, None)
    assert result.r == pytest.approx(-1)


def make_feed(bars):
    by_time = {b.ts: b for b in bars}
    return SimpleNamespace(_ordered=bars, latest_completed=lambda t: by_time.get(t-W))


@pytest.mark.parametrize('direction,sl,tp,expected', [
    ('long', 98, 102, -1), ('short', 102, 98, -1),
    ('long', 98, 101, .5), ('short', 102, 99, .5),
])
def test_exits(direction, sl, tp, expected):
    next_bar = bar(T+W, h=103 if expected == -1 or direction == 'long' else 100,
                   l=97 if expected == -1 or direction == 'short' else 100)
    p = Proposal('USDJPY', T, direction, 'market', sl, tp, 100)
    assert _score_one(p, make_feed([bar(T), next_bar]), W, 'test', None, None).r == pytest.approx(expected)


def test_missing_entry_no_tp_crossed_and_zero():
    feed = make_feed([bar(T), bar(T+W)])
    p = Proposal('USDJPY', T, 'long', 'market', 98, None, 100)
    from dataclasses import replace
    assert _score_one(p, feed, W, 'test', None, None).status == 'no_tp'
    assert _score_one(replace(p, take_profit=99), feed, W, 'test', None, None).status == 'crossed'
    assert _score_one(replace(p, stop_loss=100, take_profit=102), feed, W, 'test', None, None).status == 'unscorable'
    assert _score_one(replace(p, decided_at=T-W), feed, W, 'test', None, None).status == 'no_bar'


def test_gap_and_deadline_close_at_open():
    t = datetime(2026, 1, 7, 21, 45, tzinfo=timezone.utc)
    p = Proposal('USDJPY', t, 'long', 'market', 90, 110, 100)
    feed = make_feed([bar(t), bar(t+timedelta(minutes=10), o=101, h=120, l=80)])
    assert _score_one(p, feed, W, 'test', None, None).r == pytest.approx(.1)


def test_closed_market_and_unfinished():
    t = datetime(2026, 1, 10, 12, tzinfo=timezone.utc)
    p = Proposal('USDJPY', t, 'long', 'market', 90, 110, 100)
    assert _score_one(p, make_feed([bar(t)]), W, 'test', None, None).status == 'no_bar'
    from dataclasses import replace
    p = replace(p, decided_at=T)
    assert _score_one(p, make_feed([bar(T), bar(T+W)]), W, 'test', None, None).status == 'unscorable'


def test_width_group_boundary():
    from agentic_fx.backtest.excess import _width_groups
    p = Proposal('USDJPY', T, 'long', 'market', 98, 102, 100)
    assert len(_width_groups([(p, float(i), 2., 0.) for i in range(5)])) == 5
    groups = _width_groups([(p, float(i), 2., 0.) for i in range(6)])
    assert len(groups) == 5
    assert groups[-1][0] == (4.5, 2.)


def test_limit_and_too_few():
    from agentic_fx.backtest.excess import measure_excess
    from agentic_fx.backtest.dataset import HistoryDataset
    from tests.backtest.factories import SETTINGS
    import sqlite3
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE ohlcv_history (symbol, interval, bar_time, open, high, low, close, volume, source, spread)')
    kwargs = dict(history_conn=conn, settings=SETTINGS, dataset=HistoryDataset('mt5', '5m'),
                  pairs=['USDJPY'], eval_timeframe='1h', start=T, end=T+timedelta(days=1), content_hash='x')
    p = Proposal('USDJPY', T, 'long', 'limit', 98, 102, 100)
    assert measure_excess([p], **kwargs)['reason'] == 'limit_not_scorable'
    assert measure_excess([], **kwargs)['reason'] == 'too_few_scored'


def test_measure_real_history_and_repeatable_interval():
    import sqlite3
    from agentic_fx.backtest.dataset import HistoryDataset
    from agentic_fx.backtest.excess import measure_excess
    from tests.backtest.factories import SETTINGS
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE ohlcv_history (symbol, interval, bar_time, open, high, low, close, volume, source, spread)')
    start = datetime(2026, 1, 5, tzinfo=timezone.utc)
    end = start + timedelta(days=4)
    conn.executemany('INSERT INTO ohlcv_history VALUES (?,?,?,?,?,?,?,?,?,?)', [
        ('USDJPY', '5m', (start+i*W).isoformat(), 100, 103, 97, 100, 1, 'mt5', 0.)
        for i in range(4*24*12)])
    ps = [Proposal('USDJPY', start+timedelta(hours=i+1), 'long', 'market', 98, 102, 100)
          for i in range(30)]
    kwargs = dict(history_conn=conn, settings=SETTINGS, dataset=HistoryDataset('mt5', '5m'),
                  pairs=['USDJPY'], eval_timeframe='1h', start=start, end=end, content_hash='same')
    assert measure_excess(ps[:29], **kwargs)['reason'] == 'too_few_scored'
    a = measure_excess(ps, **kwargs)
    b = measure_excess(ps, **kwargs)
    assert a['reason'] is None
    assert a['scored'] == 30
    assert a['value'] == pytest.approx(0)
    assert a['interval'] == b['interval'] == pytest.approx([0, 0])


def test_real_replay_r_for_nonoverlapping_trades(tmp_path):
    from agentic_fx.backtest.dataset import HistoryDataset
    from agentic_fx.backtest.replay import BarFeed
    from agentic_fx.backtest.runner import run_replay
    from agentic_fx.datafeed.price_provider import _SPECS
    from agentic_fx.store import ohlcv
    from tests.backtest.factories import SETTINGS, WED, _conn, _row_at
    hist = _conn(tmp_path)
    rows = []
    for i in range(180):
        low = 148.1 if i in (62, 122) else 148.4
        rows.append(_row_at(WED + timedelta(minutes=i), o=148.5, h=148.6, l=low, c=148.5))
    ohlcv.import_history_bars(hist, rows, source='dukascopy')
    dataset = HistoryDataset('dukascopy', '1m')
    def source(b):
        return {'action': 'open', 'pair': 'USDJPY', 'direction': 'long',
                'entry_type': 'market', 'horizon': 'day', 'stop_loss': 148.3,
                'take_profit': 149., 'reasoning': 'test'}
    end = WED + timedelta(hours=3)
    replay = run_replay(SETTINGS, symbol='USDJPY', dataset=dataset, start=WED, end=end,
                        intent_source=source, eval_timeframe='1h', history_conn=hist)
    closed = [o for o in replay.orders if o['status'] == 'closed']
    assert len(closed) == 2
    feed = BarFeed(hist, 'USDJPY', dataset=dataset, start=WED, end=end)
    for i, order in enumerate(closed):
        p = Proposal('USDJPY', WED+timedelta(hours=i+1), 'long', 'market', 148.3, 149., 148.5)
        score = _score_one(p, feed, dataset.width, dataset.source,
                           SETTINGS.risk.pair_rules['USDJPY'], _SPECS['USDJPY'])
        entry = order['avg_fill_price']
        expected = (order['close_price'] - entry) / abs(entry - order['stop_loss'])
        assert score.r == pytest.approx(expected)


def test_unscorable_five_percent_boundary(monkeypatch):
    import agentic_fx.backtest.excess as excess
    from agentic_fx.backtest.dataset import HistoryDataset
    from tests.backtest.factories import SETTINGS
    start = datetime(2026, 1, 5, tzinfo=timezone.utc)
    bars = [bar(start + timedelta(hours=i)) for i in range(48)]
    monkeypatch.setattr(excess, 'BarFeed', lambda *a, **k: SimpleNamespace(_ordered=bars))
    monkeypatch.setattr(excess, '_score_one', lambda p, *a: excess._Result(None, 'unscorable')
                        if p.stop_loss == 3 else excess._Result(1., 'scored'))
    kwargs = dict(history_conn=None, settings=SETTINGS, dataset=HistoryDataset('mt5', '5m'),
                  pairs=['USDJPY'], eval_timeframe='1h', start=start,
                  end=start+timedelta(days=2), content_hash='x')
    good = Proposal('USDJPY', start+timedelta(hours=1), 'long', 'market', 98, 102, 100)
    bad = Proposal('USDJPY', start+timedelta(hours=1), 'long', 'market', 3, 102, 100)
    assert excess.measure_excess([good]*38+[bad]*2, **kwargs)['reason'] is None
    assert excess.measure_excess([good]*37+[bad]*3, **kwargs)['reason'] == 'too_many_unscorable'


@pytest.mark.parametrize('empty,has_interval', [(200, True), (201, False)])
def test_bootstrap_empty_week_boundary(monkeypatch, empty, has_interval):
    import agentic_fx.backtest.excess as excess
    from agentic_fx.backtest.dataset import HistoryDataset
    from tests.backtest.factories import SETTINGS
    start = datetime(2026, 1, 4, 22, tzinfo=timezone.utc)
    bars = [bar(start + timedelta(hours=i)) for i in range(14*24)]
    monkeypatch.setattr(excess, 'BarFeed', lambda *a, **k: SimpleNamespace(_ordered=bars))
    monkeypatch.setattr(excess, '_score_one', lambda p, *a: excess._Result(1., 'scored'))
    class Draws:
        def __init__(self, seed): self.i = 0
        def choices(self, population, k):
            assert k == 2
            self.i += 1
            return [1]*k if self.i <= empty else [0]*k
    monkeypatch.setattr(excess.random, 'Random', Draws)
    p = Proposal('USDJPY', start+timedelta(hours=1), 'long', 'market', 98, 102, 100)
    result = excess.measure_excess([p]*30, history_conn=None, settings=SETTINGS,
        dataset=HistoryDataset('mt5', '5m'), pairs=['USDJPY'], eval_timeframe='1h',
        start=start, end=start+timedelta(days=14), content_hash='x')
    assert (result['interval'] is not None) == has_interval


def test_gap_slippage_and_spread_crossing():
    p = Proposal('USDJPY', T, 'short', 'market', 102, 98, 100)
    feed = make_feed([bar(T), bar(T+W, o=103, h=104, l=102, c=103)])
    assert _score_one(p, feed, W, 'test', None, None).r == pytest.approx(-1.5)
    wide = Bar('USDJPY', '5m', T, 100, 100, 100, 100, 1, spread=5)
    assert _score_one(p, make_feed([wide, bar(T+W)]), W, 'test', None, None).status == 'crossed'


def test_timeout_is_reported():
    import sqlite3
    from agentic_fx.backtest.dataset import HistoryDataset
    from agentic_fx.backtest.excess import measure_excess
    from tests.backtest.factories import SETTINGS
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE ohlcv_history (symbol, interval, bar_time, open, high, low, close, volume, source, spread)')
    ticks = iter([0., 61.])
    result = measure_excess([], history_conn=conn, settings=SETTINGS,
        dataset=HistoryDataset('mt5', '5m'), pairs=['USDJPY'], eval_timeframe='1h',
        start=T, end=T+timedelta(days=1), content_hash='x', clock=lambda: next(ticks))
    assert result['reason'] == 'timeout' and result['value'] is None


def test_history_end_does_not_use_incomplete_bar():
    import sqlite3
    from agentic_fx.backtest.dataset import HistoryDataset
    from agentic_fx.backtest.excess import measure_excess
    from tests.backtest.factories import SETTINGS
    conn = sqlite3.connect(':memory:'); conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE ohlcv_history (symbol, interval, bar_time, open, high, low, close, volume, source, spread)')
    conn.executemany('INSERT INTO ohlcv_history VALUES (?,?,?,?,?,?,?,?,?,?)', [
        ('USDJPY', '5m', t.isoformat(), 100, h, l, 100, 1, 'mt5', 0)
        for t, h, l in [(T, 100, 100), (T+W, 100, 100), (T+2*W, 103, 97)]])
    p = Proposal('USDJPY', T, 'long', 'market', 98, 102, 100)
    result = measure_excess([p]*30, history_conn=conn, settings=SETTINGS,
        dataset=HistoryDataset('mt5', '5m'), pairs=['USDJPY'], eval_timeframe='5m',
        start=T, end=T+2*W, content_hash='x')
    assert result['scored'] == 0


@pytest.mark.parametrize('bad,reason', [(2, None), (3, 'too_many_unscorable')])
def test_baseline_unscorable_five_percent_boundary(monkeypatch, bad, reason):
    import agentic_fx.backtest.excess as excess
    from agentic_fx.backtest.dataset import HistoryDataset
    from tests.backtest.factories import SETTINGS
    start = datetime(2026, 1, 5, tzinfo=timezone.utc)
    bars = [bar(start + timedelta(hours=i)) for i in range(41)]
    monkeypatch.setattr(excess, 'BarFeed', lambda *a, **k: SimpleNamespace(_ordered=bars))
    def score(p, *args):
        if p.signal_close == 100 and p.decided_at <= start + timedelta(hours=bad):
            return excess._Result(None, 'unscorable')
        return excess._Result(1., 'scored')
    monkeypatch.setattr(excess, '_score_one', score)
    monkeypatch.setattr(excess._ArrayFeed, 'score', lambda self, ps, **kw: [score(p) for p in ps])
    p = Proposal('USDJPY', start+timedelta(hours=1), 'long', 'market', 88, 92, 90)
    result = excess.measure_excess([p]*30, history_conn=None, settings=SETTINGS,
        dataset=HistoryDataset('mt5', '5m'), pairs=['USDJPY'], eval_timeframe='1h',
        start=start, end=start+timedelta(hours=41), content_hash='x')
    assert result['baseline_unscorable_share'] == pytest.approx(bad/40)
    assert result['reason'] == reason


def test_ny_week_boundary_tracks_dst():
    from agentic_fx.backtest.excess import _week
    for year, month, day, hour in [(2026, 3, 1, 22), (2026, 3, 8, 21),
                                   (2026, 11, 1, 22)]:
        boundary = datetime(year, month, day, hour, tzinfo=timezone.utc)
        assert _week(boundary) == _week(boundary + timedelta(days=1))
        assert _week(boundary - timedelta(minutes=1)) != _week(boundary)


def test_deadline_straddling_bar_is_ignored():
    width = timedelta(minutes=30)       # 期限 21:45 をまたぐ足ができる幅
    t = datetime(2026, 1, 7, 21, 0, tzinfo=timezone.utc)
    bars = [bar(t), bar(t+width, h=120, l=80), bar(t+2*width, o=101)]
    feed = SimpleNamespace(_ordered=bars, latest_completed=lambda at: bars[0])
    p = Proposal('USDJPY', t, 'long', 'market', 90, 110, 100)
    assert _score_one(p, feed, width, 'test', None, None).r == pytest.approx(.1)


def test_baseline_start_limits_the_baseline_but_not_the_candidates(monkeypatch):
    import agentic_fx.backtest.excess as excess
    from agentic_fx.backtest.dataset import HistoryDataset
    from tests.backtest.factories import SETTINGS
    start = datetime(2026, 1, 5, tzinfo=timezone.utc)
    since = start + timedelta(days=7)          # 候補より後の週から基準を数える
    bars = [bar(start + timedelta(hours=i)) for i in range(24 * 12)]
    monkeypatch.setattr(excess, 'BarFeed', lambda *a, **k: SimpleNamespace(_ordered=bars))
    monkeypatch.setattr(excess, '_score_one', lambda *a: excess._Result(1., 'scored'))
    seen = []

    def score(self, proposals, **kw):
        seen.extend(p.decided_at for p in proposals)
        return [excess._Result(0., 'scored') for _ in proposals]
    monkeypatch.setattr(excess._ArrayFeed, 'score', score)
    p = Proposal('USDJPY', start + timedelta(hours=1), 'long', 'market', 88, 92, 90)
    result = excess.measure_excess([p]*30, history_conn=None, settings=SETTINGS,
        dataset=HistoryDataset('mt5', '5m'), pairs=['USDJPY'], eval_timeframe='1h',
        start=start, baseline_start=since, end=start + timedelta(days=12), content_hash='x')
    assert result['scored'] == 30 and result['value'] == pytest.approx(1.0)
    assert min(seen) == since + timedelta(hours=1)


def _loaded(prices, start):
    import sqlite3
    conn = sqlite3.connect(':memory:'); conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE ohlcv_history (symbol, interval, bar_time, open, high, low, close, volume, source, spread)')
    conn.executemany('INSERT INTO ohlcv_history VALUES (?,?,?,?,?,?,?,?,?,?)', [
        ('USDJPY', '5m', (start+i*W).isoformat(), p, p+.1, p-.1, p, 1, 'mt5', 0.)
        for i, p in enumerate(prices)])
    return conn


def test_the_bars_skipped_by_a_restarted_replay_are_left_out_of_the_baseline():
    """毎足買う戦略は、再生の切れ目をまたいでも選んでいないので上乗せが 0 になる。"""
    from agentic_fx.backtest.dataset import HistoryDataset
    from agentic_fx.backtest.excess import measure_excess
    from tests.backtest.factories import SETTINGS
    start = datetime(2026, 1, 5, tzinfo=timezone.utc)
    end = start + timedelta(days=3)
    restart = datetime(2026, 1, 6, 12, 30, tzinfo=timezone.utc)
    skipped = datetime(2026, 1, 6, 13, tzinfo=timezone.utc)
    # 切れ目で評価されない 13:00 の直後だけ急に下がる
    drop = (skipped + W - start) // W
    conn = _loaded([100. if i <= drop else 97. for i in range(3*24*12)], start)
    times = [start + timedelta(hours=i) for i in range(1, 72)]
    ps = [Proposal('USDJPY', t, 'long', 'market', (100. if t <= skipped else 97.) - 2,
                   (100. if t <= skipped else 97.) + 2, 100. if t <= skipped else 97.)
          for t in times if t != skipped and t + W < end]
    kwargs = dict(history_conn=conn, settings=SETTINGS, dataset=HistoryDataset('mt5', '5m'),
                  pairs=['USDJPY'], eval_timeframe='1h', start=start, end=end, content_hash='x')
    assert measure_excess(ps, **kwargs)['value'] > 0
    assert measure_excess(ps, replay_restarts=[restart], **kwargs)['value'] == pytest.approx(0)


def test_the_baseline_stops_when_the_time_is_up(monkeypatch):
    import agentic_fx.backtest.excess as excess
    from agentic_fx.backtest.dataset import HistoryDataset
    from tests.backtest.factories import SETTINGS
    start = datetime(2026, 1, 5, tzinfo=timezone.utc)
    conn = _loaded([100.] * (4*24*12), start)
    ps = [Proposal('USDJPY', start+timedelta(hours=i+1), 'long', 'market', 98 - i % 3, 102, 100)
          for i in range(30)]
    now, chunks, real = [0.], [], excess._ArrayFeed._chunk

    def chunk(self, proposals, check):
        chunks.append(1)
        now[0] = 61.
        real(self, proposals, check)
        chunks.append('finished')
    monkeypatch.setattr(excess._ArrayFeed, '_chunk', chunk)
    result = excess.measure_excess(
        ps, history_conn=conn, settings=SETTINGS, dataset=HistoryDataset('mt5', '5m'),
        pairs=['USDJPY'], eval_timeframe='1h', start=start, end=start+timedelta(days=4),
        content_hash='x', clock=lambda: now[0])
    assert result['reason'] == 'timeout' and result['value'] is None
    assert chunks == [1]


def test_scored_counts_by_side_survive_a_failed_measurement():
    from agentic_fx.backtest.dataset import HistoryDataset
    from agentic_fx.backtest.excess import measure_excess
    from tests.backtest.factories import SETTINGS
    start = datetime(2026, 1, 5, tzinfo=timezone.utc)
    ps = [Proposal('USDJPY', start+timedelta(hours=i+1), 'long', 'market', 98, 102, 100)
          for i in range(29)]
    result = measure_excess(
        ps, history_conn=_loaded([100.] * (4*24*12), start), settings=SETTINGS,
        dataset=HistoryDataset('mt5', '5m'), pairs=['USDJPY'], eval_timeframe='1h',
        start=start, end=start+timedelta(days=4), content_hash='x')
    assert result['reason'] == 'too_few_scored'
    assert result['by_direction']['long']['scored'] == result['scored'] == 29


def test_a_weekly_window_keeps_its_first_partial_bar_in_the_baseline():
    """窓は再生ではない。最初の足が途中から始まっても、その signal と同じ足を基準に残す。"""
    from agentic_fx.backtest.dataset import HistoryDataset
    from agentic_fx.backtest.excess import measure_excess
    from tests.backtest.factories import SETTINGS
    since = datetime(2026, 1, 9, 22, tzinfo=timezone.utc)       # 金曜の締め
    opened = datetime(2026, 1, 11, 22, tzinfo=timezone.utc)     # 日曜の開始
    first = datetime(2026, 1, 12, tzinfo=timezone.utc)
    end = opened + timedelta(days=5)
    jump = (first + W - opened) // W
    prices = [100. if i <= jump else 103. for i in range(5*24*12)]
    times = [first + timedelta(hours=4*i) for i in range(30)]
    ps = [Proposal('USDJPY', t, 'long', 'market', c - 2, c + 2, c)
          for t in times if t + W < end for c in [100. if t == first else 103.]]
    result = measure_excess(ps, history_conn=_loaded(prices, opened), settings=SETTINGS,
                            dataset=HistoryDataset('mt5', '5m'), pairs=['USDJPY'],
                            eval_timeframe='4h', start=since, baseline_start=since, end=end,
                            content_hash='x')
    assert result['reason'] is None
    assert result['by_direction']['long']['mean_r'] > 0
    assert result['value'] == pytest.approx(0)


def test_a_pair_start_later_than_its_first_bar_limits_that_pairs_baseline(monkeypatch):
    """換算の足がそろう前の時刻は、候補が再生しないので基準にも入れない。"""
    from agentic_fx.backtest.dataset import HistoryDataset
    import agentic_fx.backtest.excess as excess
    from tests.backtest.factories import SETTINGS
    start = datetime(2026, 1, 5, tzinfo=timezone.utc)
    conn = _loaded([100.] * (4*24*12), start)
    ps = [Proposal('USDJPY', start+timedelta(hours=i+1), 'long', 'market', 98, 102, 100)
          for i in range(30)]
    seen, real = [], excess._ArrayFeed.score

    def score(self, proposals, **kw):
        seen.extend(p.decided_at for p in proposals)
        return real(self, proposals, **kw)

    monkeypatch.setattr(excess._ArrayFeed, 'score', score)
    kwargs = dict(history_conn=conn, settings=SETTINGS, dataset=HistoryDataset('mt5', '5m'),
                  pairs=['USDJPY'], eval_timeframe='1h', start=start,
                  end=start+timedelta(days=4), content_hash='x')
    excess.measure_excess(ps, **kwargs)
    assert min(seen) == start + timedelta(hours=1)
    seen.clear()
    excess.measure_excess(ps, **kwargs, pair_starts={'USDJPY': start + timedelta(hours=10)})
    assert min(seen) == start + timedelta(hours=11)
