import sqlite3

import pytest

from agentic_fx.store.db import connect, init_db
from agentic_fx.store import weekly_review as wr
from tests.store.test_weekly_review_store import week, strategy


def test_excess_is_stored_with_week(tmp_path):
    conn = connect(tmp_path / 'test.db')
    init_db(conn)
    row = strategy(excess_value=0.08, excess_low=-0.01, excess_high=0.12,
                   excess_count=35, excess_reason=None)
    wr.commit_week(conn, week(), [row], [])
    saved = wr.strategies_of(conn, week().week)[0]
    assert (saved['excess_value'], saved['excess_low'], saved['excess_high'],
            saved['excess_count'], saved['excess_reason']) == (0.08, -0.01, 0.12, 35, None)
    conn.close()


# 上乗せの列を持つ前の表の定義
_OLD_TABLE = """
CREATE TABLE strategy_review_weekly (
  week TEXT NOT NULL REFERENCES review_weeks(week),
  name TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  generation_source INTEGER NOT NULL,
  generation_op_id INTEGER NOT NULL,
  generation_started_at TEXT,
  state TEXT NOT NULL CHECK(state IN ('ok','undetermined','failed')),
  state_reason TEXT,
  first_decided_at TEXT,
  n INTEGER NOT NULL DEFAULT 0,
  wins INTEGER NOT NULL DEFAULT 0,
  losses INTEGER NOT NULL DEFAULT 0,
  flats INTEGER NOT NULL DEFAULT 0,
  r_profit REAL NOT NULL DEFAULT 0,
  r_loss REAL NOT NULL DEFAULT 0,
  series_json TEXT NOT NULL DEFAULT '{}',
  holes_json TEXT NOT NULL DEFAULT '{}',
  decisions_json TEXT NOT NULL DEFAULT '{}',
  concentration_json TEXT NOT NULL DEFAULT '{}',
  short_term_json TEXT NOT NULL DEFAULT '{}',
  approval_json TEXT,
  sign TEXT NOT NULL CHECK(sign IN
    ('indeterminate','insufficient','stop_candidate','near_zero','above_floor')),
  reasons_json TEXT NOT NULL DEFAULT '[]',
  PRIMARY KEY(week, name, content_hash, generation_source, generation_op_id)
)
"""
_NEW_COLUMNS = ('excess_value', 'excess_low', 'excess_high', 'excess_count', 'excess_reason')


def _shape(conn):
    return ([tuple(r) for r in conn.execute('PRAGMA table_info(strategy_review_weekly)')],
            [tuple(r) for r in conn.execute('SELECT * FROM strategy_review_weekly')])


def test_old_rows_migrate_unmeasured_and_twice_is_idempotent(tmp_path, monkeypatch):
    conn = connect(tmp_path / 'old.db')
    init_db(conn)
    conn.execute('DROP TABLE strategy_review_weekly')
    conn.execute(_OLD_TABLE)
    assert not set(_NEW_COLUMNS) & {r[1] for r in conn.execute(
        'PRAGMA table_info(strategy_review_weekly)')}
    with monkeypatch.context() as patch:
        patch.setattr(wr, 'RULE_VERSION', 2)
        wr._insert_week(conn, week())
    conn.execute(
        "INSERT INTO strategy_review_weekly (week, name, content_hash, generation_source, "
        "generation_op_id, state, n, sign) VALUES (?,'s1','h',0,1,'ok',31,'above_floor')",
        (week().week,))
    conn.commit()
    init_db(conn)
    once = _shape(conn)
    init_db(conn)
    assert _shape(conn) == once
    saved = wr.strategies_of(conn, week().week)[0]
    assert (saved['n'], saved['sign'], saved['rule_version']) == (31, 'above_floor', 2)
    assert all(saved[name] is None for name in _NEW_COLUMNS)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute('UPDATE strategy_review_weekly SET excess_value=1')
    conn.close()
