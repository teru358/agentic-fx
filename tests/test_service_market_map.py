"""見取り図の価格の取得の配線: 条件を満たす構成だけ scheduler に登録され、停止で資源を閉じない。"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlparse

import httpx
import pytest

from agentic_fx.config import load_settings
from agentic_fx.core.contracts import FixedClock
from agentic_fx.core.market_map_build import build_market_map
from agentic_fx.core.market_hours import is_market_open
from agentic_fx.runners.fake_runner import FakeRunner
from agentic_fx.service import _scheduler_tick_once, build_app, run_service
from tests.store.test_rag import FakeEmbedding
from tests.test_service_app import NOW, _init, _no_real_network, _seam_app


def _config(tmp_path, *, symbols="{GBP: GBPUSD}", mt5=True):
    _init(tmp_path)
    path = Path(tmp_path) / "config" / "settings.yaml"
    text = path.read_text(encoding="utf-8")
    assert "symbols: {} " in text
    text = text.replace("symbols: {} ", f"symbols: {symbols} ", 1)
    if mt5:
        text = text.replace("  # primary: yfinance", "  primary: mt5", 1)
        text = text.replace("yfinance:   {enabled: true}", "yfinance:   {enabled: false}", 1)
        text = text.replace("mt5:        {enabled: false,", "mt5:        {enabled: true,", 1)
    path.write_text(text, encoding="utf-8")
    return path


def _build(tmp_path, path):
    with patch("agentic_fx.service.PriceProvider") as pp, \
         patch("agentic_fx.service._check_llama_swap"):
        pp.return_value.healthcheck.return_value = "mt5"
        app = build_app(tmp_path, settings=load_settings(path), runner=FakeRunner([]),
                        clock=FixedClock(NOW), embedding_fn=FakeEmbedding())
    app.scheduler.on_improve_tick = None
    return app


def _bridge(requests):
    def request(url, headers=None, timeout=None):
        requests.append(url)
        parsed = urlparse(url)
        _, kind, symbol = parsed.path.split("/")
        if kind == "quote":
            payload = {"symbol": symbol, "bid": 1.0, "ask": 1.1, "spread_points": 1,
                       "time": NOW.isoformat()}
        else:
            query = parse_qs(parsed.query)
            t = datetime.fromisoformat(unquote(query["from"][0]))
            end = datetime.fromisoformat(unquote(query["to"][0]))
            bars = []
            while t <= end:
                if is_market_open(t):
                    bars.append({"time": t.isoformat(), "open": 1.0, "high": 1.1, "low": 0.9,
                                 "close": 1.0, "volume": 1.0})
                t += timedelta(hours=1)
            payload = {"symbol": symbol, "interval": "1h", "bars": bars}
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))
    return request


@pytest.mark.parametrize("kw,expected", [
    ({}, True), ({"symbols": "{}"}, False), ({"mt5": False}, False)])
def test_the_hook_is_registered_only_for_an_eligible_configuration(tmp_path, kw, expected):
    app = _build(tmp_path, _config(tmp_path, **kw))
    try:
        assert (app.market_map_tick is not None) is expected
        if expected:
            assert app.scheduler._market_map == app.market_map_tick.poll
            assert app.market_map_tick._state_fn == app.outage.state_from
        else:
            assert app.scheduler._market_map is None
            requests: list = []
            with patch("agentic_fx.datafeed.bridge_observe.bridge_get",
                       side_effect=_bridge(requests)):
                _scheduler_tick_once(app)
            assert not any(t.name == "market-map-fetch" for t in threading.enumerate())
            assert not any("interval=1h" in url for url in requests)
    finally:
        app.close()


def test_a_scheduler_tick_fetches_the_configured_symbol(tmp_path):
    app = _build(tmp_path, _config(tmp_path))
    try:
        tick = app.market_map_tick
        requests: list = []
        tick._request = _bridge(requests)
        tick._wait_for = lambda seconds: False
        tick._state_fn = lambda conn: "ready"
        tick._next_due = None
        _scheduler_tick_once(app)
        assert tick.join(60)
        assert requests and all("GBPUSD" in url for url in requests)
        assert app.conn_core.execute("SELECT COUNT(*) FROM market_map_bars").fetchone()[0] > 0
        assert app.conn_core.execute("SELECT COUNT(*) FROM ohlcv_history").fetchone()[0] == 0
    finally:
        app.close()


@pytest.mark.parametrize("stopped", [False, True])
def test_run_service_keeps_resources_only_while_the_fetch_thread_runs(tmp_path, stopped):
    app = _seam_app(tmp_path, FakeRunner([]))
    joins: list = []
    app.market_map_tick = SimpleNamespace(
        join=lambda timeout=None: (joins.append(timeout), stopped)[1])
    closed: dict = {}
    original_close = app.close

    def spy_close(*, busy_resources=frozenset()):
        closed["busy"] = busy_resources
        return original_close(busy_resources=busy_resources)

    app.close = spy_close
    stop_event = threading.Event()
    stop_event.set()
    with _no_real_network(), \
         patch("agentic_fx.service.build_app", return_value=app), \
         patch("agentic_fx.service.signal.signal"):
        rc = run_service(tmp_path, daemon=True, _stop_event=stop_event)
    assert len(joins) == 1 and joins[0] is not None
    if stopped:
        assert rc == 0 and "conn_core" not in closed["busy"]
    else:
        assert rc == 1
        assert {"conn_core", "conn_signal", "conn_admission", "instance_lock"} <= closed["busy"]


def test_the_fetch_hands_over_to_the_map_builder(tmp_path):
    app = _build(tmp_path, _config(tmp_path))
    try:
        hand_over = app.market_map_tick._after_fetch
        assert hand_over.func is build_market_map
        assert hand_over.keywords["currencies"] == {"GBP": "GBPUSD"}
        assert hand_over.keywords["pairs"] == list(app.settings.pairs)
        assert hand_over.keywords["watch_symbols"] == list(app.settings.datafeed.watch_symbols)
        assert hand_over.keywords["base_interval"] == app.settings.backtest.base_interval
        assert hand_over.keywords["write_scope"] == app.writer_admission.deferred_write
        assert hand_over.keywords["stop_event"] is app.market_map_tick._stop_event
        assert hand_over.keywords["pip_size_fn"]("USDJPY") == 0.01
    finally:
        app.close()
