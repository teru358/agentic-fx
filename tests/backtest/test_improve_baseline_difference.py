import json

import pytest

from agentic_fx.backtest import excess
from agentic_fx.plugin.design_measurement import design_json


def test_measure_accepts_cancellation_before_reading():
    with pytest.raises(excess.MeasureAbandoned):
        excess.measure_excess([], history_conn=None, settings=None, dataset=None,
                              pairs=[], eval_timeframe='1h', start=None, end=None,
                              content_hash='', should_stop=lambda: True)


def test_design_base_validation_preserves_other_fields():
    old = {'v': 1, 'directions': ['long'], 'stop_width': 'constant', 'reward_ratio': 1.5}
    assert json.loads(design_json(old)) == old
    assert json.loads(design_json({**old, 'base': 'above'})) == {**old, 'base': 'above'}
    assert json.loads(design_json({**old, 'base': 'bad'})) == {**old, 'base': 'unknown'}


def test_in_sample_labels_and_failure(monkeypatch):
    from types import SimpleNamespace
    from agentic_fx.plugin import strategy_gate

    monkeypatch.setattr(strategy_gate.holdout, 'evaluation_start', lambda *a: 1)
    monkeypatch.setattr(strategy_gate.holdout, '_normalize_now', lambda *a: 2)
    monkeypatch.setattr(strategy_gate.holdout, 'in_sample_until', lambda *a, **kw: 3)
    dataset = SimpleNamespace(base_interval='1h')
    settings = SimpleNamespace(account_currency='USD', backtest=SimpleNamespace(holdout_months=3))
    def call():
        return strategy_gate.measure_in_sample_excess([], history_conn=None, settings=settings,
            dataset=dataset, pair='EURUSD', eval_timeframe='1h', eval_now=None, content_hash='x')
    def result(long, short):
        return {'reason': None, 'by_direction': {'long': long, 'short': short}}
    monkeypatch.setattr(excess, 'measure_excess', lambda *a, **kw: result(
        {'scored': 10, 'value': 0.1}, {'scored': 10, 'value': 0}))
    assert call() == {'long': 'above', 'short': 'below', 'reason': None}
    monkeypatch.setattr(excess, 'measure_excess', lambda *a, **kw: result(
        {'scored': 9, 'value': 1}, {'scored': 0, 'value': None}))
    assert call() == {'long': 'unknown', 'short': 'unknown', 'reason': None}
    monkeypatch.setattr(excess, 'measure_excess', lambda *a, **kw: {'reason': 'timeout'})
    assert call() == {'long': 'unknown', 'short': 'unknown', 'reason': 'timeout'}
    def fail(*args, **kwargs):
        raise ValueError()
    monkeypatch.setattr(excess, 'measure_excess', fail)
    assert call() == {'long': 'unknown', 'short': 'unknown', 'reason': 'measure_failed'}


def test_history_after_boundary_does_not_change_measurement():
    import sqlite3
    from datetime import datetime, timedelta, timezone
    from agentic_fx.backtest.dataset import HistoryDataset
    from tests.backtest.factories import SETTINGS
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE ohlcv_history (symbol, interval, bar_time, open, high, low, close, volume, source, spread)')
    start = datetime(2026, 1, 5, tzinfo=timezone.utc)
    width = timedelta(minutes=5)
    end = start + timedelta(days=4)
    conn.executemany('INSERT INTO ohlcv_history VALUES (?,?,?,?,?,?,?,?,?,?)', [
        ('USDJPY', '5m', (start + i * width).isoformat(), 100, 103, 97, 100, 1, 'mt5', 0.)
        for i in range(5 * 24 * 12)])
    proposals = [excess.Proposal('USDJPY', start + timedelta(hours=i + 1), 'long', 'market', 98, 102, 100) for i in range(30)]
    kwargs = dict(history_conn=conn, settings=SETTINGS, dataset=HistoryDataset('mt5', '5m'),
                  pairs=['USDJPY'], eval_timeframe='1h', start=start, end=end, content_hash='same')
    before = excess.measure_excess(proposals, **kwargs)
    assert before['reason'] is None
    assert before == excess.measure_excess(proposals, **kwargs, max_seconds=60, should_stop=None)
    conn.execute('UPDATE ohlcv_history SET open=900, high=1000, low=800, close=900 WHERE bar_time >= ?', (end.isoformat(),))
    assert excess.measure_excess(proposals, **kwargs) == before


