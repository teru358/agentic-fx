import json
import math

import pytest

from agentic_fx.plugin.design_measurement import measure_design, design_json


def proposal(close=100.0, width=1.0, reward=2.0, entry_type='market'):
    return {'signal_close': close, 'stop_loss': close - width,
            'take_profit': None if reward is None else close + width * reward,
            'entry_type': entry_type}


@pytest.mark.parametrize('close,width', [(150, .1), (1.1, .001), (2000, 1)])
def test_constant_width_across_price_scales(close, width):
    result = measure_design([proposal(close, width) for _ in range(10)], ('long',))
    assert result == {'v': 1, 'directions': ['long'], 'stop_width': 'constant', 'reward_ratio': 2.0}


def test_width_boundary_and_variable_width():
    assert measure_design([proposal(width=1)] * 9 + [proposal(width=1.05)], None)['stop_width'] == 'constant'
    assert measure_design([proposal(width=1)] * 9 + [proposal(width=1.051)], None)['stop_width'] == 'varies'


def test_insufficient_limit_missing_profit_and_invalid_width():
    assert measure_design([proposal()] * 9, None)['stop_width'] is None
    assert measure_design([proposal()] * 9 + [proposal(entry_type='limit')], None)['reward_ratio'] is None
    result = measure_design([proposal()] * 9 + [proposal(reward=None)], ('short',))
    assert result['stop_width'] == 'constant' and result['reward_ratio'] == 'none'
    for width in (0, math.inf, math.nan):
        result = measure_design([proposal(width=width)] * 10, None)
        assert result['stop_width'] is None and result['reward_ratio'] is None


def test_serialization_rejects_invalid_or_extra_values():
    empty = {'v': 1, 'directions': None, 'stop_width': None, 'reward_ratio': None}
    for value in ({**empty, 'extra': 'secret'}, {**empty, 'reward_ratio': 1e100},
                  {**empty, 'reward_ratio': math.nan}, {'v': 2}):
        assert json.loads(design_json(value)) == empty


def test_old_database_gains_nullable_column(tmp_path):
    from agentic_fx.store import db

    conn = db.connect(tmp_path / 'old.db')
    db.init_db(conn)
    from agentic_fx.store.backtest_runs import save_harness_run
    from tests.loops.test_improve_loop_rpc_handlers import _SAVE_KWARGS
    save_harness_run(conn, **_SAVE_KWARGS)
    conn.execute('ALTER TABLE backtest_runs DROP COLUMN design_json')
    conn.commit()
    db.init_db(conn)
    assert 'design_json' in {row[1] for row in conn.execute('PRAGMA table_info(backtest_runs)')}
    assert conn.execute('SELECT design_json FROM backtest_runs').fetchone()[0] is None
    conn.close()


def test_reward_unknown_and_no_take_profit_are_distinct():
    assert measure_design([proposal()] * 3, None)['reward_ratio'] is None
    assert measure_design([proposal(entry_type='limit')] * 12, None)['reward_ratio'] is None
    missing = measure_design([proposal(reward=None)] * 12, None)
    assert missing['reward_ratio'] == 'none'
    assert json.loads(design_json(missing)) == missing
    assert measure_design([proposal(reward=0)] * 12, None)['reward_ratio'] is None
