import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentic_fx.loops.discretionary_context import decision_context, rejection_label

NOW = datetime(2026, 12, 29, tzinfo=timezone.utc)


def database():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript('''CREATE TABLE missions (id INTEGER PRIMARY KEY, loop TEXT, trigger TEXT, status TEXT, started_at TEXT, finished_at TEXT);
    CREATE TABLE trade_intents (id INTEGER PRIMARY KEY, mission_id INTEGER, action TEXT, gate_result TEXT, reject_category TEXT, reject_reason TEXT, created_at TEXT, payload_json TEXT);''')
    return conn


def mission(conn, ident, *, duration=10, age=0, status='completed', trigger='cron'):
    start = NOW - timedelta(days=age, minutes=ident + 101)
    conn.execute('INSERT INTO missions VALUES (?, ?, ?, ?, ?, ?)', (ident, 'trade', trigger, status, start.isoformat(), (start + timedelta(seconds=duration)).isoformat()))


def test_duration_minimum_and_integer_seconds():
    conn = database()
    for n in range(1, 3): mission(conn, n, duration=10.5)
    assert '中央値' not in decision_context(conn, NOW)
    mission(conn, 3, duration=11.5)
    text = decision_context(conn, NOW)
    assert '中央値 10 秒' in text and '最長 11 秒' in text


def test_duration_latest_twenty():
    conn = database()
    for n in range(1, 22): mission(conn, n, duration=999 if n == 1 else 10)
    assert '最長 10 秒' in decision_context(conn, NOW)


@pytest.mark.parametrize('kwargs', [dict(age=8), dict(duration=-999), dict(status='failed'), dict(status='interrupted'), dict(status='timeout'), dict(trigger='signal:test')])
def test_duration_excludes_each_invalid_mission(kwargs):
    conn = database()
    for n in range(1, 4): mission(conn, n, duration=n * 10)
    kwargs.setdefault('duration', 999)
    mission(conn, 4, **kwargs)
    result = decision_context(conn, NOW)
    assert '中央値 20 秒' in result and '最長 30 秒' in result


def test_all_risk_labels_are_deduplicated():
    from tests.core.test_risk_gate import _intent, _ctx, RISK
    from agentic_fx.core.risk_gate import evaluate
    result = evaluate(_intent(limit_price=146.0, stop_loss=146.1, take_profit=145.9),
                      _ctx(open_position_count=2), RISK)
    text = rejection_label('risk_gate', '; '.join(result.reasons + result.reasons))
    assert '指値の乖離' in text and 'SL の向き' in text and 'TP の向き' in text
    assert '枠' in text and text.count('指値の乖離') == 1


def rejection(conn, ident, *, age=0, trigger='cron'):
    mission(conn, ident, trigger=trigger)
    timestamp = (NOW - timedelta(hours=age, minutes=ident)).isoformat()
    conn.execute('INSERT INTO trade_intents VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                 (ident, ident, 'open', 'rejected', 'execution', 'SECRET', timestamp,
                  '{"pair":"USDJPY","direction":"long","entry_type":"limit"}'))


def test_rejection_excludes_old():
    conn = database()
    rejection(conn, 1)
    rejection(conn, 2, age=25)
    assert decision_context(conn, NOW).count('執行できなかった') == 1


def test_rejection_excludes_signal():
    conn = database()
    rejection(conn, 1)
    rejection(conn, 2, trigger='signal:test')
    assert decision_context(conn, NOW).count('執行できなかった') == 1


def test_rejection_limit_three():
    conn = database()
    for n in range(1, 5): rejection(conn, n)
    text = decision_context(conn, NOW)
    assert text.count('執行できなかった') == 3
    assert (NOW - timedelta(minutes=1)).isoformat() not in text


def test_evaluate_reasons_classified():
    from tests.core.test_risk_gate import _intent, _ctx, RISK
    from agentic_fx.core.risk_gate import evaluate
    from dataclasses import replace
    cases = [
        (_intent(limit_price=146.0, stop_loss=145.6, take_profit=146.7), _ctx(), '指値の乖離'),
        (_intent(stop_loss=148.9), _ctx(), 'SL の向き'),
        (_intent(take_profit=148.1), _ctx(), 'TP の向き'),
        (_intent(stop_loss=148.18), _ctx(), 'SL の距離'),
        (_intent(take_profit=148.6), _ctx(), 'RR'),
        (_intent(), _ctx(open_position_count=2), '枠'),
        (replace(_intent(), expires_in_h=None), _ctx(), '期限'),
        (_intent(), _ctx(existing_risk_account=12000), '総リスク'),
        (_intent(), _ctx(existing_notional_account=9990000000), 'レバレッジ'),
        (_intent(entry_type='market', limit_price=None, expires_in=None, ref_price=140), _ctx(), '成行のずれ'),
    ]
    for intent, context, label in cases:
        result = evaluate(intent, context, RISK)
        assert label in rejection_label('risk_gate', '; '.join(result.reasons)), result.reasons


