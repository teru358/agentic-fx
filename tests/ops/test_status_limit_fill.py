"""日次損失による日次損失で指値の約定を停止中を status に表示する。"""
from tests.test_commands import _commands


def test_status_adds_exactly_one_daily_limit_hold_line_and_removes_it(tmp_path):
    conn, _, _, cmds = _commands(tmp_path)
    from agentic_fx.store import orders
    orders.insert(conn, pair="USDJPY", direction="long", entry_type="limit", horizon="day",
                  status="pending_fill", now=cmds.clock.now(), quantity=.01)
    reason = ["daily loss 1.00% >= 1.0%"]
    cmds.limit_fill_hold_source = lambda: reason[0]
    line = "日次損失で指値の約定を停止中: daily loss 1.00% >= 1.0%"
    assert cmds._status().splitlines().count(line) == 1
    reason[0] = None
    assert "日次損失で指値の約定を停止中:" not in cmds._status()
    reason[0] = "daily loss 1.00% >= 1.0%"
    conn.execute("UPDATE orders SET status='cancelled'")
    conn.commit()
    assert "日次損失で指値の約定を停止中:" not in cmds._status()


def test_status_api_and_client_show_the_same_memory_hold(tmp_path):
    from agentic_fx.ops.client import format_status
    from agentic_fx.ops.contracts import ShellCaller
    from tests.ops.test_service_api_wiring import _app
    from tests.test_service_app import _init
    _init(tmp_path)
    app = _app(tmp_path)
    try:
        from agentic_fx.store import orders
        orders.insert(app.conn_core, pair="USDJPY", direction="long", entry_type="limit", horizon="day",
                      status="pending_fill", now=app.executor.clock.now(), quantity=.01)
        app.scheduler.limit_fill_hold_reason = "daily start equity unknown (fail closed)"
        data = app.ops.status(ShellCaller.SHELL)
        assert data["limit_fill_hold_reason"] == app.scheduler.limit_fill_hold_reason
        assert "日次損失で指値の約定を停止中: daily start equity unknown (fail closed)" in format_status(data)
        assert "日次損失で指値の約定を停止中: daily start equity unknown (fail closed)" in app.commands._status()
        app.scheduler.limit_fill_hold_reason = None
        assert "limit_fill_hold_reason" not in app.ops.status(ShellCaller.SHELL)
    finally:
        app.close()
