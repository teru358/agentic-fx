"""commit を拒否できる接続 (未確定の書込みを後続の処理に確定させない)。"""
import sqlite3

import pytest

from agentic_fx.store.db import GuardedConnection, connect


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "g.db")
    assert isinstance(c, GuardedConnection)
    c.execute("CREATE TABLE t (a INTEGER)")
    c.commit()
    return c


def _count(path):
    r = sqlite3.connect(path)
    try:
        return r.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    finally:
        r.close()


@pytest.mark.parametrize("how", ["commit", "with", "commit_sql", "end_sql",
                                 "script"])
def test_blocked_connection_refuses_every_commit_form(tmp_path, conn, how):
    conn.execute("INSERT INTO t VALUES (1)")
    conn.block_commit("residual")
    assert conn.commit_blocked
    with pytest.raises(sqlite3.OperationalError, match="commit refused"):
        if how == "commit":
            conn.commit()
        elif how == "with":
            with conn:
                conn.execute("INSERT INTO t VALUES (2)")
        elif how == "commit_sql":
            conn.execute("COMMIT")
        elif how == "end_sql":
            conn.execute(" end transaction")
        else:
            conn.executescript("INSERT INTO t VALUES (3);")
    assert _count(tmp_path / "g.db") == 0
    assert conn.in_transaction


def test_rollback_is_always_allowed_and_unblock_restores_commit(tmp_path, conn):
    conn.execute("INSERT INTO t VALUES (1)")
    conn.block_commit("residual")
    conn.rollback()
    assert not conn.in_transaction
    conn.unblock_commit()
    assert not conn.commit_blocked
    with conn:
        conn.execute("INSERT INTO t VALUES (2)")
    assert _count(tmp_path / "g.db") == 1


def test_with_block_exception_still_rolls_back_while_blocked(tmp_path, conn):
    conn.block_commit("residual")
    with pytest.raises(ValueError):
        with conn:
            conn.execute("INSERT INTO t VALUES (1)")
            raise ValueError("x")
    assert not conn.in_transaction


def _leave_open(conn, value=1):
    conn.execute(f"INSERT INTO t VALUES ({value})")
    conn.block_commit("residual")


def _assert_kept(conn, path):
    assert conn.in_transaction
    assert _count(path) == 0


_REFUSED_FORMS = {
    "commit": lambda c: c.commit(),
    "with": lambda c: c.__exit__(None, None, None),
    "commit_sql": lambda c: c.execute("COMMIT"),
    "end_sql": lambda c: c.execute("END"),
    "comment_commit": lambda c: c.execute("/* c */ COMMIT"),
    "semicolon_commit": lambda c: c.execute(";COMMIT"),
    "lower_spaced": lambda c: c.execute("  commit  "),
    "cursor_commit": lambda c: c.cursor().execute("COMMIT"),
    "cursor_script": lambda c: c.cursor().executescript("SELECT 1;"),
    "conn_script": lambda c: c.executescript("SELECT 1;"),
    "executemany": lambda c: c.executemany("COMMIT", [()]),
    "isolation_none": lambda c: setattr(c, "isolation_level", None),
    "autocommit": lambda c: setattr(c, "autocommit", True),
}


@pytest.mark.parametrize("how", sorted(_REFUSED_FORMS))
def test_every_commit_form_is_refused_and_leaves_the_transaction(
        tmp_path, conn, how):
    _leave_open(conn)
    with pytest.raises(sqlite3.Error):
        _REFUSED_FORMS[how](conn)
    _assert_kept(conn, tmp_path / "g.db")
    conn.unblock_commit()
    conn.commit()
    assert _count(tmp_path / "g.db") == 1


def test_outermost_savepoint_release_is_refused(tmp_path, conn):
    conn.isolation_level = None
    conn.execute("SAVEPOINT a")
    conn.execute("INSERT INTO t VALUES (1)")
    conn.block_commit("residual")
    with pytest.raises(sqlite3.Error):
        conn.execute("RELEASE a")
    assert conn.in_transaction
    assert _count(tmp_path / "g.db") == 0
    conn.rollback()
    assert _count(tmp_path / "g.db") == 0