def test_context_failure_does_not_stop_trade(tmp_path, monkeypatch, caplog):
    from tests.loops.test_trade_loop import _loop
    from agentic_fx.runners.base import MissionResult
    conn, loop, runner, _ = _loop(tmp_path, [MissionResult('completed', {'action': 'hold', 'reasoning': 'wait'}, [])])
    def fail(*args):
        raise RuntimeError('context-error-marker')
    monkeypatch.setattr('agentic_fx.loops.trade_loop.decision_context', fail)
    loop.run_once()
    assert len(runner.missions) == 1
    assert 'context-error-marker' in caplog.text
    assert 'context-error-marker' not in runner.missions[0].prompt


def test_duration_includes_hold_rejection_and_executor_exception(tmp_path, monkeypatch):
    from tests.loops.test_trade_loop import _loop, NOW as LOOP_NOW
    from agentic_fx.runners.base import MissionResult
    proposal = {'action': 'open', 'pair': 'USDJPY', 'direction': 'long',
                'entry_type': 'limit', 'limit_price': 148.20, 'expires_in': '4h',
                'horizon': 'day', 'stop_loss': 147.8, 'take_profit': 149.0,
                'reasoning': 'private'}
    rejected = dict(proposal, take_profit=148.21)
    results = [MissionResult('completed', {'action': 'hold', 'reasoning': 'wait'}, []),
               MissionResult('completed', rejected, []),
               MissionResult('completed', proposal, [])]
    conn, loop, _, _ = _loop(tmp_path, results)
    loop.run_once()
    assert loop.run_once()['result'] == 'rejected'
    def fail(*args, **kwargs):
        raise RuntimeError('execution-marker')
    monkeypatch.setattr(loop.executor, 'open_from_snapshot', fail)
    loop.run_once()
    missions = conn.execute('select id, status from missions order by id').fetchall()
    assert len(missions) == 3 and all(row['status'] == 'completed' for row in missions)
    for index, row in enumerate(missions):
        start = LOOP_NOW - timedelta(minutes=10 + index)
        conn.execute('update missions set started_at=?, finished_at=? where id=?',
                     (start.isoformat(), (start + timedelta(seconds=10 * (index + 1))).isoformat(), row['id']))
    text = decision_context(conn, LOOP_NOW)
    assert '中央値 20 秒' in text and '最長 30 秒' in text


def test_only_the_discretionary_prompt_gets_the_section(tmp_path, monkeypatch):
    """signal の採否と人の質問には出ない。振り返り・改善はこの関数を呼ばない。"""
    from agentic_fx.loops import trade_loop
    from agentic_fx.runners.base import MissionResult
    from tests.loops.test_trade_loop import _loop
    from tests.loops.test_trade_loop_signal import _add_signal

    monkeypatch.setattr(trade_loop, "decision_context", lambda *_args: "CANARY-CONTEXT")
    conn, loop, runner, _ = _loop(tmp_path, [
        MissionResult("completed", {"action": "hold"}, []),
        MissionResult("completed", {"decision": "accept", "reject_code": None}, []),
        MissionResult("completed", {"answer": "a"}, [])])
    loop.run_once("cron")
    _add_signal(conn)
    loop.run_once("signal")
    loop.ask_once("q")
    assert ["CANARY-CONTEXT" in m.prompt for m in runner.missions] == [True, False, False]
    source = Path(trade_loop.__file__).parents[1]
    users = {p.name for p in source.rglob("*.py")
             if "discretionary_context" in p.read_text(encoding="utf-8")}
    assert users == {"trade_loop.py"}


def test_a_word_ending_in_rr_is_not_taken_for_the_ratio_rule():
    assert rejection_label("risk_gate", "conversion rate unavailable: err 5") == "リスクの規則"
