from datetime import timedelta

from agentic_fx.core.contracts import Bar
from agentic_fx.core.late_bars import Difference
from agentic_fx.ops.client import format_status
from agentic_fx.ops.contracts import ShellCaller
from agentic_fx.store import order_protection, order_uncertainties, orders
from tests.ops.test_service_api_wiring import _app
from tests.test_service_app import NOW, _init


def test_zero_or_missing_uncertain_count_has_no_status_line():
    assert "結果が不確実な注文" not in format_status({})
    assert "結果が不確実な注文" not in format_status({"uncertain_orders": 0})
    assert "結果が不確実な注文 3 件" in format_status({"uncertain_orders": 3})


def test_api_status_counts_recent_uncertainties_and_delayed_closes_once(tmp_path):
    _init(tmp_path)
    app = _app(tmp_path)
    try:
        assert app.ops.status(ShellCaller.SHELL)["uncertain_orders"] == 0
        ids = [orders.insert(app.conn_core, pair="USDJPY", direction="long", entry_type="market",
                             horizon="day", status="closed", now=NOW, closed_at=NOW.isoformat())
               for _ in range(3)]
        b = Bar("USDJPY", "1m", NOW - timedelta(minutes=3), 100, 101, 98, 99, 1)
        order_uncertainties.add(app.conn_core, [Difference(ids[0], "USDJPY", b, "sl", 101, NOW)],
                                app.outage.storage_source, detected_at=NOW)
        app.conn_core.commit()
        for oid in ids[:2]:
            order_protection.advance(app.conn_core, oid, now=NOW, close_basis="live_quote")
        orders.update_fields(app.conn_core, ids[2], now=NOW,
                             closed_at=(NOW - timedelta(days=8)).isoformat())
        order_protection.advance(app.conn_core, ids[2], now=NOW, close_basis="late_bar")
        status = app.ops.status(ShellCaller.SHELL)
        assert status["uncertain_orders"] == 2
        assert "結果が不確実な注文 2 件" in format_status(status)
    finally:
        app.close()


def test_the_shell_status_shows_the_same_count(tmp_path):
    from tests.test_commands import NOW as SHELL_NOW, _commands
    conn, _, _, cmds = _commands(tmp_path)
    assert "結果が不確実な注文" not in cmds.dispatch("status")
    oid = orders.insert(conn, pair="USDJPY", direction="long", entry_type="market", horizon="day",
                        status="closed", now=SHELL_NOW, closed_at=SHELL_NOW.isoformat())
    b = Bar("USDJPY", "1m", SHELL_NOW, 100, 101, 98, 99, 1)
    order_uncertainties.add(conn, [Difference(oid, "USDJPY", b, "sl", 101, SHELL_NOW)], "mt5-live",
                            detected_at=SHELL_NOW)
    conn.commit()
    assert "結果が不確実な注文 1 件" in cmds.dispatch("status")
