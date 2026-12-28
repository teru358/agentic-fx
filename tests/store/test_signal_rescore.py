import json
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.store.db import connect, init_db
from agentic_fx.store.ohlcv_slices import open_minutes
from agentic_fx.core.paper_fills import day_close_deadline

T = datetime(2026, 11, 2, 20, 0, tzinfo=timezone.utc)

@pytest.fixture
def db(tmp_path):
    c = connect(tmp_path / 'test.db')
    init_db(c)
    c.row_factory = None
    c.execute('PRAGMA foreign_keys=OFF')
    yield c
    c.close()


def add(c, n, *, gap=True, version=1, payload=None, end=None):
    stamp = T.isoformat()
    payload = payload if payload is not None else json.dumps(dict(direction='long', entry_type='market', stop_loss=149, take_profit=None))
    c.execute("INSERT INTO signals(id,plugin,content_hash,pair,timeframe,bar_ts,kind,payload_json,created_at) VALUES(?, 'x', ?, 'USDJPY','1m',?,'x',?,?)", (n,str(n),stamp,payload,stamp))
    c.execute("INSERT INTO signal_decisions(id,mission_id,signal_id,decision,actor,reject_code,decided_at) VALUES(?,1,?,'reject','system','econ_window',?)", (n,n,stamp))
    c.execute("INSERT INTO signal_shadow(id,decision_id,signal_id,decision,actor,reject_code,state,result_code,pip_size,spread_pips,spread_source,rule_version,created_at,updated_at) VALUES(?,?,?,'reject','system','econ_window','resolved','data_insufficient',.01,0,'assumed',?,?,?)", (n,n,n,version,stamp,stamp))
    end = end or day_close_deadline(T)
    minutes = open_minutes(T,end)
    c.execute("INSERT INTO ohlcv_slice_sets(id,shadow_id,pair,range_start,range_end,expected_rows,state,created_at,completed_at,rule_version) VALUES(?,?, 'USDJPY',?,?,?,'complete',?,?,1)", (n,n,stamp,end.isoformat(),len(minutes),stamp,stamp))
    for i, at in enumerate(minutes):
        if gap and i == 1:
            c.execute("INSERT INTO ohlcv_slices(set_id,bar_time,source,quality) VALUES(?,?,'x','datafeed_outage_gap')", (n,at.isoformat()))
        else:
            c.execute("INSERT INTO ohlcv_slices(set_id,bar_time,open,high,low,close,volume,source,quality) VALUES(?,?,150,150.1,149.9,150,1,'x','observed')", (n,at.isoformat()))
    c.commit()


def live(c, table, at):
    if table == 'datafeed_late_bars':
        c.execute("INSERT INTO datafeed_late_bars(pair,interval,source,bar_time,open,high,low,close,volume,detected_at) VALUES('USDJPY','1m','z',?,150,150,150,150,1,?)", (at.isoformat(),at.isoformat()))
    else:
        c.execute(f"INSERT INTO {table}(symbol,interval,source,bar_time,open,high,low,close,volume) VALUES('USDJPY','1m','z',?,150,150,150,150,1)", (at.isoformat(),))
    c.commit()


def test_rescore_idempotent_and_original_preserved(db):
    from agentic_fx.store.signal_rescore import rescore
    add(db,1); add(db,2,gap=False,version=2)
    live(db,'ohlcv_cache',T)
    before = db.execute('SELECT * FROM signal_shadow ORDER BY id').fetchall()
    result = rescore(db)
    assert (result.target, result.rescored) == (2,2)
    assert result.changed == {('data_insufficient','day_close'): 2}
    assert db.execute('SELECT result_code FROM signal_scores ORDER BY id').fetchall() == [('day_close',),('day_close',)]
    assert db.execute('SELECT * FROM signal_shadow ORDER BY id').fetchall() == before
    assert db.execute('SELECT gap_reason FROM ohlcv_slices WHERE set_id=1 AND bar_time=?', ((T+timedelta(minutes=1)).isoformat(),)).fetchone() == ('missing',)
    live(db,'ohlcv_history',T+timedelta(minutes=1))
    assert rescore(db).rescored == 0
    assert db.execute('SELECT COUNT(*) FROM signal_score_revisions').fetchone()[0] == 2


@pytest.mark.parametrize('table', ['ohlcv_cache','ohlcv_history','datafeed_late_bars'])
def test_existing_bar_keeps_unknown(db, table):
    from agentic_fx.store.signal_rescore import rescore
    add(db,1); live(db,table,T); live(db,table,T+timedelta(minutes=1))
    rescore(db)
    assert db.execute('SELECT insufficient_reason FROM signal_scores').fetchone() == ('unknown_gap',)
    assert db.execute("SELECT gap_reason FROM ohlcv_slices WHERE quality='datafeed_outage_gap'").fetchone() == (None,)


