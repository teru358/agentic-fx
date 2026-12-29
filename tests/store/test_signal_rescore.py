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
    end = end or day_close_deadline(T, timedelta(minutes=15))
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
        source = 'mt5' if table == 'ohlcv_history' else 'mt5-live'
        c.execute(f"INSERT INTO {table}(symbol,interval,source,bar_time,open,high,low,close,volume) VALUES('USDJPY','1m',?,?,150,150,150,150,1)", (source, at.isoformat()))
    c.commit()


def test_rescore_idempotent_and_original_preserved(db):
    from agentic_fx.store.signal_rescore import rescore
    add(db,1); add(db,2,gap=False,version=2)
    live(db,'ohlcv_cache',T); live(db,'ohlcv_cache',T+timedelta(minutes=2))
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
    add(db,1); live(db,'ohlcv_cache',T); live(db,table,T+timedelta(minutes=1))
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
    args = ['--root', str(tmp_path), 'history', 'rescore']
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
    args = ['--root', str(tmp_path), 'history', 'rescore']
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
    db.execute("UPDATE signal_shadow SET result_code='day_close', entry_price=150, entry_at=?, exit_price=150, pnl_pips=0, resolved_at=? WHERE id=1", (T.isoformat(),day_close_deadline(T, timedelta(minutes=15)).isoformat()))
    db.commit()
    result = rescore(db)
    assert result.rescored == 1 and result.changed == {}
    assert db.execute('SELECT result_code FROM signal_score_revisions').fetchone()[0] == 'day_close'


def test_score_help(capsys):
    from agentic_fx.entry import main
    with pytest.raises(SystemExit) as exited:
        main(['history', 'rescore', '--help'])
    assert exited.value.code == 0
    out = capsys.readouterr().out
    assert '--yes' in out and '採点' in out


def test_gap_between_retained_series_is_unknown(db):
    from agentic_fx.store.signal_rescore import rescore
    add(db, 1)
    live(db, 'ohlcv_history', T - timedelta(days=100))
    live(db, 'ohlcv_cache', T + timedelta(days=20))
    rescore(db)
    assert db.execute('SELECT insufficient_reason FROM signal_scores').fetchone() == ('unknown_gap',)
    assert db.execute("SELECT gap_reason FROM ohlcv_slices WHERE quality='datafeed_outage_gap'").fetchone() == (None,)


def test_missing_database_does_not_create_data_dir(tmp_path):
    from agentic_fx.store.signal_rescore import run_command
    assert run_command(tmp_path, yes=True) == 1
    assert not (tmp_path / 'data').exists()


def test_market_after_deadline_needs_no_bars(db):
    from agentic_fx.store.signal_rescore import rescore
    add(db, 1)
    late = T.replace(hour=21, minute=56)
    db.execute('DELETE FROM ohlcv_slices WHERE set_id=1')
    db.execute('DELETE FROM ohlcv_slice_sets WHERE id=1')
    db.execute('UPDATE signal_decisions SET decided_at=? WHERE id=1', (late.isoformat(),))
    db.commit()
    assert rescore(db).rescored == 1
    assert db.execute('SELECT result_code, gap_bars FROM signal_scores').fetchone() == ('no_fill', 0)


def test_pre_migration_command_dry_run_and_apply(db, tmp_path, capsys):
    from agentic_fx.store.signal_rescore import run_command
    add(db, 1, gap=False)
    db.execute('DROP VIEW signal_scores')
    db.execute('DROP TABLE signal_score_revisions')
    for column in ('insufficient_reason', 'gap_bars', 'gap_longest'):
        db.execute(f'ALTER TABLE signal_shadow DROP COLUMN {column}')
    db.execute('ALTER TABLE ohlcv_slices DROP COLUMN gap_reason')
    db.commit()
    db.close()
    data = tmp_path / 'data'
    data.mkdir()
    (tmp_path / 'test.db').rename(data / 'agentic.db')
    assert run_command(tmp_path, yes=False) == 0
    assert '対象: 1 件' in capsys.readouterr().out
    import sqlite3
    c = sqlite3.connect(data / 'agentic.db')
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='signal_score_revisions'").fetchone()
    c.close()
    assert run_command(tmp_path, yes=True) == 0
    assert 'やり直し: 1 件' in capsys.readouterr().out


