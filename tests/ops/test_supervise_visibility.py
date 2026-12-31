import json
import sqlite3

import pytest

from types import SimpleNamespace
from agentic_fx.ops import supervise_view


def make_backtest_table(conn):
    conn.execute("CREATE TABLE backtest_runs (id INTEGER, mission_id INTEGER, plugin_ref TEXT, "
                 "pair TEXT, timeframe TEXT, content_hash TEXT, scope TEXT, variant TEXT, "
                 "design_json TEXT, metrics_json TEXT)")


def test_trials_use_only_agent_in_sample_rows_and_last_id():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    make_backtest_table(conn)
    metrics = json.dumps({'evaluable': True, 'trades': 20, 'pf': 1.2, 'avg_r': 0.2, 'max_drawdown': 0.1, 'eval_bars': 1000})
    def add(i, version, direction, scope='in_sample', variant='candidate', design=True):
        value = json.dumps({'v': 1, 'directions': [direction], 'stop_width': 'constant', 'reward_ratio': 2.0}) if design else None
        conn.execute('INSERT INTO backtest_runs VALUES (?,?,?,?,?,?,?,?,?,?)', (i, 1, 'plugins/_staging/123/alpha', 'EURUSD', '1h', version, scope, variant, value, metrics))
    add(1, 'a', 'long')
    add(2, 'b', 'short')
    add(3, 'c', 'long', scope='holdout_gate')
    add(4, 'd', 'long', design=False)
    gate = SimpleNamespace(min_pf=1.0, require_positive_avg_r=True, max_drawdown=None,
                           max_trades_per_eval_bar=None)
    settings = SimpleNamespace(improve=SimpleNamespace(gate=gate))
    trials = supervise_view._trials(conn, 1, settings, levels=True)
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
    assert supervise_view._design('{bad') == {'directions': 'unknown', 'stop_width': 'unknown', 'reward_ratio': 'unknown'}
    assert supervise_view._design(json.dumps({'v': 1, 'directions': ['long', 'long'],
                                             'stop_width': 'other', 'reward_ratio': 1.23})) == {
        'directions': 'unknown', 'stop_width': 'unknown', 'reward_ratio': 'unknown'}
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
    assert result['narrow_by'] == mcp_server._HISTORY_OMITTED


def test_history_can_continue_when_no_run_fits():
    from agentic_fx.ops import mcp_server
    big = '文' * mcp_server.MAX_RESPONSE_BYTES
    payload = {'history': {'runs': [{'mission_id': 9, 'x': big}, {'mission_id': 8, 'x': big}],
                           'before': 8}}
    result = mcp_server._fit_improve(payload, 'history.runs')
    assert result['history'] == {'runs': [], 'before': 9}


def test_history_continues_from_the_last_numbered_run():
    from agentic_fx.ops import mcp_server
    big = '文' * mcp_server.MAX_RESPONSE_BYTES
    odd = {'value': '不明', 'reason': 'invalid_shape'}
    payload = {'history': {'runs': [{'mission_id': 9}, odd, {'mission_id': 8, 'x': big}],
                           'before': 8}}
    result = mcp_server._fit_improve(payload, 'history.runs')
    assert result['history'] == {'runs': [{'mission_id': 9}, odd], 'before': 9}


