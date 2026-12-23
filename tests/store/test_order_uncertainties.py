from datetime import datetime, timezone

from agentic_fx.core.contracts import Bar
from agentic_fx.core.late_bars import Difference
from agentic_fx.store import order_uncertainties, orders
from agentic_fx.store.db import connect, init_db

T = datetime(2026, 12, 2, 21, 55, tzinfo=timezone.utc)


def test_add_deduplicates_and_reserves_notice_except_for_limit(tmp_path):
    conn = connect(tmp_path / "a.db")
    init_db(conn)
    ids = [orders.insert(conn, pair="USDJPY", direction="long", entry_type="market",
                         horizon="swing", status="closed", now=T) for _ in range(2)]
    b = Bar("USDJPY", "1m", T, 100, 101, 98, 100, 1)
    differences = [Difference(ids[0], "USDJPY", b, "sl", 99.0, T),
                   Difference(ids[0], "USDJPY", b, "tp", 103.0, T),
                   Difference(ids[1], "USDJPY", b, "limit", 100.0, T)]
    order_uncertainties.add(conn, differences, "late_bar", detected_at=T)
    assert conn.in_transaction
    order_uncertainties.add(conn, differences, "late_bar", detected_at=T)
    assert conn.execute("SELECT kind FROM order_uncertainties WHERE order_id=?", (ids[0],)).fetchone()[0] == "sl"
    assert order_uncertainties.pending_notices(conn) == [ids[0]]
    assert len(order_uncertainties.list_since(conn, T)) == 2


def test_notice_can_be_completed_without_commit(tmp_path):
    conn = connect(tmp_path / "a.db")
    init_db(conn)
    oid = orders.insert(conn, pair="USDJPY", direction="long", entry_type="market",
                        horizon="swing", status="closed", now=T)
    order_uncertainties.add(conn, [Difference(oid, "USDJPY",
                                              Bar("USDJPY", "1m", T, 1, 2, 0, 1, 1),
                                              "sl", 1.0, T)], "late_bar", detected_at=T)
    order_uncertainties.mark_noticed(conn, oid, 42)
    assert conn.in_transaction
    assert order_uncertainties.pending_notices(conn) == []
    row = conn.execute("SELECT event_id FROM order_uncertainty_notices WHERE order_id=?", (oid,)).fetchone()
    assert row[0] == 42


def test_recent_count_unions_orders_and_limits_the_period(tmp_path):
    from datetime import timedelta
    from agentic_fx.store import order_protection
    conn = connect(tmp_path / "a.db")
    init_db(conn)
    ids = [orders.insert(conn, pair="USDJPY", direction="long", entry_type="market",
                         horizon="swing", status="closed", now=T, closed_at=T.isoformat())
           for _ in range(6)]
    b = Bar("USDJPY", "1m", T - timedelta(days=20), 100, 101, 98, 99, 1)
    order_uncertainties.add(conn, [Difference(ids[0], "USDJPY", b, "sl", 101, T),
                                    Difference(ids[1], "USDJPY", b, "limit", None, None)],
                            "mt5-live", detected_at=T)
    conn.commit()
    for oid, basis in [(ids[0], "late_bar"), (ids[2], "live_quote"),
                       (ids[3], "bar"), (ids[4], "late_bar"), (ids[5], "live_quote")]:
        order_protection.advance(conn, oid, now=T, close_basis=basis, close_price_at=T,
                                 close_reason="day_rollover")
    orders.update_fields(conn, ids[4], now=T, closed_at=(T - timedelta(days=8)).isoformat())
    orders.update_fields(conn, ids[5], now=T, status="closing")
    assert order_uncertainties.count_since(conn, T - timedelta(days=7)) == 3
    assert order_uncertainties.count_since(conn, T + timedelta(seconds=1)) == 0
    rows = order_uncertainties.results_between(conn, T - timedelta(days=7), T)
    assert rows == []
    rows = order_uncertainties.results_between(conn, T - timedelta(days=7), T + timedelta(seconds=1))
    assert {r["order_id"] for r in rows} == {ids[0], ids[1], ids[2]}
