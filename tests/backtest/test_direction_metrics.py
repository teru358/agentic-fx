from agentic_fx.backtest.metrics import compute_direction_metrics, compute_metrics
from tests.backtest.test_metrics import _closed_row, _result_with_closed


def test_direction_metrics_match_closed_totals_and_thresholds():
    result = _result_with_closed([])
    result.orders = [dict(_closed_row(100), direction='long') for _ in range(29)] + [
        dict(_closed_row(-50), direction='short') for _ in range(30)] + [
        {'status': 'open', 'direction': 'long'}, {'status': 'pending', 'direction': 'short'}]
    out = compute_direction_metrics(result)
    total = compute_metrics(result)
    assert set(out) == {'long', 'short'}
    assert all(set(v) == {'trades', 'pf', 'win_rate', 'avg_r', 'total_pnl', 'evaluable'} for v in out.values())
    assert out['long']['trades'] == 29 and not out['long']['evaluable']
    assert out['long']['pf'] is None and out['long']['win_rate'] == 1
    assert out['short']['trades'] == 30 and out['short']['evaluable']
    assert out['short']['pf'] == 0 and out['short']['win_rate'] == 0
    assert sum(v['trades'] for v in out.values()) == total['trades']
    assert sum(v['total_pnl'] for v in out.values()) == total['total_pnl']
    assert out['long']['total_pnl'] == 2900 and out['short']['total_pnl'] == -1500


def test_empty_direction():
    result = _result_with_closed([])
    result.orders = [dict(_closed_row(10), direction='long')]
    assert compute_direction_metrics(result)['short'] == {
        'trades': 0, 'pf': None, 'win_rate': None, 'avg_r': None,
        'total_pnl': 0.0, 'evaluable': False}
