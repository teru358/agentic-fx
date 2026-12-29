"""約定時の換算レートの列が無い DB を開くと、列だけが足される。読み取り専用の接続は足さない。"""
from datetime import datetime, timezone

from agentic_fx.ops import performance_view as pv
from agentic_fx.store import orders
from agentic_fx.store.db import connect, connect_readonly, init_db

NOW = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)


def _columns(conn):
    return [tuple(r)[1:] for r in conn.execute("PRAGMA table_info(orders)")]


def _old_database(path, pair):
    conn = connect(path)
    init_db(conn)
    fresh = _columns(conn)
    conn.execute("ALTER TABLE orders DROP COLUMN fill_quote_rate")
    conn.execute(
        "INSERT INTO missions(loop,runner,model,status,trigger,started_at) "
        "VALUES ('trade','local','m','done','cron',?)", (NOW.isoformat(),))
    conn.execute(
        "INSERT INTO trade_intents(mission_id,payload_json,action,created_at) "
        "VALUES (1,'{\"stop_loss\": 155.0}','open',?)", (NOW.isoformat(),))
    orders.insert(conn, pair=pair, direction="long", entry_type="market",
                  horizon="day", status="closed", now=NOW, quantity=0.1,
                  avg_fill_price=156.0, stop_loss=155.0, realized_pnl=5000.0,
                  closed_at=NOW.isoformat(), intent_id=1)
    return conn, fresh


def test_an_old_database_gains_the_column_and_keeps_its_rows(tmp_path):
    conn, fresh = _old_database(tmp_path / "a.db", "EURUSD")
    before = orders.get(conn, 1)
    conn.close()

    conn = connect(tmp_path / "a.db")
    init_db(conn)
    init_db(conn)

    assert orders.get(conn, 1) == {**before, "fill_quote_rate": None}
    assert _columns(conn) == fresh


def test_the_performance_view_reads_a_database_that_has_not_been_migrated(tmp_path):
    conn, _ = _old_database(tmp_path / "a.db", "USDJPY")
    conn.close()
    conn = connect_readonly(tmp_path / "a.db")

    data = pv.build(conn, range_key="30d", now=NOW, kill_pct=10.0, account_currency="JPY",
                    kill_switch=None, state_fetched_at=NOW)

    (row,) = data["strategies"]
    assert (row["r_known_count"], row["avg_r"]) == (1, 0.5)
    assert "fill_quote_rate" not in {r["name"] for r in conn.execute("PRAGMA table_info(orders)")}
