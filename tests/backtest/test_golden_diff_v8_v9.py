import json
from pathlib import Path


def test_v9_removes_repeated_spread_cost_and_retains_gap_execution():
    root = Path(__file__).parent / 'golden'
    old = json.loads((root / 'golden-v8.json').read_text())
    new = json.loads((root / 'golden-v9.json').read_text())
    assert old['metrics']['replay_rules'] == 5
    assert new['metrics']['replay_rules'] == 6
    assert [o['close_price'] for o in new['orders']] == [148.3, 149., 99.995]
    assert [o['quantity'] for o in new['orders']] == [.11, .11, .11]
    assert [o['avg_fill_price'] for o in new['orders']] == [148.505] * 3
    assert new['orders'][2]['realized_pnl'] == old['orders'][2]['realized_pnl']
    assert new['metrics']['total_pnl'] - old['metrics']['total_pnl'] == 109.99999999988358
    assert new['metrics']['spread_configured_bars'] == 4320
    assert new['metrics']['spread_observed_bars'] == new['metrics']['spread_fallback_bars'] == 0
