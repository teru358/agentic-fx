import json
import sqlite3

from types import SimpleNamespace
from agentic_fx.ops import supervise_view


def test_trials_use_only_agent_in_sample_rows_and_last_id():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE backtest_runs (id INTEGER, mission_id INTEGER, plugin_ref TEXT, pair TEXT, timeframe TEXT, content_hash TEXT, scope TEXT, variant TEXT, design_json TEXT, metrics_json TEXT)')
    metrics = json.dumps({'evaluable': True, 'trades': 20, 'pf': 1.2, 'avg_r': 0.2, 'max_drawdown': 0.1, 'eval_bars': 1000})
    def add(i, version, direction, scope='in_sample', variant='candidate', design=True):
        value = json.dumps({'v': 1, 'directions': [direction], 'stop_width': 'constant', 'reward_ratio': 2.0}) if design else None
        conn.execute('INSERT INTO backtest_runs VALUES (?,?,?,?,?,?,?,?,?,?)', (i, 1, 'plugins/_staging/123/alpha', 'EURUSD', '1h', version, scope, variant, value, metrics))
    add(1, 'a', 'long')
    add(2, 'b', 'short')
    add(3, 'c', 'long', scope='holdout_gate')
    add(4, 'd', 'long', design=False)
    trials = supervise_view._trials(conn, 1, SimpleNamespace(improve=SimpleNamespace(gate=SimpleNamespace(min_pf=1.0, require_positive_avg_r=True, max_drawdown=None, max_trades_per_eval_bar=None))), levels=True)
    assert trials['items'][0]['name'] == 'alpha'
    assert trials['items'][0]['versions'] == 2
    assert trials['items'][0]['last']['directions'] == ['short']
    assert trials['items'][0]['mixed'] == ['directions']
    assert sum(trials['items'][0]['levels'].values()) == 2


def test_level_boundaries_and_corrupt_values():
    gate = SimpleNamespace(min_pf=1.0, require_positive_avg_r=True, max_drawdown=0.2,
                           max_trades_per_eval_bar=None)
    settings = SimpleNamespace(improve=SimpleNamespace(gate=gate))
    base = {'evaluable': True, 'trades': 30, 'pf': 1.0, 'avg_r': 0.1,
            'max_drawdown': 0.1, 'eval_bars': 1000}
    def level(**changes):
        return supervise_view._level(json.dumps({**base, **changes}), settings, 'EURUSD')
    assert level() == 'met'
    assert level(pf=0.9) == 'near'
    assert level(pf=0.899) == 'far'
    assert level(avg_r=-0.1) == 'near'
    assert level(max_drawdown=0.3) == 'far'
    assert level(pf=None) == 'met'
    assert level(evaluable=False, pf='broken') == 'few_trades'
    assert level(pf='broken') == 'far'
    assert level(evaluable='yes') == 'far'


def test_invalid_design_is_sanitized_and_old_database_is_readable():
    assert supervise_view._design('{bad') == {'directions': None, 'stop_width': None, 'reward_ratio': None}
    assert supervise_view._design(json.dumps({'v': 1, 'directions': ['long', 'long'],
                                             'stop_width': 'other', 'reward_ratio': 1.23})) == {
        'directions': None, 'stop_width': None, 'reward_ratio': None}
    conn = sqlite3.connect(':memory:')
    conn.execute('CREATE TABLE backtest_runs (id INTEGER)')
    assert supervise_view._trials(conn, 1, None, levels=True) == {'state': 'not_recorded', 'items': [], 'omitted': 0}


def test_history_pages_and_paired_truncation(ops_env):
    from agentic_fx.ops import mcp_server
    conn = sqlite3.connect(ops_env.db_path)
    conn.row_factory = sqlite3.Row
    for i in range(20):
        conn.execute("INSERT INTO missions (loop,runner,model,status,started_at,finished_at) VALUES ('improve','x','x','completed',?,?)", (str(100-i), str(i)))
    conn.commit()
    first = supervise_view.history(conn, lambda: None, before=None)['history']
    second = supervise_view.history(conn, lambda: None, before=first['before'])['history']
    ids = [r['mission_id'] for r in first['runs'] + second['runs']]
    assert ids == list(range(20, 0, -1))
    state = {'history': {'runs': [{**r, 'note': '文' * 5000} for r in first['runs']], 'before': first['before']}}
    shown, written = mcp_server.improve_view(state)
    shown['untrusted_text'] = written
    for row in written['notes']:
        row['note'] = '文' * 5000
    result = mcp_server._fit_improve(shown, 'history.runs')
    kept = [r['mission_id'] for r in result['history']['runs']]
    assert kept and result['omitted_runs'] > 0
    assert [r['mission_id'] for r in result['untrusted_text']['notes']] == kept
    assert result['history']['before'] == kept[-1]