def test_error_identifies_shadow_and_rolls_back(db):
    from agentic_fx.store.signal_rescore import rescore
    add(db, 1, gap=False)
    add(db, 2, gap=False)
    db.execute('UPDATE signal_decisions SET decided_at=? WHERE id=2', ('invalid timestamp',))
    db.commit()
    with pytest.raises(RuntimeError, match='id=2'):
        rescore(db)
    assert db.execute('SELECT COUNT(*) FROM signal_score_revisions').fetchone()[0] == 0


def test_expired_conflict_and_z_timestamp(db):
    from agentic_fx.store.signal_rescore import rescore
    add(db, 1)
    db.execute("UPDATE signal_shadow SET state='expired', result_code='no_fill' WHERE id=1")
    db.execute("UPDATE signal_decisions SET decided_at=? WHERE id=1", (T.isoformat().replace('+00:00', 'Z'),))
    db.execute("UPDATE ohlcv_slices SET gap_reason='conflict' WHERE quality='datafeed_outage_gap'")
    db.commit()
    live(db, 'ohlcv_cache', T - timedelta(minutes=1))
    live(db, 'ohlcv_cache', T + timedelta(minutes=2))
    assert rescore(db).rescored == 1
    assert db.execute('SELECT insufficient_reason FROM signal_scores').fetchone() == ('conflict',)
    assert db.execute("SELECT gap_reason FROM ohlcv_slices WHERE quality='datafeed_outage_gap'").fetchone() == ('conflict',)


def test_unrecoverable_set_is_skipped(db):
    from agentic_fx.store.signal_rescore import rescore
    add(db, 1)
    db.execute("UPDATE ohlcv_slice_sets SET state='unrecoverable' WHERE id=1")
    db.commit()
    assert rescore(db).skipped == {'no_bars': 1}


def test_invalid_numeric_payload_is_skipped(db):
    from agentic_fx.store.signal_rescore import rescore
    add(db, 1, payload=json.dumps(dict(direction='long', entry_type='market', stop_loss=-1)))
    assert rescore(db).skipped == {'payload': 1}


def test_transaction_is_immediate(db):
    from agentic_fx.store.signal_rescore import rescore
    statements = []
    db.set_trace_callback(statements.append)
    rescore(db)
    assert any(s.upper() == 'BEGIN IMMEDIATE' for s in statements)


def test_incomplete_slice_is_not_reconstructed(db):
    from agentic_fx.store.signal_rescore import rescore
    add(db, 1, gap=False)
    db.execute('DELETE FROM ohlcv_slices WHERE set_id=1 AND bar_time=?', ((T + timedelta(minutes=1)).isoformat(),))
    db.commit()
    assert rescore(db).skipped == {'insufficient_range': 1}


def test_late_bar_does_not_establish_retention(db):
    from agentic_fx.store.signal_rescore import rescore
    add(db, 1)
    live(db, 'datafeed_late_bars', T)
    live(db, 'datafeed_late_bars', T + timedelta(minutes=2))
    assert rescore(db).rescored == 1
    assert db.execute('SELECT insufficient_reason FROM signal_scores').fetchone() == ('unknown_gap',)


def test_limit_short_range_without_fill_is_skipped(db):
    from agentic_fx.store.signal_rescore import rescore
    payload = json.dumps(dict(direction='long', entry_type='limit', limit_price=140, stop_loss=139))
    add(db, 1, gap=False, payload=payload, end=T + timedelta(minutes=4))
    assert rescore(db).skipped == {'insufficient_range': 1}


def test_purged_complete_set_is_skipped(db):
    from agentic_fx.store.signal_rescore import rescore
    add(db, 1)
    db.execute('UPDATE ohlcv_slice_sets SET purged_at=? WHERE id=1', (T.isoformat(),))
    db.commit()
    assert rescore(db).skipped == {'no_bars': 1}


