"""依頼の表の作り直し: 行・番号・番号の続き・索引を保ち、途中で落ちても次の起動で終わる。"""
from __future__ import annotations

import sqlite3

import pytest

from agentic_fx.store import db

_OLD_DDL = """
CREATE TABLE supervise_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL CHECK(kind IN ('strategy_stop','policy_add','policy_remove',
                                    'news_source_set')),
  origin TEXT NOT NULL CHECK(origin IN ('supervisor','weekly')),
  state TEXT NOT NULL CHECK(state IN ('waiting','running','done','failed','rejected',
                                      'withdrawn','expired','invalidated','unknown')),
  target_key TEXT NOT NULL,
  target_json TEXT NOT NULL,
  snapshot_json TEXT NOT NULL,
  body TEXT,
  reason_text TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  decided_at TEXT, decided_by TEXT,
  decided_via TEXT CHECK(decided_via IN ('mcp','discord')),
  finished_at TEXT,
  outcome TEXT,
  week TEXT, name TEXT, content_hash TEXT, generation TEXT
);
CREATE UNIQUE INDEX ix_supervise_requests_waiting
  ON supervise_requests(target_key) WHERE state='waiting';
CREATE UNIQUE INDEX ix_supervise_requests_weekly
  ON supervise_requests(week, name, content_hash, generation) WHERE origin='weekly';
CREATE TABLE supervise_tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT, bucket TEXT NOT NULL, at TEXT NOT NULL);
"""


def _insert(conn, request_id, kind="policy_add", state="done", key=None):
    conn.execute(
        "INSERT INTO supervise_requests (id,kind,origin,state,target_key,target_json,"
        "snapshot_json,body,reason_text,created_at,expires_at) "
        "VALUES (?,?,'supervisor',?,?,'{}','{}',?,'r','c','e')",
        (request_id, kind, state, key or f"k{request_id}", f"body{request_id}"))


# ニュース源の追加までを受け、設定の反映を知らない形
_NEWS_DDL = _OLD_DDL.replace("'news_source_set'", "'news_source_set','news_source_add'")


_SETTINGS_DDL = _NEWS_DDL.replace("'news_source_add'", "'news_source_add','settings_apply'")

_current = {"ddl": _OLD_DDL}


@pytest.fixture(params=[_OLD_DDL, _NEWS_DDL, _SETTINGS_DDL], ids=["before_news", "before_settings", "before_replace"], autouse=True)
def old_ddl(request, monkeypatch):
    monkeypatch.setitem(_current, "ddl", request.param)


def _old_db(path, *, rows=True, sequence=None):
    conn = sqlite3.connect(path)
    conn.executescript(_current["ddl"])
    if rows:
        _insert(conn, 3)
        _insert(conn, 7, state="waiting", key="same")
    if sequence is not None:
        conn.execute("DELETE FROM sqlite_sequence WHERE name='supervise_requests'")
        conn.execute("INSERT INTO sqlite_sequence VALUES ('supervise_requests',?)",
                     (sequence,))
    conn.execute("INSERT INTO supervise_tasks (bucket, at) VALUES ('backlog','a')")
    conn.commit()
    conn.close()


def _rows(conn):
    """作り直しで足す列は、元の行では必ず空。"""
    rows = [dict(row) for row in conn.execute("SELECT * FROM supervise_requests ORDER BY id")]
    assert all(row.pop(name, None) is None for row in rows for name in ("stage", "detail_json"))
    return rows


def _indexes(conn):
    return {row["name"] for row in conn.execute("PRAGMA index_list(supervise_requests)")}


def _next_id(conn):
    _insert(conn, None, kind="settings_apply")
    return conn.execute("SELECT MAX(id) FROM supervise_requests").fetchone()[0]


def _check_migrated(conn, before, next_id):
    assert _rows(conn) == before
    assert _indexes(conn) >= {"ix_supervise_requests_waiting", "ix_supervise_requests_weekly"}
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, 100, state="waiting", key="same")
    assert _next_id(conn) == next_id
    assert [row["name"] for row in conn.execute("PRAGMA table_info(supervise_tasks)")] == [
        "id", "bucket", "at", "job_id", "outcome", "request_id"]
    assert conn.execute("SELECT bucket, at, job_id FROM supervise_tasks").fetchone()[0] == (
        "backlog")


def test_the_old_table_is_rebuilt_without_losing_rows_numbers_or_indexes(tmp_path):
    path = tmp_path / "old.db"
    _old_db(path, sequence=20)
    conn = db.connect(path)
    before = _rows(conn)

    db.init_db(conn)
    _check_migrated(conn, before, 21)

    conn.commit()
    db.init_db(conn)
    assert conn.execute("SELECT COUNT(*) FROM supervise_requests").fetchone()[0] == 3


def test_an_empty_old_table_keeps_its_sequence(tmp_path):
    path = tmp_path / "old.db"
    _old_db(path, rows=False, sequence=5)
    conn = db.connect(path)
    db.init_db(conn)
    assert _next_id(conn) == 6


def test_a_rebuild_cut_short_leaves_the_old_table_and_finishes_next_time(tmp_path):
    path = tmp_path / "old.db"
    _old_db(path)
    conn = db.connect(path)
    before = _rows(conn)

    def cut(action, arg1, arg2, *_):
        # 写した後、旧い表を落とすところで落とす
        if action == sqlite3.SQLITE_DROP_TABLE and arg1 == "supervise_requests":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(cut)
    with pytest.raises(sqlite3.DatabaseError):
        db.init_db(conn)
    conn.close()

    conn = db.connect(path)
    assert _rows(conn) == before
    assert not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='supervise_requests_new'").fetchone()
    db.init_db(conn)
    _check_migrated(conn, before, 8)


def test_a_new_database_accepts_the_new_kind_and_is_not_rebuilt(tmp_path):
    conn = db.connect(tmp_path / "new.db")
    db.init_db(conn)
    seen: list[str] = []
    conn.set_trace_callback(seen.append)
    db.init_db(conn)
    conn.set_trace_callback(None)
    assert not any("supervise_requests_new" in statement for statement in seen)
    assert _next_id(conn) == 1


def test_two_processes_that_add_the_same_column_both_finish(tmp_path):
    first, second = db.connect(tmp_path / "a.db"), db.connect(tmp_path / "a.db")
    first.execute("CREATE TABLE t (id INTEGER)")

    class Late:
        """列が無いと見た直後に、もう一方が足す。"""
        def execute(self, sql, *args):
            rows = second.execute(sql, *args) if not sql.startswith("ALTER") else None
            if rows is None:
                first.execute("ALTER TABLE t ADD COLUMN extra TEXT")
                return second.execute(sql, *args)
            return rows

    db._ensure_column(Late(), "t", "extra", "extra TEXT")

    assert [r["name"] for r in second.execute("PRAGMA table_info(t)")] == ["id", "extra"]
    with pytest.raises(sqlite3.OperationalError):
        db._ensure_column(second, "missing_table", "extra", "extra TEXT")
    first.close()
    second.close()
