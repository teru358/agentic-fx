import sqlite3
from datetime import datetime, timedelta, timezone

from agentic_fx.loops.discretionary_context import decision_context, rejection_label

NOW = datetime(2026, 12, 29, tzinfo=timezone.utc)


def db():
    c = sqlite3.connect(':memory:')
    c.row_factory = sqlite3.Row
    c.executescript('''create table missions(id integer primary key, loop text, trigger text, status text, started_at text, finished_at text);
    create table trade_intents(id integer primary key, mission_id integer, action text, gate_result text, reject_category text, reject_reason text, created_at text, payload_json text);''')
    return c


def add(c, n, status='completed', trigger='cron', duration=10):
    start = NOW - timedelta(minutes=n+1)
    c.execute('insert into missions values(?,?,?,?,?,?)', (n, 'trade', trigger, status, start.isoformat(), (start+timedelta(seconds=duration)).isoformat()))


def test_duration_filters_and_limit():
    c = db()
    add(c, 1); add(c, 2)
    assert '中央値' not in decision_context(c, NOW)
    add(c, 3, duration=30)
    assert '中央値 10' in decision_context(c, NOW)
    add(c, 4, status='failed', duration=999)
    add(c, 5, trigger='signal:x', duration=999)
    add(c, 6, status='interrupted', duration=999)
    add(c, 7, duration=-5)
    assert '最長 30' in decision_context(c, NOW)
    for n in range(8, 31): add(c, n, duration=20)
    assert '中央値 20' in decision_context(c, NOW)


def test_rejection_is_fixed_and_never_exposes_text():
    c = db(); add(c, 1)
    c.execute('insert into trade_intents(mission_id, action, gate_result, reject_category, reject_reason, created_at, payload_json) values(?,?,?,?,?,?,?)', (1, 'open', 'rejected', 'risk_gate', 'rr secret-unique', NOW.isoformat(), '{"pair":"USDJPY","direction":"long","entry_type":"limit","reasoning":"secret-unique"}'))
    result = decision_context(c, NOW)
    assert 'RR' in result and 'secret-unique' not in result
    assert rejection_label('execution', 'exception secret-unique') == '執行できなかった'
    assert rejection_label('execution', 'limit_already_reached') == '発注の時点で価格が届いていたので置かなかった指値'


def test_price_moves_during_real_mission_and_next_prompt(tmp_path):
    from tests.loops.test_trade_loop import _loop, QUOTE
    from agentic_fx.runners.base import MissionResult
    from agentic_fx.core.contracts import Quote
    from dataclasses import replace
    proposal = {'action': 'open', 'pair': 'USDJPY', 'direction': 'long',
                'entry_type': 'limit', 'limit_price': 148.50, 'expires_in': '4h',
                'horizon': 'day', 'stop_loss': 148.0, 'take_profit': 150.0,
                'reasoning': 'private-llm-marker'}
    conn, loop, runner, _ = _loop(tmp_path, [MissionResult('completed', proposal, []), MissionResult('completed', {'action': 'hold', 'reasoning': 'wait'}, [])])
    original = loop.executor.gather_open_snapshot
    def moved(*args, **kwargs):
        snap = original(*args, **kwargs)
        return replace(snap, quote=Quote('USDJPY', 148.47, 148.49, QUOTE.ts, 'test', 0.02))
    loop.executor.gather_open_snapshot = moved
    out = loop.run_once()
    assert out['reasons'] == ['limit_already_reached']
    assert conn.execute('select count(*) from orders').fetchone()[0] == 0
    loop.run_once()
    assert '発注の時点で価格が届いていたので置かなかった指値' in runner.missions[1].prompt
    assert 'private-llm-marker' not in runner.missions[1].prompt


def test_recent_rejections_are_limited_filtered_and_safe():
    c = db()
    for n in range(6, 0, -1):
        add(c, n, trigger='signal:x' if n == 1 else 'cron')
        ts = (NOW - timedelta(hours=25) if n == 2 else NOW - timedelta(minutes=n)).isoformat()
        c.execute('insert into trade_intents(mission_id, action, gate_result, reject_category, reject_reason, created_at, payload_json) values(?,?,?,?,?,?,?)', (n, 'open', 'rejected', 'execution', 'exception SECRET', ts, '{"pair":"USDJPY","direction":"short","entry_type":"market"}'))
    text = decision_context(c, NOW)
    assert text.count('執行できなかった') == 3
    assert 'SECRET' not in text
    assert (NOW - timedelta(minutes=3)).isoformat() in text
    assert (NOW - timedelta(minutes=6)).isoformat() not in text


def test_risk_labels_are_fixed():
    for reason, label in [('rr 1', 'RR'), ('sl distance 1', 'SL の距離'), ('max positions 1', '枠'), ('total risk 1', '総リスク'), ('leverage 1', 'レバレッジ'), ('slippage 1', '成行のずれ'), ('expiry 1', '期限')]:
        assert rejection_label('risk_gate', reason) == f'リスクの規則 ({label})'
    assert rejection_label('risk_gate', 'secret') == 'リスクの規則'
    assert rejection_label('econ_window', 'secret') == '指標の回避帯'