def test_command_reports_the_broken_score_and_writes_nothing(db, tmp_path, capsys):
    from agentic_fx.entry import main
    from agentic_fx.store.db import connect_readonly
    add(db, 1)
    add(db, 2)
    live(db, 'ohlcv_cache', T)
    db.execute("UPDATE signal_decisions SET decided_at='broken' WHERE id=2")
    db.commit()
    db.close()
    data = tmp_path / 'data'
    data.mkdir()
    (tmp_path / 'test.db').rename(data / 'agentic.db')
    assert main(['--root', str(tmp_path), 'history', 'rescore', '--yes']) == 1
    err = capsys.readouterr().err
    assert '採点 id=2' in err and 'Traceback' not in err
    c = connect_readonly(data / 'agentic.db')
    assert c.execute('SELECT COUNT(*) FROM signal_score_revisions').fetchone()[0] == 0
    c.close()


def test_the_pending_count_matches_what_a_rescore_handles(db):
    from agentic_fx.store.signal_rescore import pending_count, rescore
    for n in (1, 2, 3):
        add(db, n)
    live(db, 'ohlcv_cache', T)
    db.execute("UPDATE signal_shadow SET state='expired', result_code='no_fill' WHERE id=2")
    db.execute("UPDATE ohlcv_slice_sets SET purged_at=? WHERE shadow_id=3", (T.isoformat(),))
    db.commit()
    assert (pending_count(db), pending_count(db, with_bars=True)) == (3, 2)
    result = rescore(db)
    assert (result.target, result.rescored) == (3, 2)
    # 足の無いものは残るが、やり直せるものとしては数えない
    assert (pending_count(db), pending_count(db, with_bars=True)) == (1, 0)


def test_command_reports_a_locked_database(db, tmp_path, capsys, monkeypatch):
    import sqlite3
    from agentic_fx.entry import main
    from agentic_fx.store import signal_rescore
    db.close()
    data = tmp_path / 'data'
    data.mkdir()
    (tmp_path / 'test.db').rename(data / 'agentic.db')

    def locked(conn):
        raise sqlite3.OperationalError('database is locked')

    monkeypatch.setattr(signal_rescore, 'init_db', locked)
    assert main(['--root', str(tmp_path), 'history', 'rescore', '--yes']) == 1
    err = capsys.readouterr().err
    assert 'database is locked' in err and 'Traceback' not in err


@pytest.mark.parametrize('minutes', [5, 45])
def test_rescore_uses_the_saved_range_end_as_the_deadline(db, minutes):
    """期限は採点した時の足の組の終わり。今の設定は読まない。"""
    from agentic_fx.store.signal_rescore import rescore
    end = datetime(2026, 11, 2, 22, 0, tzinfo=timezone.utc) - timedelta(minutes=minutes)
    add(db, 1, gap=False, end=end)
    live(db, 'ohlcv_cache', T)
    assert rescore(db).rescored == 1
    assert db.execute('SELECT result_code, resolved_at FROM signal_score_revisions').fetchone() \
        == ('day_close', end.isoformat())


def test_rescore_keeps_a_stored_no_fill_without_bars(db):
    from agentic_fx.store.signal_rescore import rescore
    add(db, 1)
    db.execute('DELETE FROM ohlcv_slices')
    db.execute('DELETE FROM ohlcv_slice_sets')
    db.execute("UPDATE signal_shadow SET state='expired', result_code='no_fill'")
    db.commit()
    assert rescore(db).rescored == 1
    assert db.execute('SELECT result_code FROM signal_score_revisions').fetchone() == ('no_fill',)


LIMIT_PAYLOAD = json.dumps(dict(direction='long', entry_type='limit', limit_price=150.0,
                                stop_loss=149, take_profit=None))
ROLLOVER = datetime(2026, 11, 2, 22, 0, tzinfo=timezone.utc)


def _unfilled_limit(db, version):
    add(db, 1, gap=False, version=version, end=T + timedelta(hours=4), payload=LIMIT_PAYLOAD)
    db.execute("UPDATE signal_shadow SET state='expired', result_code='no_fill'")
    db.commit()


