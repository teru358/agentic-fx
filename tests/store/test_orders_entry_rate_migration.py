"""発注時の換算レートの列が無い DB を開くと、列だけが足される。"""
from datetime import datetime, timezone

from agentic_fx.store import orders
from agentic_fx.store.db import connect, init_db

NOW = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)


def _columns(conn):
    return [tuple(r)[1:] for r in conn.execute("PRAGMA table_info(orders)")]


def test_an_old_database_gains_the_column_and_keeps_its_rows(tmp_path):
    conn = connect(tmp_path / "a.db")
    init_db(conn)
    fresh = _columns(conn)
    conn.execute("ALTER TABLE orders DROP COLUMN entry_quote_rate")
    conn.execute("ALTER TABLE orders DROP COLUMN fill_quote_rate")  # これより後に足した列
    orders.insert(conn, pair="EURUSD", direction="long", entry_type="market",
                  horizon="day", status="open", now=NOW, quantity=0.1,
                  avg_fill_price=1.1)
    before = orders.get(conn, 1)
    conn.close()

    conn = connect(tmp_path / "a.db")
    init_db(conn)
    init_db(conn)

    assert orders.get(conn, 1) == {**before, "entry_quote_rate": None,
                                   "fill_quote_rate": None}
    assert _columns(conn) == fresh