@pytest.mark.parametrize('selected,other,expected', [
    ((103, 99), (103, 97), 'above'),
    ((103, 97), (103, 99), 'below'),
    ((103, 97), (103, 97), 'below'),
])
def test_labels_from_handmade_bars(monkeypatch, selected, other, expected):
    import sqlite3
    from dataclasses import asdict
    from datetime import datetime, timedelta, timezone
    from agentic_fx.backtest.dataset import HistoryDataset
    from agentic_fx.plugin import strategy_gate
    from tests.backtest.factories import SETTINGS
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE ohlcv_history (symbol, interval, bar_time, open, high, low, close, volume, source, spread)')
    start = datetime(2026, 1, 5, tzinfo=timezone.utc)
    width = timedelta(minutes=5)
    end = start + timedelta(days=4)
    times = [start + timedelta(hours=i + 1) for i in range(30)]
    selected_bars = {t + width for t in times}
    rows = []
    for i in range(4 * 24 * 12):
        at = start + i * width
        high, low = selected if at in selected_bars else other
        rows.append(('USDJPY', '5m', at.isoformat(), 100, high, low, 100, 1, 'mt5', 0.))
    conn.executemany('INSERT INTO ohlcv_history VALUES (?,?,?,?,?,?,?,?,?,?)', rows)
    monkeypatch.setattr(strategy_gate.holdout, 'evaluation_start', lambda *a: start)
    monkeypatch.setattr(strategy_gate.holdout, '_normalize_now', lambda *a: end)
    monkeypatch.setattr(strategy_gate.holdout, 'in_sample_until', lambda *a, **kw: end)
    proposals = [asdict(excess.Proposal('USDJPY', t, 'long', 'market', 98, 102, 100)) for t in times]
    result = strategy_gate.measure_in_sample_excess(proposals, history_conn=conn, settings=SETTINGS,
        dataset=HistoryDataset('mt5', '5m'), pair='USDJPY', eval_timeframe='1h', eval_now=end, content_hash='x')
    assert result == {'long': expected, 'short': 'unknown', 'reason': None}


def test_label_uses_the_real_boundary_and_ignores_later_bars():
    import sqlite3
    from dataclasses import asdict
    from datetime import datetime, timedelta, timezone
    from agentic_fx.backtest import holdout
    from agentic_fx.backtest.dataset import HistoryDataset
    from agentic_fx.plugin import strategy_gate
    from tests.backtest.factories import SETTINGS
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE ohlcv_history (symbol, interval, bar_time, open, high, low, close, volume, source, spread)')
    width = timedelta(minutes=5)
    now = datetime(2026, 6, 10, 0, 3, tzinfo=timezone.utc)
    end = holdout.in_sample_until(now, SETTINGS.backtest.holdout_months, base_interval='5m')
    start = end - timedelta(days=5)
    times = [start + timedelta(hours=i + 1) for i in range(30)]
    good = {t + width for t in times}
    rows, at = [], start
    while at < now - width:
        high, low = (103, 99) if at in good else (103, 97)
        rows.append(('USDJPY', '5m', at.isoformat(), 100, high, low, 100, 1, 'mt5', 0.))
        at += width
    conn.executemany('INSERT INTO ohlcv_history VALUES (?,?,?,?,?,?,?,?,?,?)', rows)
    proposals = [asdict(excess.Proposal('USDJPY', t, 'long', 'market', 98, 102, 100)) for t in times]

    def call():
        return strategy_gate.measure_in_sample_excess(
            proposals, history_conn=conn, settings=SETTINGS, dataset=HistoryDataset('mt5', '5m'),
            pair='USDJPY', eval_timeframe='1h', eval_now=now, content_hash='x')
    assert call() == {'long': 'above', 'short': 'unknown', 'reason': None}
    # 境界の後だけ、選ばず買えば必ず利確に届く足にする。読んでいれば基準が候補を上回るか並ぶ
    conn.execute('UPDATE ohlcv_history SET open=100, high=110, low=99.5, close=100 WHERE bar_time >= ?',
                 (end.isoformat(),))
    seen = []
    conn.set_trace_callback(seen.append)
    assert call() == {'long': 'above', 'short': 'unknown', 'reason': None}
    conn.set_trace_callback(None)
    last = (end - width).isoformat()
    assert any(last in q for q in seen)
    assert not any(q for q in seen if 'bar_time<=' in q and last not in q)


