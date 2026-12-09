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
