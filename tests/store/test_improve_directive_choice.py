"""指示に選んだ backend・モデルと、回の前の確認の不合格の記録。"""
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.store import db
from agentic_fx.store import improve_directives as store

NOW = datetime(2030, 1, 5, 3, 0, tzinfo=timezone.utc)


@pytest.fixture
def conn(tmp_path):
    connection = db.connect(tmp_path / "agentic.db")
    db.init_db(connection)
    yield connection
    connection.close()


def _create(conn, **chosen) -> int:
    with store.transaction(conn):
        return store.create(conn, objective="x", deadline_at=NOW + timedelta(days=1),
                            max_runs=3, now=NOW, **chosen)


def test_the_choice_is_kept_with_the_directive(conn):
    assert store.choice(conn, _create(conn, backend="claude", model="sonnet")) == (
        "claude", "sonnet")


def test_a_directive_without_a_choice_follows_the_settings(conn):
    assert store.choice(conn, _create(conn)) is None


@pytest.mark.parametrize("chosen", [{"backend": "claude"}, {"model": "sonnet"}])
def test_half_a_choice_is_not_stored(conn, chosen):
    with pytest.raises(ValueError):
        _create(conn, **chosen)
    assert store.latest(conn) is None


def test_a_failed_check_advances_seq_without_using_a_run(conn):
    directive_id = _create(conn, backend="claude", model="sonnet")
    before = store.seq(conn)
    with store.transaction(conn):
        assert store.record_check_failure(conn, directive_id, "model_check_failed")
    row = store.get(conn, directive_id)
    assert (row["check_failures"], row["check_failure"]) == (1, "model_check_failed")
    assert store.seq(conn) == before + 1
    assert store.runs(conn, directive_id) == []


def test_a_failed_check_is_not_written_to_an_ended_directive(conn):
    directive_id = _create(conn, backend="claude", model="sonnet")
    with store.transaction(conn):
        store.cancel(conn, directive_id, NOW)
        before = store.seq(conn)
        assert not store.record_check_failure(conn, directive_id, "model_check_failed")
    assert store.seq(conn) == before


def test_an_old_table_gains_the_columns_and_keeps_its_rows(tmp_path):
    connection = db.connect(tmp_path / "old.db")
    db.init_db(connection)
    fresh = [tuple(row)[1:] for row in connection.execute(
        "PRAGMA table_info(improve_directives)")]
    _create(connection)
    for column in ("backend", "model", "check_failures", "check_failure", "idle_limit"):
        connection.execute(f"ALTER TABLE improve_directives DROP COLUMN {column}")
    connection.commit()
    db.init_db(connection)
    assert [tuple(row)[1:] for row in connection.execute(
        "PRAGMA table_info(improve_directives)")] == fresh
    row = store.latest(connection)
    assert (row["objective"], row["backend"], row["check_failures"]) == ("x", None, 0)
    assert store.seq(connection) == 1
    connection.close()