@pytest.mark.parametrize('long,short,declared,expected', [
    ('above', 'above', ('long', 'short'), 'above'),
    ('above', 'below', ('long', 'short'), 'below'),
    ('below', 'unknown', ('long', 'short'), 'below'),
    ('above', 'unknown', ('long', 'short'), 'unknown'),
    ('above', 'below', ('long',), 'above'),
    ('above', 'below', ('short',), 'below'),
    ('above', 'above', None, 'unknown'),
    ('above', 'above', (), 'unknown'),
])
def test_base_word(long, short, declared, expected):
    from agentic_fx.plugin.design_measurement import base_word
    assert base_word({'long': long, 'short': short, 'reason': None}, declared) == expected


def _measure_env():
    """手作りの履歴と、そこから語を測る関数。"""
    import sqlite3
    from dataclasses import asdict
    from datetime import datetime, timedelta, timezone
    from agentic_fx.backtest import holdout
    from agentic_fx.backtest.dataset import HistoryDataset
    from agentic_fx.plugin import strategy_gate
    from tests.backtest.factories import SETTINGS
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE ohlcv_history (symbol, interval, bar_time, open, high, low, close, volume, source, spread)')
    now = datetime(2026, 6, 10, tzinfo=timezone.utc)
    end = holdout.in_sample_until(now, SETTINGS.backtest.holdout_months, base_interval='5m')
    start = end - timedelta(days=5)
    conn.executemany('INSERT INTO ohlcv_history VALUES (?,?,?,?,?,?,?,?,?,?)', [
        ('USDJPY', '5m', (start + timedelta(minutes=5 * i)).isoformat(), 100, 103, 97, 100, 1, 'mt5', 0.)
        for i in range(5 * 24 * 12)])
    proposals = [asdict(excess.Proposal('USDJPY', start + timedelta(hours=i + 1), 'long', 'market', 98, 102, 100))
                 for i in range(30)]

    def call(**kw):
        return strategy_gate.measure_in_sample_excess(
            proposals, history_conn=conn, settings=SETTINGS, dataset=HistoryDataset('mt5', '5m'),
            pair='USDJPY', eval_timeframe='1h', eval_now=now, content_hash='x', **kw)
    return call


def test_abandoned_while_scanning_the_bars_stops(monkeypatch):
    call = _measure_env()
    scanning, scanned = [], []
    original = excess._ArrayFeed.score

    def score(self, proposals, *, check=lambda: None):
        scanning.append(1)
        result = original(self, proposals, check=check)
        scanned.append(1)
        return result
    monkeypatch.setattr(excess._ArrayFeed, 'score', score)
    with pytest.raises(excess.MeasureAbandoned):
        call(should_stop=lambda: bool(scanning))
    assert scanning == [1] and scanned == []


def test_measurement_uses_its_own_short_limit(monkeypatch):
    call = _measure_env()
    original = excess.measure_excess
    ticks = iter([0.0])

    def late(*a, **kw):
        assert kw['max_seconds'] == 10
        return original(*a, **kw, clock=lambda: next(ticks, 10.5))
    monkeypatch.setattr(excess, 'measure_excess', late)
    assert call() == {'long': 'unknown', 'short': 'unknown', 'reason': 'timeout'}