def test_holdout_changes_do_not_affect_full_response(ops_env):
    from agentic_fx.ops import mcp_server
    conn = sqlite3.connect(ops_env.db_path)
    conn.row_factory = sqlite3.Row
    if 'design_json' not in {r[1] for r in conn.execute('PRAGMA table_info(backtest_runs)')}:
        conn.execute('ALTER TABLE backtest_runs ADD COLUMN design_json TEXT')
    conn.execute("INSERT INTO missions (loop,runner,model,status,started_at,finished_at) VALUES ('improve','x','x','completed','a','b')")
    def insert(scope, content, metrics, design):
        conn.execute("""INSERT INTO backtest_runs (plugin_ref,content_hash,kind,pair,timeframe,source,period_start,period_end,scope,issued_by,metrics_json,settings_hash,core_commit,initial_balance,created_at,mission_id,design_json)
                     VALUES ('alpha',?,'strategy','EURUSD','1h','test','a','b',?,'harness',?,'x','x',1,'x',1,?)""",
                     (content, scope, json.dumps(metrics), json.dumps(design) if design else None))
    design = {'v': 1, 'directions': ['long'], 'stop_width': 'constant', 'reward_ratio': 1.0}
    metrics = {'evaluable': True, 'trades': 30, 'pf': 1.12345678, 'avg_r': 0.3456789,
               'max_drawdown': 0.1, 'eval_bars': 1000}
    insert('in_sample', 'a', metrics, design)
    insert('holdout_gate', 'b', {'pf': 987654.321, 'reason': 'hidden_reason'}, None)
    def response():
        return json.dumps(supervise_view.history(conn, lambda: None, before=None), ensure_ascii=False, sort_keys=True)
    before = response()
    conn.execute("UPDATE backtest_runs SET metrics_json=? WHERE scope='holdout_gate'", (json.dumps({'pf': 123456.789, 'reason': 'another_reason'}),))
    assert response() == before
    assert all(value not in before for value in ('987654.321', '123456.789', '1.12345678', '0.3456789', 'hidden_reason', 'another_reason'))


def test_last_and_mixed_ignore_metrics():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE backtest_runs (id INTEGER, mission_id INTEGER, plugin_ref TEXT, pair TEXT, timeframe TEXT, content_hash TEXT, scope TEXT, variant TEXT, design_json TEXT, metrics_json TEXT)')
    for i, direction in enumerate(('long', 'short'), 1):
        design = json.dumps({'v': 1, 'directions': [direction], 'stop_width': None, 'reward_ratio': None})
        conn.execute("INSERT INTO backtest_runs VALUES (?,1,'alpha','EURUSD','1h',?,'in_sample','candidate',?,?)", (i, str(i), design, str(i)))
    first = supervise_view._trials(conn, 1, None, levels=True)['items'][0]
    conn.execute("UPDATE backtest_runs SET metrics_json=CASE id WHEN 1 THEN '2' ELSE '1' END")
    second = supervise_view._trials(conn, 1, None, levels=True)['items'][0]
    assert (first['last'], first['mixed']) == (second['last'], second['mixed'])


def test_get_query_validation():
    import pytest
    from agentic_fx.ops import api_server
    from agentic_fx.ops.contracts import OpsError, Principal
    from agentic_fx.ops.service import ENDPOINTS
    route = next(r for r in api_server.build_routes(ENDPOINTS) if r.handler == 'supervise_improve')
    service = SimpleNamespace(supervise_improve=lambda principal, **kwargs: kwargs)
    def call(query):
        request = api_server.Request('GET', '/v1/supervise/improve', query, {}, b'')
        return api_server._call(service, route, {}, request, Principal.SUPERVISOR, 10)
    assert call({'history': 'true', 'before': '9223372036854775807'})['before'] == 2**63 - 1
    for query in ({'history': 'yes'}, {'before': '1'}, {'history': 'true', 'before': '0'},
                  {'history': 'true', 'before': '-1'}, {'history': 'true', 'before': '9223372036854775808'},
                  {'history': 'true', 'before': '1.5'}):
        with pytest.raises(OpsError):
            call(query)
