"""status の `references` が実 build_app の status_provider から出る。"""
from __future__ import annotations
from agentic_fx.config import load_settings as _build_app_settings

import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from agentic_fx.core.contracts import FixedClock
from agentic_fx.ops import client
from agentic_fx.ops.contracts import ErrorCode, OpsError
from agentic_fx.runners.fake_runner import FakeRunner
from agentic_fx.service import build_app
from tests.store.test_rag import FakeEmbedding
from tests.test_service_app import _init

NOW = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)


def _app(root: Path):
    return build_app(root, settings=_build_app_settings(Path(root) / "config" / "settings.yaml"), runner=FakeRunner([]), clock=FixedClock(NOW),
                     embedding_fn=FakeEmbedding())


def _watch(root: Path, symbols) -> None:
    path = root / "config" / "settings.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    feed = raw["datafeed"]
    feed["primary"] = "mt5"
    feed["yfinance"] = {"enabled": False}
    feed["mt5"] = {"enabled": True, "bridge_url": "http://localhost:8812"}
    feed["watch_symbols"] = list(symbols)
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")


def test_status_has_no_references_when_nothing_is_watched(tmp_path):
    _init(tmp_path)
    app = _app(tmp_path)
    try:
        assert "references" not in app.ops._status_provider()
    finally:
        app.close()


def test_a_watched_symbol_without_a_strategy_has_no_row_but_the_status_still_builds(tmp_path):
    _init(tmp_path)
    _watch(tmp_path, ["JP225"])
    app = _app(tmp_path)
    try:
        status = app.ops._status_provider()
        assert "references" not in status  # no deployed strategy reads JP225
    finally:
        app.close()


def test_status_provider_does_not_take_the_core_lock(tmp_path):
    _init(tmp_path)
    _watch(tmp_path, ["JP225"])
    app = _app(tmp_path)
    try:
        result = {}
        with app.core_lock:
            worker = threading.Thread(
                target=lambda: result.setdefault("status", app.ops._status_provider()))
            worker.start()
            worker.join(timeout=10)
            assert not worker.is_alive()
        assert "status" in result
    finally:
        app.close()


def test_a_failed_reference_read_is_told_apart_from_no_target(tmp_path, monkeypatch):
    import agentic_fx.service as service_mod

    _init(tmp_path)
    app = _app(tmp_path)
    try:
        assert "references_unavailable" not in app.ops._status_provider()

        def broken(*args, **kwargs):
            raise ValueError("bad bar_time")

        monkeypatch.setattr(service_mod, "reference_rows", broken)
        status = app.ops._status_provider()
        assert status["references_unavailable"] is True and "references" not in status
    finally:
        app.close()


def test_a_bounded_status_read_gives_up_on_the_lock(tmp_path, monkeypatch):
    import agentic_fx.service as service_mod

    _init(tmp_path)
    app = _app(tmp_path)
    entered, release = threading.Event(), threading.Event()
    real = service_mod.order_uncertainties.count_since

    def slow(conn, since):
        if not entered.is_set():
            entered.set()
            release.wait(10)
        return real(conn, since)

    monkeypatch.setattr(service_mod.order_uncertainties, "count_since", slow)
    holder = threading.Thread(target=app.ops._status_provider)
    try:
        holder.start()
        assert entered.wait(5)
        with pytest.raises(OpsError) as err:
            app.ops._status_provider(wait_seconds=0.05)
        assert err.value.code is ErrorCode.REQUEST_TIMEOUT
        release.set()
        holder.join(10)
        assert app.ops._status_provider(wait_seconds=5)["balance"]  # lock は返っている
    finally:
        release.set()
        holder.join(10)
        app.close()


def test_status_rows_flow_through_to_the_formatted_line(tmp_path):
    _init(tmp_path)
    _watch(tmp_path, ["JP225"])
    app = _app(tmp_path)
    try:
        from types import SimpleNamespace
        from agentic_fx.plugin.loader import IndicatorRef
        from agentic_fx.datafeed.requirements import build_registry

        strategy = SimpleNamespace(
            name="ref", kind="strategy", timeframe="1h", pairs=(app.settings.pairs[0],),
            max_bars=50, indicators=(IndicatorRef("jp", "ema", {}, None, symbol="JP225"),))
        app.ingest.registry = build_registry(app.settings, [strategy])
        status = app.ops._status_provider()
        assert status["references"] == [
            {"symbol": "JP225", "interval": "1h", "source": "mt5-live",
             "state": "missing", "age_seconds": None}]
        assert "references: JP225/1h/mt5-live=missing" in client.format_status(status)
    finally:
        app.close()


def test_a_referenced_trading_pair_reaches_status_without_any_watch_symbol(tmp_path):
    _init(tmp_path)
    app = _app(tmp_path)
    try:
        from types import SimpleNamespace
        from agentic_fx.plugin.loader import IndicatorRef
        from agentic_fx.datafeed.requirements import build_registry

        pair = app.settings.pairs[0]
        strategy = SimpleNamespace(
            name="ref", kind="strategy", timeframe="1h", pairs=(pair,),
            max_bars=50, indicators=(IndicatorRef("own", "ema", {}, None, symbol=pair,
                                                  timeframe="4h"),))
        app.ingest.registry = build_registry(app.settings, [strategy])
        rows = app.ops._status_provider()["references"]
        assert [(r["symbol"], r["interval"]) for r in rows] == [(pair, "1h")]
    finally:
        app.close()


def test_the_signal_producer_reads_the_ingest_fetch_state_snapshot(tmp_path, monkeypatch):
    from types import MappingProxyType

    import agentic_fx.service as service_mod

    _init(tmp_path)
    app = _app(tmp_path)
    try:
        seen = {}
        with monkeypatch.context() as patch:
            patch.setattr(service_mod, "_run_signal_maintenance",
                          lambda **kwargs: seen.setdefault("producer", kwargs["signal_producer"]))
            app.scheduler.unlocked_state_fn = lambda: "ready"
            app.scheduler.on_signal_maintenance(NOW)
        producer = seen["producer"]
        app.ingest.reference_fetch_state = MappingProxyType({("JP225", "1h"): "fetch_failed"})
        assert producer.reference_state(("JP225", "1h")) == "fetch_failed"
        assert producer.reference_state(("US500", "1h")) is None
    finally:
        app.close()


def _recording_connect(real, statements):
    class Recording:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args):
            statements.append(sql)
            return self._conn.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    return lambda path: Recording(real(path))


@pytest.mark.parametrize("waited,busy", [(3.0, 2000), (5.0, None)])
def test_busy_wait_uses_what_is_left_after_the_lock(tmp_path, monkeypatch, waited, busy):
    from types import SimpleNamespace

    import agentic_fx.service as service_mod

    _init(tmp_path)
    app = _app(tmp_path)
    try:
        statements: list[str] = []
        monkeypatch.setattr(service_mod, "connect_readonly",
                            _recording_connect(service_mod.connect_readonly, statements))
        ticks = iter([100.0, 100.0 + waited])
        monkeypatch.setattr(service_mod, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
        if busy is None:
            with pytest.raises(OpsError) as err:
                app.ops._status_provider(wait_seconds=5)
            assert err.value.code is ErrorCode.REQUEST_TIMEOUT
        else:
            app.ops._status_provider(wait_seconds=5)
            assert [s for s in statements if "busy_timeout" in s] == [
                f"PRAGMA busy_timeout={busy}"]
    finally:
        app.close()
