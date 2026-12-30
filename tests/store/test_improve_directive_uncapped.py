"""指示の回数の上限なし、空回りの停止、旧い表からの作り直し。"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.store import db as db_mod
from agentic_fx.store import improve_directives as store
from agentic_fx.store import missions

NOW = datetime(2026, 10, 25, 3, 0, tzinfo=timezone.utc)
DEADLINE = NOW + timedelta(days=1)

OLD_DDL = """
CREATE TABLE improve_directives (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  state TEXT NOT NULL CHECK(state IN ('active','ended')),
  end_reason TEXT CHECK(end_reason IN ('used_up','deadline','consecutive_failures',
                                       'resource_exhausted','cancelled')),
  objective TEXT NOT NULL,
  created_at TEXT NOT NULL,
  deadline_at TEXT NOT NULL,
  ended_at TEXT,
  max_runs INTEGER NOT NULL CHECK(max_runs BETWEEN 1 AND 24),
  backend TEXT,
  model TEXT,
  check_failures INTEGER NOT NULL DEFAULT 0,
  check_failure TEXT
);
CREATE UNIQUE INDEX ix_improve_directives_active
  ON improve_directives(state) WHERE state='active';
CREATE TABLE improve_directive_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  directive_id INTEGER NOT NULL REFERENCES improve_directives(id),
  no INTEGER NOT NULL,
  state TEXT NOT NULL
    CHECK(state IN ('reserved','running','completed','failed','interrupted')),
  mission_id INTEGER REFERENCES missions(id),
  started_at TEXT NOT NULL,
  finished_at TEXT,
  failure TEXT,
  UNIQUE(directive_id, no)
);
"""


@pytest.fixture
def conn(tmp_path):
    connection = db_mod.connect(tmp_path / "afx.db")
    db_mod.init_db(connection, root=tmp_path)
    yield connection
    connection.close()


def _create(conn, *, max_runs=None, deadline=DEADLINE, idle_limit=None):
    with store.transaction(conn):
        return store.create(conn, objective="o", deadline_at=deadline, max_runs=max_runs, now=NOW, idle_limit=idle_limit)


def _run(conn, directive_id, *, state="completed", idle=None, failure=None):
    with store.transaction(conn):
        reservation, reason = store.reserve(conn, directive_id, NOW)
    assert reason is None, reason
    with store.transaction(conn):
        ended = store.finish_run(conn, reservation.run_id, state=state, failure=failure,
                                 now=NOW, idle=idle)
    return reservation, ended


def test_a_directive_without_a_limit_goes_past_24_runs(conn):
    directive_id = _create(conn)
    for _ in range(30):
        reservation, ended = _run(conn, directive_id, idle=False)
        assert (reservation.remaining_runs, ended) == (None, None)
    assert len(store.runs(conn, directive_id)) == 30


def test_five_idle_runs_in_a_row_end_an_unlimited_directive(conn):
    directive_id = _create(conn, idle_limit=5)
    ends = [_run(conn, directive_id, idle=True)[1] for _ in range(5)]
    assert ends == [None] * 4 + ["idle_runs"]
    assert store.get(conn, directive_id)["end_reason"] == "idle_runs"


@pytest.mark.parametrize("state", ["failed", "interrupted"])
def test_a_failed_run_neither_counts_nor_resets_the_idle_streak(conn, state):
    directive_id = _create(conn, idle_limit=5)
    for _ in range(4):
        _run(conn, directive_id, idle=True)
    assert _run(conn, directive_id, state=state, failure=state)[1] is None
    assert _run(conn, directive_id, idle=True)[1] == "idle_runs"


@pytest.mark.parametrize("idle", [False, None])
def test_a_run_that_is_not_known_to_be_idle_restarts_the_streak(conn, idle):
    directive_id = _create(conn, idle_limit=5)
    for _ in range(4):
        _run(conn, directive_id, idle=True)
    assert _run(conn, directive_id, idle=idle)[1] is None
    assert [_run(conn, directive_id, idle=True)[1] for _ in range(4)] == [None] * 4


def test_without_an_idle_limit_only_the_run_count_stops_a_directive(conn):
    directive_id = _create(conn, max_runs=8)
    ends = [_run(conn, directive_id, idle=True)[1] for _ in range(8)]
    assert ends == [None] * 7 + ["used_up"]


def test_the_notice_of_an_unlimited_directive_has_no_remaining_count(conn):
    directive_id = _create(conn)
    mission_id = missions.start(conn, "improve", "local", "m", NOW)
    with store.transaction(conn):
        reservation, _ = store.reserve(conn, directive_id, NOW)
        store.bind_mission(conn, reservation.run_id, mission_id)
    assert store.notice_fields(conn, mission_id) == {
        "directive_remaining_runs": None,
        "directive_deadline_epoch": int(DEADLINE.timestamp())}


def test_the_limit_of_a_directive_is_1_to_1000_or_none(conn):
    for bad in (0, 1001):
        with pytest.raises(sqlite3.IntegrityError):
            _create(conn, max_runs=bad)
    _create(conn, max_runs=1000)


# ------------------------------------------------------------------ 作り直し

def _old_database(tmp_path):
    conn = db_mod.connect(tmp_path / "afx.db")
    db_mod.init_db(conn, root=tmp_path)
    conn.executescript(
        "DROP TABLE improve_directive_runs; DROP TABLE improve_directives;" + OLD_DDL)
    mission_id = missions.start(conn, "improve", "local", "m", NOW)
    for directive_id, state, reason, max_runs in (
            (3, "ended", "used_up", 2), (7, "active", None, 24)):
        conn.execute(
            "INSERT INTO improve_directives (id, state, end_reason, objective, created_at, "
            "deadline_at, max_runs, backend, model, check_failures, check_failure) "
            "VALUES (?,?,?,?,?,?,?,'codex','m',1,'x')",
            (directive_id, state, reason, f"o{directive_id}", NOW.isoformat(),
             DEADLINE.isoformat(), max_runs))
    conn.execute(
        "INSERT INTO improve_directive_runs (directive_id, no, state, mission_id, started_at, "
        "finished_at, failure) VALUES (3,1,'failed',?,?,?,'timeout')",
        (mission_id, NOW.isoformat(), NOW.isoformat()))
    # 消した指示の番号を使い回さないこと
    conn.execute("UPDATE sqlite_sequence SET seq=11 WHERE name='improve_directives'")
    conn.commit()
    return conn


def _rows(conn, table):
    return [dict(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY id")]


def _table_sql(conn, name):
    return conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()[0]


def test_an_old_table_is_rebuilt_without_losing_anything(tmp_path):
    conn = _old_database(tmp_path)
    directives = _rows(conn, "improve_directives")
    runs = _rows(conn, "improve_directive_runs")

    db_mod.init_db(conn, root=tmp_path)

    assert _rows(conn, "improve_directives") == [{**r, "idle_limit": None} for r in directives]
    assert _rows(conn, "improve_directive_runs") == [{**r, "idle": None} for r in runs]
    assert "REFERENCES improve_directives(id)" in _table_sql(conn, "improve_directive_runs")
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO improve_directive_runs (directive_id, no, state, started_at) "
                     "VALUES (99,1,'completed','x')")
    conn.rollback()
    with pytest.raises(sqlite3.IntegrityError):  # 有効な指示は 1 件の索引
        _create(conn)
    with store.transaction(conn):
        store.cancel(conn, 7, NOW)
    assert _create(conn) == 12
    conn.execute("UPDATE improve_directives SET end_reason='idle_runs' WHERE id=3")
    conn.commit()
    conn.close()


def test_the_rebuild_runs_only_once(tmp_path):
    conn = _old_database(tmp_path)
    db_mod.init_db(conn, root=tmp_path)
    before = conn.execute("SELECT name, rootpage, sql FROM sqlite_master ORDER BY name").fetchall()
    db_mod.init_db(conn, root=tmp_path)
    after = conn.execute("SELECT name, rootpage, sql FROM sqlite_master ORDER BY name").fetchall()
    assert [tuple(r) for r in after] == [tuple(r) for r in before]
    conn.close()


def test_a_rebuild_that_dies_leaves_the_old_table(tmp_path, monkeypatch):
    conn = _old_database(tmp_path)
    directives = _rows(conn, "improve_directives")
    with monkeypatch.context() as patch:
        patch.setattr(db_mod, "_IMPROVE_DIRECTIVE_INDEXES", ("CREATE INDEX broken(",))
        with pytest.raises(sqlite3.OperationalError):
            db_mod._rebuild_improve_directives(conn)
    assert _rows(conn, "improve_directives") == directives
    assert "BETWEEN 1 AND 24" in _table_sql(conn, "improve_directives")
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    db_mod.init_db(conn, root=tmp_path)
    assert _rows(conn, "improve_directives") == [{**r, "idle_limit": None} for r in directives]
    assert "BETWEEN 1 AND 1000" in _table_sql(conn, "improve_directives")
    conn.close()


def test_idle_limit_optional_and_independent(conn):
    directive_id = _create(conn)
    assert [_run(conn, directive_id, idle=True)[1] for _ in range(20)] == [None] * 20
    with store.transaction(conn):
        store.cancel(conn, directive_id, NOW)
    directive_id = _create(conn, max_runs=8, idle_limit=3)
    assert [_run(conn, directive_id, idle=True)[1] for _ in range(3)] == [None, None, "idle_runs"]


def test_rebuild_preserves_existing_idle_limit_and_sequence(tmp_path):
    conn = _old_database(tmp_path)
    conn.execute("ALTER TABLE improve_directives ADD COLUMN idle_limit INTEGER CHECK(idle_limit BETWEEN 1 AND 1000)")
    conn.execute("UPDATE improve_directives SET idle_limit=3 WHERE id=7")
    conn.commit()
    before = _rows(conn, "improve_directives")
    db_mod.init_db(conn, root=tmp_path)
    assert _rows(conn, "improve_directives") == before
    assert conn.execute("SELECT seq FROM sqlite_sequence WHERE name='improve_directives'").fetchone()[0] == 11
    db_mod.init_db(conn, root=tmp_path)
    assert _rows(conn, "improve_directives") == before
    conn.close()


def test_the_column_is_added_to_a_table_that_needs_no_rebuild(tmp_path):
    connection = db_mod.connect(tmp_path / "current.db")
    connection.executescript(
        OLD_DDL.replace("'cancelled')", "'cancelled','idle_runs')")
        .replace("INTEGER NOT NULL CHECK(max_runs BETWEEN 1 AND 24)",
                 "INTEGER CHECK(max_runs BETWEEN 1 AND 1000)"))
    connection.execute(
        "INSERT INTO improve_directives (id, state, objective, created_at, deadline_at, max_runs) "
        "VALUES (6,'active','o',?,?,NULL)", (NOW.isoformat(), DEADLINE.isoformat()))
    connection.commit()
    db_mod.init_db(connection, root=tmp_path)
    row = store.latest(connection)
    assert (row["id"], row["state"], row["max_runs"], row["idle_limit"]) == (6, "active", None, None)
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("UPDATE improve_directives SET idle_limit=0")
    connection.close()
