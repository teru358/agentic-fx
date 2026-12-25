"""build_app の配線: 掃除の基準と、時計の見張りが status・通知・保護に出る形。"""
from datetime import timedelta

from agentic_fx.core import clock_sync
from agentic_fx.ops.client import format_status
from agentic_fx.ops.contracts import ShellCaller
from agentic_fx.store import ohlcv
from tests.ops.test_service_api_wiring import _app
from tests.test_service_app import _init


def _build(tmp_path):
    _init(tmp_path)
    return _app(tmp_path)


def test_the_maintenance_hook_counts_retention_from_the_tick_time(tmp_path):
    app = _build(tmp_path)
    try:
        now = app.executor.clock.now()
        source = "mt5-live" if app.settings.datafeed.primary == "mt5" else app.settings.datafeed.primary

        def add(at):
            app.conn_core.execute("INSERT INTO ohlcv_cache VALUES (?,?,?,?,?,?,?,?,?)",
                                  ("USDJPY", "1m", at.isoformat(), 1, 2, .5, 1.5, 1, source))

        def count():
            return app.conn_core.execute("SELECT COUNT(*) FROM ohlcv_cache").fetchone()[0]

        add(now)
        add(now + timedelta(days=200))
        app.scheduler.on_cache_maintenance(now)
        assert count() == 2
        app.scheduler.on_cache_maintenance(now + timedelta(days=199))
        assert count() == 1
        watermark = ohlcv.load_latest_cache_bar(app.conn_core, "USDJPY", "1m", source=source)
        assert watermark.ts == now + timedelta(days=200)
    finally:
        app.close()


def test_unconfirmed_clock_reaches_status_and_notifies_after_the_lock_only(tmp_path, monkeypatch):
    mono = [0.0]
    monkeypatch.setattr(clock_sync.time, "monotonic", lambda: mono[0])
    sent: list[str] = []
    app = _build(tmp_path)
    try:
        monitor = app.scheduler.on_clock_observe.__self__
        monkeypatch.setattr(monitor, "_read", lambda: True)
        monkeypatch.setattr(monitor, "_monotonic", lambda: mono[0])
        monkeypatch.setattr(app.executor.notifier, "send", sent.append)
        now = app.executor.clock.now()
        assert "clock_sync" not in app.ops.status(ShellCaller.SHELL)
        before = app.health_latch.is_latched(), app.ops.status(ShellCaller.SHELL)["data"]["state"]
        with app.executor.defer_notifications() as deferred:
            app.scheduler.on_clock_observe(now)
            mono[0] = 3600.0
            app.scheduler.on_clock_observe(now)
        assert sent == [] and len(deferred) == 1 and "時計の同期" in deferred[0]
        data = app.ops.status(ShellCaller.SHELL)
        assert data["clock_sync"]["code"] == "clock_sync_unconfirmed"
        assert "時計の同期を確認できない" in format_status(data)
        assert "時計の同期を確認できない" in app.commands._status()
        assert (app.health_latch.is_latched(), data["data"]["state"]) == before
    finally:
        app.close()


def test_a_scheduler_tick_observes_the_clock(tmp_path):
    app = _build(tmp_path)
    try:
        seen = []
        app.scheduler.on_clock_observe = seen.append
        now = app.executor.clock.now()
        with app.core_lock:
            app.scheduler.tick(now)
        assert seen == [now]
    finally:
        app.close()
