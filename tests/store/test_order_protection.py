"""保護の記録の読み書き。水位は後退せず、渡した列だけが変わる。"""
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.store import order_protection as marks
from agentic_fx.store import orders
from agentic_fx.store.db import connect, init_db

T = datetime(2026, 12, 2, 22, 15, tzinfo=timezone.utc)
M = timedelta(minutes=1)


@pytest.fixture
def conn(tmp_path):
    conn = connect(tmp_path / "a.db")
    init_db(conn)
    for _ in range(2):
        orders.insert(conn, pair="USDJPY", direction="long", entry_type="market",
                      horizon="day", status="open", now=T)
    return conn


def test_an_order_without_a_row_has_no_record(conn):
    assert marks.get(conn, 1) is None


def test_only_the_given_fields_change_and_times_come_back_in_utc(conn):
    jst = timezone(timedelta(hours=9))
    marks.advance(conn, 1, now=T, fill_bar_time=T.astimezone(jst), applied_through=T)
    marks.advance(conn, 1, now=T + M, applied_through=T + M, missing_bars=2, missing_from=T)
    row = marks.get(conn, 1)
    assert (row["fill_bar_time"], row["applied_through"], row["missing_bars"],
            row["missing_from"]) == (T, T + M, 2, T)
    assert row["close_basis"] is None and marks.get(conn, 2) is None
    assert conn.execute("SELECT fill_bar_time FROM order_protection").fetchone()[0] \
        == "2026-12-02T22:15:00+00:00"


def test_the_mark_never_goes_back(conn):
    marks.advance(conn, 1, now=T, applied_through=T + M)
    with pytest.raises(ValueError):
        marks.advance(conn, 1, now=T, applied_through=T)
    marks.advance(conn, 1, now=T, applied_through=T + M)
    assert marks.get(conn, 1)["applied_through"] == T + M
    assert conn.in_transaction is False


@pytest.mark.parametrize("fields", [{"nope": 1}, {"applied_through": datetime(2026, 12, 2)}])
def test_unknown_fields_and_naive_times_are_refused(conn, fields):
    with pytest.raises(ValueError):
        marks.advance(conn, 1, now=T, **fields)
    assert marks.get(conn, 1) is None


def test_write_leaves_the_commit_to_the_caller(conn):
    marks.write(conn, 1, now=T, applied_through=T)
    assert conn.in_transaction is True
    conn.rollback()
    assert marks.get(conn, 1) is None
