import json
from dataclasses import replace
from datetime import timedelta

import pytest

from agentic_fx.backtest.dataset import HistoryDataset
from agentic_fx.backtest.metrics import compute_metrics
from agentic_fx.backtest.replay import BarFeed, quote_from_bar
from agentic_fx.backtest.runner import run_replay
from agentic_fx.store import ohlcv
from tests.backtest.factories import SETTINGS, WED, _conn, _row_at

M = timedelta(minutes=1)


@pytest.mark.parametrize('source,bid,ask', [('mt5', 148.5, 148.54),
                                         ('dukascopy', 148.48, 148.52)])
def test_replay_quote_uses_source_and_preserves_observed_spread(tmp_path, source, bid, ask):
    conn = _conn(tmp_path)
    ohlcv.import_history_bars(conn, [_row_at(WED, o=148.5, h=149, l=148, c=148.5, spread=.04)], source=source)
    feed = BarFeed(conn, 'USDJPY', dataset=HistoryDataset(source, '1m'), start=WED, end=WED + M)
    b = feed.bar_at(WED)
    assert b.spread == .04
    q = quote_from_bar(b, .04, source=source)
    assert q.bid == pytest.approx(bid)
    assert q.ask == pytest.approx(ask)
    assert q.observed_spread == .04


def test_spread_counts_cover_evaluation_once_including_no_trade_and_missing_bars(tmp_path):
    conn = _conn(tmp_path)
    values = [None, None, .004, .01, .01 + 5e-9, .04, None, .05, None]
    rows = [_row_at(WED + i * M, o=148.5, h=149, l=148, c=148.5, spread=s)
            for i, s in enumerate(values)]
    rows += [_row_at(WED - M, o=148.5, h=149, l=148, c=148.5, spread=None)]
    ohlcv.import_history_bars(conn, rows, source='mt5')
    end = WED + 8 * M
    result = run_replay(SETTINGS, symbol='USDJPY', dataset=HistoryDataset('mt5', '1m'),
                        start=WED, end=end, intent_source=lambda _: None,
                        eval_timeframe='1m', history_conn=conn)
    m = compute_metrics(result)
    assert m['spread_fallback_bars'] == 3
    assert m['spread_configured_bars'] == 3
    assert m['spread_observed_bars'] == 2
    assert m['spread_fallback_runs'] == 2
    assert m['spread_fallback_first_at'] == WED.isoformat()
    assert m['spread_fallback_last_at'] == (WED + 6 * M).isoformat()
    assert m['spread_configured_pips'] == 1.0
    assert m['fallback_spread_used'] is True
    assert m['replay_rules'] == 6
    assert result.orders == []


def test_fallback_runs_split_at_missing_grid_bars(tmp_path):
    conn = _conn(tmp_path)
    rows = [_row_at(WED + i * M, o=148.5, h=149, l=148, c=148.5, spread=None) for i in (0, 2)]
    ohlcv.import_history_bars(conn, rows, source='mt5')
    result = run_replay(SETTINGS, symbol='USDJPY', dataset=HistoryDataset('mt5', '1m'), start=WED,
                        end=WED + 3 * M, intent_source=lambda _: None, eval_timeframe='1m', history_conn=conn)
    m = compute_metrics(result)
    assert m['spread_fallback_bars'] == 2
    assert m['spread_fallback_runs'] == 2


@pytest.mark.parametrize('values,want', [([.03, .07], .03), ([.03, None], None)])
def test_replay_bucket_preserves_minimum_spread_and_missingness(tmp_path, values, want):
    from agentic_fx.backtest.runner import _aggregate_bucket
    conn = _conn(tmp_path)
    ohlcv.import_history_bars(conn, [_row_at(WED + i * M, o=148, h=149, l=147, c=148, spread=s)
                                  for i, s in enumerate(values)], source='mt5')
    feed = BarFeed(conn, 'USDJPY', dataset=HistoryDataset('mt5', '1m'), start=WED, end=WED + 2 * M)
    result = _aggregate_bucket(feed, 'USDJPY', '2m', WED, 2 * M)
    assert result.spread == want


def test_fallback_run_is_not_split_by_the_weekend(tmp_path):
    from agentic_fx.core import market_hours
    conn = _conn(tmp_path)
    close = market_hours.next_rollover(WED + timedelta(days=2))
    reopen = market_hours.next_expected_trading_time(close - M, M)
    assert reopen - close > timedelta(days=1)
    rows = [_row_at(ts, o=148.5, h=149, l=148, c=148.5, spread=None)
            for ts in (close - 2 * M, close - M, reopen, reopen + M)]
    ohlcv.import_history_bars(conn, rows, source='mt5')
    result = run_replay(SETTINGS, symbol='USDJPY', dataset=HistoryDataset('mt5', '1m'), start=close - 2 * M,
                        end=reopen + 2 * M, intent_source=lambda _: None, eval_timeframe='1h', history_conn=conn)
    m = compute_metrics(result)
    assert m['spread_fallback_bars'] == 4
    assert m['spread_fallback_runs'] == 1


def test_a_pair_without_a_rule_records_no_configured_spread(tmp_path):
    conn = _conn(tmp_path)
    ohlcv.import_history_bars(conn, [_row_at(WED, o=148.5, h=149, l=148, c=148.5)], source='mt5')
    settings = SETTINGS.model_copy(update={"risk": SETTINGS.risk.model_copy(update={"pair_rules": {}})})
    result = run_replay(settings, symbol='USDJPY', dataset=HistoryDataset('mt5', '1m'), start=WED,
                        end=WED + M, intent_source=lambda _: None, eval_timeframe='1m', history_conn=conn)
    assert compute_metrics(result)['spread_configured_pips'] is None
