"""続けて起こる遷移と保護の記録は、全部が確定するか、全部が無かったことになる。"""
import sqlite3
from datetime import datetime, timezone

import pytest

from agentic_fx.core import transitions
from agentic_fx.core.contracts import OrderStatus as S
from agentic_fx.store import order_protection, orders
from agentic_fx.store.db import connect, init_db

T = datetime(2026, 12, 2, 22, 15, tzinfo=timezone.utc)
FILL = [(S.PROTECTION_PENDING, {"avg_fill_price": 1.5, "filled_at": T.isoformat()}), (S.OPEN, {})]


@pytest.fixture
def conn(tmp_path):
    conn = connect(tmp_path / "a.db")
    init_db(conn)
    orders.insert(conn, pair="USDJPY", direction="long", entry_type="limit",
                  horizon="day", status="pending_fill", now=T)
    return conn


@pytest.fixture
def seen(conn):
    seen = []

    def observer(row, before, after):
        assert conn.in_transaction is False
        seen.append((row["status"], before, after))
    token = transitions.observe(conn, observer)
    yield seen
    transitions.unobserve(token)


def test_both_steps_and_the_record_are_committed_then_observed_in_order(conn, seen, tmp_path):
    row = transitions.transition_with_record(conn, 1, FILL, T, record={"fill_bar_time": T})
    assert (row["status"], row["avg_fill_price"]) == ("open", 1.5)
    other = connect(tmp_path / "a.db")
    assert orders.get(other, 1)["status"] == "open"
    assert order_protection.get(other, 1)["fill_bar_time"] == T
    assert seen == [("protection_pending", "pending_fill", "protection_pending"),
                    ("open", "protection_pending", "open")]


@pytest.mark.parametrize("steps, record, error", [
    ([*FILL, (S.PENDING_FILL, {})], {}, transitions.IllegalTransition),
    (FILL, {"nope": 1}, ValueError),
    ([(S.PROTECTION_PENDING, {"stop_loss": 1.0})], {}, ValueError),
    ([], {}, ValueError),
])
def test_a_failure_in_any_part_leaves_nothing(conn, seen, steps, record, error):
    before = orders.get(conn, 1)
    with pytest.raises(error):
        transitions.transition_with_record(conn, 1, steps, T, record=record)
    assert orders.get(conn, 1) == before and order_protection.get(conn, 1) is None
    assert conn.in_transaction is False and seen == []


def test_a_refused_commit_leaves_nothing(conn, seen):
    conn.block_commit("test")
    with pytest.raises(sqlite3.OperationalError):
        transitions.transition_with_record(conn, 1, FILL, T, record={})
    conn.unblock_commit()
    assert orders.get(conn, 1)["status"] == "pending_fill" and seen == []


def test_an_open_transaction_is_not_committed_by_this_operation(conn, seen):
    conn.execute("UPDATE orders SET quantity=9")
    with pytest.raises(sqlite3.OperationalError):
        transitions.transition_with_record(conn, 1, FILL, T, record={})
    assert conn.in_transaction is True and conn.commit_blocked is False
    conn.rollback()
    assert orders.get(conn, 1)["status"] == "pending_fill"


def test_when_the_rollback_fails_the_connection_refuses_to_commit(conn, seen, monkeypatch):
    class Stuck:
        def __init__(self, real):
            self._real = real

        def __getattr__(self, name):
            return getattr(self._real, name)

        def commit(self):
            raise sqlite3.OperationalError("disk I/O error")

        def rollback(self):
            raise sqlite3.OperationalError("disk I/O error")
    with pytest.raises(sqlite3.OperationalError):
        transitions.transition_with_record(Stuck(conn), 1, FILL, T, record={})
    assert conn.in_transaction is True and conn.commit_blocked is True
    with pytest.raises(sqlite3.OperationalError):
        conn.commit()
    conn.rollback()
    conn.unblock_commit()
    assert orders.get(conn, 1)["status"] == "pending_fill"