def test_holdout_changes_do_not_affect_full_response(ops_env):
    from agentic_fx.ops import mcp_server
    conn = sqlite3.connect(ops_env.db_path)
    conn.row_factory = sqlite3.Row
    if 'design_json' not in {r[1] for r in conn.execute('PRAGMA table_info(backtest_runs)')}:
        conn.execute('ALTER TABLE backtest_runs ADD COLUMN design_json TEXT')
    conn.execute("INSERT INTO missions (loop,runner,model,status,started_at,finished_at) VALUES ('improve','x','x','completed','a','b')")
    def insert(scope, content, metrics, design):
        conn.execute("""INSERT INTO backtest_runs (plugin_ref,content_hash,kind,pair,timeframe,source,
                     period_start,period_end,scope,issued_by,metrics_json,settings_hash,core_commit,
                     initial_balance,created_at,mission_id,design_json)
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
    make_backtest_table(conn)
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


def test_design_unknown_and_none():
    empty = {'directions': 'unknown', 'stop_width': 'unknown', 'reward_ratio': 'unknown'}
    assert supervise_view._design('{bad') == empty
    assert supervise_view._design(json.dumps({'v': 1, 'directions': None, 'stop_width': None,
                                              'reward_ratio': 'none'})) == {**empty, 'reward_ratio': None}


def test_history_has_no_levels_and_end_cursor(ops_env):
    conn = sqlite3.connect(ops_env.db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("INSERT INTO missions (loop,runner,model,status,started_at,finished_at) VALUES ('improve','x','x','completed','a','b')")
    result = supervise_view.history(conn, lambda: None, before=None)['history']
    assert result['before'] is None
    text = json.dumps(result)
    assert all(word not in text for word in ('levels', 'met', 'near', 'far', 'few_trades'))


def test_fit_improve_counts_and_nested_omitted():
    from agentic_fx.ops import mcp_server
    runs = [{'mission_id': i, 'no': i, 'padding': 'a' * 5000} for i in range(10)]
    payload = {'state': {'runs': runs, 'omitted_runs': 2},
               'untrusted_text': {'handover': [{'mission_id': i, 'no': i, 'lines': ['b' * 5000]} for i in range(10)]}}
    result = mcp_server._fit_improve(payload, 'state.runs')
    assert result['truncated'] is True
    assert result['total_items'] == {'state.runs': 10, 'untrusted_text.handover': 10}
    assert result['shown_items'] == {'state.runs': len(result['state']['runs']),
                                     'untrusted_text.handover': len(result['untrusted_text']['handover'])}
    assert result['state']['omitted_runs'] == 12 - len(result['state']['runs'])
    assert 'omitted_runs' not in result
    assert result['narrow_by'] == mcp_server._OLDER_RUNS_OMITTED
    assert mcp_server._size(result) <= mcp_server.MAX_RESPONSE_BYTES
    assert mcp_server._size(mcp_server._fit_improve({'runs': 'x' * 100000}, 'runs')) <= mcp_server.MAX_RESPONSE_BYTES


def test_nested_fields_are_separated():
    from agentic_fx.ops import mcp_server
    trial = {'state': 'recorded', 'items': [{'name': 'alpha', 'last': {'directions': ['long'], 'secret': 'lastsecret'},
             'levels': {'met': 1, 'secret': 'levelsecret'}, 'base': {'above': 1, 'below': 2, 'unknown': 3, 'secret': 'basesecret'}, 'secret': 'itemsecret'}], 'secret': 'trialsecret'}
    row = {'mission_id': 1, 'trials': trial, 'candidates': [{'name': 'alpha', 'secret': 'candsecret'}]}
    for state in ({'runs': [row]}, {'history': {'runs': [row], 'before': None}}):
        trusted, untrusted = mcp_server.improve_view(state)
        assert all(s not in json.dumps(trusted) for s in ('lastsecret', 'levelsecret', 'basesecret', 'itemsecret', 'trialsecret', 'candsecret'))
        assert len(untrusted['extra']) == 6
        shown = (trusted['runs'] if 'runs' in trusted else trusted['history']['runs'])[0]
        assert shown['trials']['items'][0]['base'] == {'above': 1, 'below': 2, 'unknown': 3}
    mcp_server.improve_view({'history': {'runs': 5}})
    trial['items'].append({'name': 'beta', 'secret': 'another'})
    _, written = mcp_server.improve_view({'runs': [row]})
    assert len([key for key in written['extra'] if key.endswith('.secret')]) == 7


def test_level_floating_point_boundary():
    gate = SimpleNamespace(min_pf=1.1, require_positive_avg_r=True, max_drawdown=0.2,
                           max_trades_per_eval_bar=None)
    settings = SimpleNamespace(improve=SimpleNamespace(gate=gate))
    metrics = {'evaluable': True, 'trades': 30, 'pf': 0.99, 'avg_r': 0.1,
               'max_drawdown': 0.1, 'eval_bars': 1000}
    assert supervise_view._level(json.dumps(metrics), settings, 'EURUSD') == 'near'


def test_recent_groups_and_duplicate_versions():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    make_backtest_table(conn)
    for i in range(1, 8):
        design = json.dumps({'v': 1, 'directions': ['long'], 'stop_width': None, 'reward_ratio': None})
        conn.execute("INSERT INTO backtest_runs VALUES (?,1,?,'EURUSD','1h','v','in_sample','candidate',?, '{}')", (i, f'alpha{i}', design))
    for i, variant in ((8, 'baseline'), (9, 'no_strategy')):
        conn.execute("INSERT INTO backtest_runs VALUES (?,1,'alpha7','EURUSD','1h','other','in_sample',?, ?, '{}')", (i, variant, design))
    newer = json.dumps({'v': 1, 'directions': ['short'], 'stop_width': None, 'reward_ratio': None})
    conn.execute("INSERT INTO backtest_runs VALUES (10,1,'alpha3','EURUSD','1h','v','in_sample','candidate',?, '{}')", (newer,))
    result = supervise_view._trials(conn, 1, None, levels=False)
    assert [item['name'] for item in result['items']] == ['alpha3', 'alpha7', 'alpha6', 'alpha5', 'alpha4']
    assert result['items'][0]['versions'] == 1
    assert result['items'][0]['last']['directions'] == ['short']
    assert result['items'][1]['versions'] == 1
    assert result['omitted'] == 2


def test_level_multiple_failures_and_frequency():
    gate = SimpleNamespace(min_pf=1.0, require_positive_avg_r=True, max_drawdown=0.2,
                           max_trades_per_eval_bar=0.01)
    settings = SimpleNamespace(improve=SimpleNamespace(gate=gate))
    base = {'evaluable': True, 'trades': 30, 'pf': 1.1, 'avg_r': 0.1,
            'max_drawdown': 0.1, 'eval_bars': 1000}
    assert supervise_view._level(json.dumps(base), settings, 'EURUSD') == 'far'
    assert supervise_view._level(json.dumps({**base, 'trades': 5, 'pf': 0.95,
                                              'max_drawdown': 0.3}), settings, 'EURUSD') == 'far'


def test_service_levels_and_holdout_independence(ops_env):
    from datetime import timedelta
    from agentic_fx.ops.contracts import Principal
    from agentic_fx.store import improve_directives

    conn = ops_env.conn
    now = ops_env.wall()
    conn.execute("INSERT INTO missions (loop,runner,model,status,started_at,finished_at) VALUES ('improve','x','x','completed','a','b')")
    conn.commit()
    with improve_directives.transaction(conn):
        directive = improve_directives.create(conn, objective='test', deadline_at=now + timedelta(days=1),
                                               max_runs=3, now=now)
        reservation, _ = improve_directives.reserve(conn, directive, now)
        improve_directives.bind_mission(conn, reservation.run_id, 1)
    design = json.dumps({'v': 1, 'directions': ['long'], 'stop_width': 'constant', 'reward_ratio': 1.0})
    metrics = json.dumps({'evaluable': True, 'trades': 30, 'pf': 10.0, 'avg_r': 1.0,
                          'max_drawdown': 0.0, 'eval_bars': 100000})
    sql = """INSERT INTO backtest_runs (plugin_ref,content_hash,kind,pair,timeframe,source,
             period_start,period_end,scope,issued_by,metrics_json,settings_hash,core_commit,
             initial_balance,created_at,mission_id,design_json)
             VALUES ('alpha',?,'strategy','EURUSD','1h','test','a','b',?,'harness',?,'x','x',1,'x',1,?)"""
    conn.execute(sql, ('a', 'in_sample', metrics, design))
    conn.execute(sql, ('b', 'holdout_gate', '{"pf":123}', None))
    conn.commit()
    service = ops_env.service()
    def response():
        return json.dumps(service.supervise_improve(Principal.SUPERVISOR), sort_keys=True)
    before = response()
    assert json.loads(before)['runs'][0]['trials']['items'][0]['levels']['met'] == 1
    history = json.dumps(service.supervise_improve(Principal.SUPERVISOR, history=True))
    assert 'alpha' in history
    assert all(word not in history for word in ('levels', 'met', 'near', 'far', 'few_trades'))
    conn.execute("UPDATE backtest_runs SET metrics_json='{\"pf\":456}' WHERE scope='holdout_gate'")
    conn.commit()
    assert response() == before


def test_truncated_history_cursor_covers_all_runs(ops_env):
    from agentic_fx.ops import mcp_server
    conn = sqlite3.connect(ops_env.db_path)
    conn.row_factory = sqlite3.Row
    for i in range(20):
        conn.execute("INSERT INTO missions (loop,runner,model,status,started_at,finished_at) VALUES ('improve','x','x','completed','a','b')")
    seen = []
    before = None
    while True:
        page = supervise_view.history(conn, lambda: None, before=before)
        shown, written = mcp_server.improve_view(page)
        shown['untrusted_text'] = written
        for note in written['notes']:
            note['note'] = '文' * 5000
        page = mcp_server._fit_improve(shown, 'history.runs')
        seen.extend(row['mission_id'] for row in page['history']['runs'])
        before = page['history']['before']
        if before is None:
            break
    assert seen == list(range(20, 0, -1))


def test_base_counts_only_on_latest_projection():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    make_backtest_table(conn)
    for i, base in enumerate(('above', 'below', 'invalid', None), 1):
        value = {'v': 1, 'directions': ['long'], 'stop_width': 'constant', 'reward_ratio': 2.0}
        if base is not None:
            value['base'] = base
        conn.execute('INSERT INTO backtest_runs VALUES (?,?,?,?,?,?,?,?,?,?)',
            (i, 1, 'plugins/alpha', 'EURUSD', '1h', str(i), 'in_sample', 'candidate', json.dumps(value), '{}'))
    latest = supervise_view._trials(conn, 1, None, levels=True)['items'][0]
    history = supervise_view._trials(conn, 1, None, levels=False)['items'][0]
    assert latest['base'] == {'above': 1, 'below': 1, 'unknown': 2}
    assert 'base' not in latest['last'] and 'base' not in latest['mixed']
    assert 'base' not in history


@pytest.mark.parametrize('raw', [
    '[' * 100000, 'x', None, '[]', '{"v":2,"base":"above"}', '{"base":"above"}',
    '{"v":1,"base":["above"]}', '{"v":1}'])
def test_unreadable_base_is_unknown(raw):
    assert supervise_view._base(raw) == 'unknown'