def test_rollback(db, monkeypatch):
    from agentic_fx.store import signal_rescore as m
    add(db,1); add(db,2); live(db,'ohlcv_cache',T)
    original = m.resolve_shadow
    calls = 0
    def fail(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2: raise RuntimeError('failure')
        return original(*args, **kwargs)
    monkeypatch.setattr(m, 'resolve_shadow', fail)
    with pytest.raises(RuntimeError): m.rescore(db)
    assert db.execute('SELECT COUNT(*) FROM signal_score_revisions').fetchone()[0] == 0
    assert db.execute('SELECT COUNT(*) FROM ohlcv_slices WHERE gap_reason IS NOT NULL').fetchone()[0] == 0


def test_skips_and_oldest_boundary(db):
    from agentic_fx.store.signal_rescore import rescore
    add(db,1); add(db,2,payload='{'); add(db,3,end=T+timedelta(minutes=3)); add(db,4,version=3)
    add(db,5); db.execute('DELETE FROM ohlcv_slices WHERE set_id=5'); db.commit()
    live(db,'ohlcv_cache',T+timedelta(minutes=2))
    result = rescore(db)
    assert result.target == 4
    assert result.rescored == 1
    assert result.skipped == {'payload':1, 'insufficient_range':1, 'no_bars':1}
    assert db.execute('SELECT insufficient_reason FROM signal_scores WHERE id=1').fetchone()[0] == 'unknown_gap'
    assert db.execute('SELECT gap_reason FROM ohlcv_slices WHERE set_id=1 AND quality=?', ('datafeed_outage_gap',)).fetchone()[0] is None


def test_command(db, tmp_path, capsys):
    from agentic_fx.entry import main
    from agentic_fx.store.instance_lock import acquire_instance_lock
    db.close()
    data = tmp_path / 'data'
    data.mkdir()
    (tmp_path / 'test.db').rename(data / 'agentic.db')
    args = ['--root', str(tmp_path), 'score']
    held = acquire_instance_lock(data)
    try:
        assert main(args) != 0
    finally:
        held.close()
    assert main(args) == 0
    assert '対象' in capsys.readouterr().out
    assert main(args + ['--yes']) == 0


def test_command_with_data(db, tmp_path, capsys):
    from agentic_fx.entry import main
    from agentic_fx.store.db import connect_readonly
    add(db,1); live(db,'ohlcv_cache',T)
    db.close()
    data = tmp_path / 'data'; data.mkdir()
    (tmp_path / 'test.db').rename(data / 'agentic.db')
    args = ['--root', str(tmp_path), 'score']
    assert main(args) == 0
    assert '対象: 1 件' in capsys.readouterr().out
    c = connect_readonly(data / 'agentic.db')
    assert c.execute('SELECT COUNT(*) FROM signal_score_revisions').fetchone()[0] == 0
    assert c.execute('SELECT COUNT(*) FROM ohlcv_slices WHERE gap_reason IS NOT NULL').fetchone()[0] == 0
    c.close()
    assert main(args + ['--yes']) == 0
    assert 'やり直し: 1 件' in capsys.readouterr().out
    c = connect_readonly(data / 'agentic.db')
    assert c.execute('SELECT COUNT(*) FROM signal_score_revisions').fetchone()[0] == 1
    c.close()


def test_limit_missing_then_fill_needs_extended_range(db):
    from agentic_fx.store.signal_rescore import rescore
    payload = json.dumps(dict(direction='long', entry_type='limit', limit_price=150, stop_loss=149))
    add(db,1,payload=payload,end=T+timedelta(minutes=4))
    db.execute('UPDATE ohlcv_slices SET open=151, high=151.1, low=150.9, close=151 WHERE set_id=1 AND bar_time=?', (T.isoformat(),))
    db.execute('UPDATE ohlcv_slices SET open=151, high=151.1, low=150.9, close=151 WHERE set_id=1 AND bar_time=?', ((T+timedelta(minutes=2)).isoformat(),))
    db.commit(); live(db,'ohlcv_cache',T)
    result = rescore(db)
    assert result.skipped == {'insufficient_range': 1}
    assert db.execute('SELECT COUNT(*) FROM ohlcv_slices WHERE gap_reason IS NOT NULL').fetchone()[0] == 0


def test_current_pending_and_event_rows_are_untouched(db):
    from agentic_fx.store.signal_rescore import rescore
    add(db,1); add(db,2,version=3); add(db,3)
    db.execute("UPDATE signal_shadow SET state='pending_entry', result_code=NULL WHERE id=3")
    db.execute("INSERT INTO ohlcv_slice_sets(id,event_id,pair,range_start,range_end,expected_rows,state,created_at,completed_at,rule_version) VALUES(99,99,'USDJPY',?,?,1,'complete',?,?,1)", (T.isoformat(),(T+timedelta(minutes=1)).isoformat(),T.isoformat(),T.isoformat()))
    db.execute("INSERT INTO ohlcv_slices(set_id,bar_time,source,quality) VALUES(99,?,'x','datafeed_outage_gap')", (T.isoformat(),))
    db.commit(); live(db,'ohlcv_cache',T)
    event = db.execute('SELECT * FROM ohlcv_slices WHERE set_id=99').fetchall()
    result = rescore(db)
    assert result.target == result.rescored == 1
    assert db.execute('SELECT * FROM ohlcv_slices WHERE set_id=99').fetchall() == event
    assert db.execute('SELECT shadow_id FROM signal_score_revisions').fetchall() == [(1,)]


def test_unchanged_result_is_still_revised(db):
    from agentic_fx.store.signal_rescore import rescore
    add(db,1,gap=False)
    db.execute("UPDATE signal_shadow SET result_code='day_close', entry_price=150, entry_at=?, exit_price=150, pnl_pips=0, resolved_at=? WHERE id=1", (T.isoformat(),day_close_deadline(T).isoformat()))
    db.commit()
    result = rescore(db)
    assert result.rescored == 1 and result.changed == {}
    assert db.execute('SELECT result_code FROM signal_score_revisions').fetchone()[0] == 'day_close'


def test_score_help(capsys):
    from agentic_fx.entry import main
    with pytest.raises(SystemExit) as exited:
        main(['score', '--help'])
    assert exited.value.code == 0
    out = capsys.readouterr().out
    assert '--yes' in out and '採点' in out