def _late_filled_limit(db, version):
    """期限より後の 21:57 に約定した行。足の組は約定の足の終わりで切れている。"""
    add(db, 1, gap=False, version=version, end=ROLLOVER - timedelta(minutes=2),
        payload=LIMIT_PAYLOAD)
    db.execute("UPDATE signal_shadow SET result_code='day_close', entry_price=150, entry_at=?, "
               "exit_price=150, pnl_pips=0, resolved_at=?",
               ((ROLLOVER - timedelta(minutes=3)).isoformat(),
                (ROLLOVER - timedelta(minutes=2)).isoformat()))
    db.commit()


def _revision(db):
    return db.execute('SELECT result_code, resolved_at FROM signal_score_revisions').fetchone()


@pytest.mark.parametrize('make', [_unfilled_limit, _late_filled_limit])
def test_a_limit_scored_under_the_fixed_time_is_rescored_five_minutes_before(db, make):
    """版 3 より前の採点は全部 5 分前。保存から戻せない期限にはそれを使う。"""
    from agentic_fx.store.signal_rescore import rescore
    make(db, 2)
    result = rescore(db)
    assert (result.rescored, result.skipped) == (1, {})
    assert _revision(db) == ('day_close', (ROLLOVER - timedelta(minutes=5)).isoformat())


@pytest.mark.parametrize('make', [_unfilled_limit, _late_filled_limit])
def test_a_later_limit_without_a_saved_deadline_is_skipped(db, monkeypatch, make):
    from agentic_fx.store import signal_shadow
    from agentic_fx.store.signal_rescore import rescore
    monkeypatch.setattr(signal_shadow, 'RULE_VERSION', 4)
    make(db, 3)
    result = rescore(db)
    assert result.rescored == 0 and result.skipped == {'deadline_unknown': 1}


@pytest.mark.parametrize('before', [-10, 0, 3, 7])
@pytest.mark.parametrize('kind', ['market', 'limit'])
def test_a_range_end_no_setting_can_choose_is_not_a_deadline(db, before, kind):
    """区切りの後や 5 分刻みでない終わりは、期限として採点に使わない。"""
    from agentic_fx.core import market_hours
    from agentic_fx.store.signal_rescore import rescore
    payload = json.dumps(dict(direction='long', entry_type=kind, stop_loss=149, take_profit=None,
                              limit_price=150 if kind == 'limit' else None))
    add(db, 1, gap=False, payload=payload,
        end=market_hours.next_rollover(T) - timedelta(minutes=before))
    if kind == 'limit':
        db.execute('UPDATE signal_shadow SET entry_price=150,entry_at=? WHERE id=1', (T.isoformat(),))
        db.commit()
    result = rescore(db)
    assert result.rescored == 0 and result.skipped == {'deadline_unknown': 1}
    assert db.execute('SELECT COUNT(*) FROM signal_score_revisions').fetchone()[0] == 0


@pytest.mark.parametrize('kind', ['market', 'limit'])
def test_the_deadline_of_the_former_fixed_boundary_is_still_used(db, kind):
    """冬の旧規則 (21:00 の 5 分前) で採点した行は、その期限のまま採点し直す。"""
    from agentic_fx.core.time_cutover import FIXED_DAY_CLOSE_BEFORE, legacy_next_rollover
    from agentic_fx.store.signal_rescore import rescore
    payload = json.dumps(dict(direction='long', entry_type=kind, stop_loss=149, take_profit=None,
                              limit_price=150 if kind == 'limit' else None))
    end = legacy_next_rollover(T) - FIXED_DAY_CLOSE_BEFORE
    add(db, 1, gap=False, payload=payload, end=end)
    if kind == 'limit':
        db.execute('UPDATE signal_shadow SET entry_price=150,entry_at=? WHERE id=1', (T.isoformat(),))
        db.commit()
    assert rescore(db).rescored == 1
    assert db.execute('SELECT resolved_at FROM signal_score_revisions').fetchone()[0].startswith(
        end.isoformat()[:16])
