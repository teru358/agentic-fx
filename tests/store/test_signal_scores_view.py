"""採点のやり直しの表と、集計が読む view。"""
from __future__ import annotations

import sqlite3

import pytest

from agentic_fx.store import db


def _conn(tmp_path):
    conn = db.connect(tmp_path / "a.db")
    db.init_db(conn)
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute(
        "INSERT INTO signal_shadow (id,decision_id,signal_id,decision,actor,state,result_code,"
        "pip_size,spread_pips,spread_source,rule_version,created_at,updated_at,insufficient_reason)"
        " VALUES (1,1,1,'accept','llm','resolved','data_insufficient',.01,1,'quote',2,'c','u','x')")
    return conn


def _revise(conn, version, pnl):
    conn.execute(
        "INSERT INTO signal_score_revisions (shadow_id,rule_version,state,result_code,entry_price,"
        "entry_at,exit_price,pnl_pips,resolved_at,gap_bars,gap_longest,computed_at) "
        "VALUES (1,?,'resolved','tp',150,'e',151,?,'r',2,1,'n')", (version, pnl))


def _score(conn):
    return dict(conn.execute("SELECT * FROM signal_scores").fetchone())


def test_the_original_score_is_read_until_a_newer_revision_exists(tmp_path):
    conn = _conn(tmp_path)
    assert _score(conn)["result_code"] == "data_insufficient"
    _revise(conn, 2, 1.0)                 # 元と同じ版は選ばない
    assert _score(conn)["rule_version"] == 2 and _score(conn)["pnl_pips"] is None
    _revise(conn, 3, 100.0)
    _revise(conn, 4, 90.0)
    got = _score(conn)
    assert (got["result_code"], got["pnl_pips"], got["rule_version"]) == ("tp", 90.0, 4)
    assert (got["gap_bars"], got["gap_longest"], got["insufficient_reason"]) == (2, 1, None)
    assert got["updated_at"] == "u"
    assert conn.execute("SELECT result_code FROM signal_shadow").fetchone()[0] == "data_insufficient"


def test_one_revision_per_version_and_the_shape_is_checked(tmp_path):
    conn = _conn(tmp_path)
    _revise(conn, 3, 1.0)
    with pytest.raises(sqlite3.IntegrityError):
        _revise(conn, 3, 2.0)
    with pytest.raises(sqlite3.IntegrityError):       # 理由の無いデータ不足
        conn.execute("INSERT INTO signal_score_revisions (shadow_id,rule_version,state,result_code,"
                     "gap_bars,gap_longest,computed_at) "
                     "VALUES (1,4,'resolved','data_insufficient',0,0,'n')")


def test_an_older_database_gets_the_columns_and_the_view_once(tmp_path):
    conn = _conn(tmp_path)
    conn.execute("DROP VIEW signal_scores")
    conn.execute("DROP TABLE signal_score_revisions")
    for table, column in (("signal_shadow", "insufficient_reason"), ("signal_shadow", "gap_bars"),
                          ("signal_shadow", "gap_longest"), ("ohlcv_slices", "gap_reason")):
        conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    conn.commit()
    db.init_db(conn)
    assert _score(conn)["result_code"] == "data_insufficient"
    before = conn.execute("PRAGMA schema_version").fetchone()[0]
    db.init_db(conn)
    assert conn.execute("PRAGMA schema_version").fetchone()[0] == before


def test_stale_view_is_replaced(tmp_path):
    conn = _conn(tmp_path)
    conn.execute('DROP VIEW signal_scores')
    conn.execute('CREATE VIEW signal_scores AS SELECT id FROM signal_shadow')
    conn.commit()
    db.init_db(conn)
    _revise(conn, 3, 5)
    assert _score(conn)['pnl_pips'] == 5