def test_inner_savepoint_release_is_refused_and_outer_stays(tmp_path, conn):
    conn.execute("INSERT INTO t VALUES (1)")  # BEGIN が暗黙に入る
    conn.execute("SAVEPOINT inner_sp")
    conn.execute("INSERT INTO t VALUES (2)")
    conn.block_commit("residual")
    with pytest.raises(sqlite3.Error):
        conn.execute("RELEASE inner_sp")
    assert conn.in_transaction
    assert _count(tmp_path / "g.db") == 0
    conn.execute("ROLLBACK TO inner_sp")  # ROLLBACK TO は許す
    conn.rollback()
    assert _count(tmp_path / "g.db") == 0


def test_commit_prepared_before_blocking_is_refused_after(tmp_path, conn):
    for _ in range(3):  # statement cache に COMMIT を載せる
        conn.execute("INSERT INTO t VALUES (9)")
        conn.execute("COMMIT")
        conn.execute("DELETE FROM t")
        conn.execute("COMMIT")
    _leave_open(conn)
    with pytest.raises(sqlite3.Error):
        conn.execute("COMMIT")
    with pytest.raises(sqlite3.Error):
        conn.cursor().execute("COMMIT")
    _assert_kept(conn, tmp_path / "g.db")


def test_unblocked_connection_has_no_authorizer_and_commits(tmp_path, conn):
    seen = []
    conn.set_authorizer(lambda *a: seen.append(a) or sqlite3.SQLITE_OK)
    conn.execute("SELECT 1")
    assert seen
    conn.set_authorizer(None)
    seen.clear()
    conn.execute("SELECT 1")
    assert not seen
    conn.execute("INSERT INTO t VALUES (1)")
    conn.cursor().execute("/* c */ COMMIT")
    assert _count(tmp_path / "g.db") == 1


def _read_only(action, *_):
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ,
               sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
    return sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY


def test_user_authorizer_composes_with_the_block(tmp_path, conn):
    _leave_open(conn)
    conn.set_authorizer(_read_only)       # 拒否中に利用者が入れる
    assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1
    with pytest.raises(sqlite3.Error):
        conn.execute("INSERT INTO t VALUES (2)")   # 利用者の拒否が効く
    conn.set_authorizer(None)             # 利用者が外しても拒否は残る
    with pytest.raises(sqlite3.Error):
        conn.cursor().execute("COMMIT")
    _assert_kept(conn, tmp_path / "g.db")
    conn.unblock_commit()
    conn.set_authorizer(_read_only)       # 解除後は利用者の authorizer だけ
    with pytest.raises(sqlite3.Error):
        conn.execute("INSERT INTO t VALUES (3)")
    assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1
    conn.set_authorizer(None)
    conn.commit()
    assert _count(tmp_path / "g.db") == 1


def test_block_inside_read_only_authorizer_then_unblock_restores_it(
        tmp_path, conn):
    conn.set_authorizer(_read_only)
    conn.block_commit("residual")
    conn.unblock_commit()
    with pytest.raises(sqlite3.Error):
        conn.execute("INSERT INTO t VALUES (1)")
    conn.set_authorizer(None)
    conn.execute("INSERT INTO t VALUES (1)")
    conn.commit()
    assert _count(tmp_path / "g.db") == 1


def test_refused_mode_change_leaves_the_attributes_unchanged(tmp_path, conn):
    level, auto = conn.isolation_level, conn.autocommit
    _leave_open(conn)
    with pytest.raises(sqlite3.Error):
        conn.isolation_level = None
    with pytest.raises(sqlite3.Error):
        conn.autocommit = True
    assert (conn.isolation_level, conn.autocommit) == (level, auto)


@pytest.mark.parametrize("blocked", [False, True])
def test_a_user_read_only_authorizer_denies_rollback_too(tmp_path, conn, blocked):
    conn.execute("INSERT INTO t VALUES (1)")
    if blocked:
        conn.block_commit("residual")
    conn.set_authorizer(_read_only)
    with pytest.raises(sqlite3.Error):
        conn.execute("ROLLBACK")
    with pytest.raises(sqlite3.Error):
        conn.rollback()
    assert conn.in_transaction            # guard ではなく利用者の制約で残る
    conn.set_authorizer(None)
    conn.rollback()
    assert not conn.in_transaction
    assert _count(tmp_path / "g.db") == 0
