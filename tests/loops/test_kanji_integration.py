import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agentic_fx.core.contracts import OrderStatus, Origin, TradeIntent
from agentic_fx.core.executor import intent_payload
from agentic_fx.runners.base import MissionResult
from agentic_fx.runners.fake_runner import FakeRunner
from agentic_fx.store import orders, reflections
from tests.loops.test_trade_loop import NOW, _loop
from tests.loops.test_trade_loop_signal import _add_signal
from tests.loops.test_reflection_cycle import _cycle, _closed_order


@pytest.mark.parametrize('action', ['open', 'hold', 'close', 'cancel'])
def test_scheduled_reasoning_and_original_output(tmp_path, action):
    payload = {'action': action, 'reasoning': '变动预期'}
    conn, loop, _, _ = _loop(tmp_path, [])
    if action == 'open':
        payload.update(pair='USDJPY', direction='long', entry_type='limit', horizon='day',
                       limit_price=148.2, expires_in='4h', stop_loss=147.8, take_profit=149.0)
    elif action in ('close', 'cancel'):
        oid = orders.insert(conn, pair='USDJPY', direction='long', entry_type='market',
                            horizon='day', status=OrderStatus.OPEN if action == 'close' else OrderStatus.PENDING_FILL,
                            now=NOW, quantity=0.1, remaining_quantity=0.0 if action == 'close' else 0.1,
                            requested_price=148.2, stop_loss=147.8, take_profit=149.0)
        payload['order_id'] = oid
        loop.executor.gather_close_snapshot = lambda row: object()
        loop.executor.close_from_snapshot = MagicMock(return_value={'result': 'closed', 'order_id': oid, 'reasons': []})
        loop.executor.cancel_intent = MagicMock(return_value={'result': 'cancelled', 'order_id': oid, 'reasons': []})
    original = dict(payload)
    result = MissionResult('completed', payload, [], market_tool_calls={'get_econ_reactions': 1, 'get_ohlcv': 1, 'get_indicators': 1})
    loop.runner = FakeRunner([result])
    loop.run_once('cron')
    saved = json.loads(conn.execute('SELECT payload_json FROM trade_intents').fetchone()[0])
    assert saved['reasoning'] == '変動予期'
    assert saved['reasoning_source'] == 'llm_with_reactions'
    expected = intent_payload(TradeIntent.from_llm_dict(original, origin=Origin.SCHEDULER),
                              reasoning_source='llm_with_reactions')
    expected['reasoning'] = '変動予期'
    assert saved == expected
    assert json.loads(conn.execute('SELECT output_json FROM missions').fetchone()[0]) == original
    assert result.output == original


def test_signal_reasoning_unchanged(tmp_path):
    conn, loop, _, _ = _loop(tmp_path, [MissionResult('completed', {'decision': 'accept', 'reject_code': None}, [])])
    sid = _add_signal(conn)
    row = conn.execute('SELECT payload_json FROM signals WHERE id=?', (sid,)).fetchone()
    payload = json.loads(row[0])
    payload['reasoning'] = '变动'
    conn.execute('UPDATE signals SET payload_json=? WHERE id=?', (json.dumps(payload), sid))
    conn.commit()
    loop.executor.gather_open_snapshot = lambda intent, **kwargs: SimpleNamespace(captured_at=NOW)
    loop.executor.open_from_snapshot = lambda *a, **kw: {'result': 'submitted', 'order_id': None, 'reasons': []}
    loop.run_once('signal')
    saved = json.loads(conn.execute('SELECT payload_json FROM trade_intents').fetchone()[0])
    assert saved['reasoning'] == '变动'
    assert saved['reasoning_source'] == 'strategy'


def test_reflection_stores_same_converted_text_and_original_output(tmp_path):
    output = {'content': '变动预期'}
    result = MissionResult('completed', output, [])
    conn, rag, cyc = _cycle(tmp_path, [result])
    oid = _closed_order(conn)
    assert cyc.run_pending() == 1
    assert reflections.get(conn, oid)['content'] == '変動予期'
    rag.add_reflection.assert_called_once_with(oid, '変動予期', 'USDJPY')
    assert json.loads(conn.execute('SELECT output_json FROM missions').fetchone()[0]) == {'content': '变动预期'}
    assert result.output == {'content': '变动预期'}
