import json
from datetime import timedelta

from agentic_fx.backtest import holdout
from agentic_fx.backtest.runner import BacktestResult
from agentic_fx.commands import Commands
from agentic_fx.store import backtest_runs
from tests.backtest.factories import SETTINGS, WED, DATASET_1M, _conn, _row_at
from agentic_fx.store import ohlcv

SPREAD = {'spread_fallback_bars': 2, 'spread_configured_bars': 1, 'spread_observed_bars': 3,
          'spread_fallback_runs': 1, 'spread_configured_pips': 1.0,
          'spread_fallback_first_at': '2025-01-02T00:00:00+00:00',
          'spread_fallback_last_at': '2025-01-02T00:01:00+00:00'}


def test_spread_coverage_is_saved_and_shown_but_times_do_not_reach_improvement(tmp_path, monkeypatch):
    conn = _conn(tmp_path)
    ohlcv.import_history_bars(conn, [_row_at(WED - timedelta(days=300), o=148, h=149, l=147, c=148)], source='dukascopy')
    monkeypatch.setattr(holdout, 'core_commit', lambda: 'test')

    def replay(settings, **kw):
        return BacktestResult([], [(WED.isoformat(), 1e6)], kw['start'], kw['end'],
                              'dukascopy', True, spread_metrics=dict(SPREAD), account_currency="JPY")

    monkeypatch.setattr(holdout, 'run_replay', replay)
    public = holdout.run_in_sample(SETTINGS, history_conn=conn, symbol='USDJPY', dataset=DATASET_1M,
                                  intent_source=lambda _: None, eval_timeframe='1h', plugin_ref='x',
                                  content_hash='x', kind='strategy', now=WED)
    stored = json.loads(conn.execute('SELECT metrics_json FROM backtest_runs').fetchone()[0])
    for key, value in SPREAD.items():
        assert stored[key] == value
    assert not any(key.endswith('_at') for key in public)
    assert public['spread_fallback_bars'] == 2
    seen_by_agent = backtest_runs.in_sample_view(conn)[0]['metrics']
    assert not any(key.startswith('spread_') for key in seen_by_agent)
    assert seen_by_agent['fallback_spread_used'] is True
    payload = backtest_runs.metrics_for_display({'USDJPY': public},
               [{'scope': 'in_sample', 'pair': 'USDJPY', 'metrics': stored},
                {'scope': 'in_sample', 'pair': 'USDJPY', 'variant': 'no_strategy', 'metrics': {}}],
               scope='in_sample')
    assert payload['USDJPY']['spread_fallback_first_at'] == SPREAD['spread_fallback_first_at']
    line = Commands._metrics_lines('in_sample', payload)[0]
    assert 'spread 足3/設定1/代用2本 設定値1pips 代用1区間' in line
    assert SPREAD['spread_fallback_first_at'][:10] in line
    assert 'spread_fallback_first_at' not in public
    gated = holdout.run_holdout_gate(SETTINGS, history_conn=conn, symbol='USDJPY', dataset=DATASET_1M,
                                   intent_source=lambda _: None, eval_timeframe='1h', plugin_ref='x',
                                   content_hash='x', kind='strategy', now=WED)
    assert 'spread_fallback_first_at' not in gated


def test_approval_performance_projection_keeps_spread_coverage():
    from agentic_fx.ops.change import _performance
    raw = {'trades': 3, 'pf': 1.1, **SPREAD}
    projected = _performance(raw)[0]
    for key, value in SPREAD.items():
        assert projected[key] == value
