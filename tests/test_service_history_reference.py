"""参照銘柄の履歴の自動取得の配線: 条件を満たす構成だけ scheduler に登録され、停止で資源を閉じない。"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlparse

import httpx
import pytest

from agentic_fx.config import load_settings as _build_app_settings
from agentic_fx.core.contracts import FixedClock
from agentic_fx.core.market_hours import is_market_open
from agentic_fx.runners.fake_runner import FakeRunner
from agentic_fx.service import _scheduler_tick_once, build_app, run_service
from agentic_fx.store import alert_state, ohlcv
from tests.store.test_rag import FakeEmbedding
from tests.test_service_app import NOW, _init, _no_real_network, _seam_app

UTC = timezone.utc
WIDTH = timedelta(minutes=5)


def _config(tmp_path, *, eval_source="mt5", primary="mt5", auto=None, watch="[JP225]"):
    _init(tmp_path)
    path = Path(tmp_path) / "config" / "settings.yaml"
    text = path.read_text(encoding="utf-8")
    text = text.replace('eval_source: "none"', f'eval_source: "{eval_source}"')
    text = text.replace('base_interval: "1m"', 'base_interval: "5m"')
    text = text.replace("watch_symbols: [] ", f"watch_symbols: {watch} ", 1)
    if primary == "mt5":
        text = text.replace("  # primary: yfinance", "  primary: mt5", 1)
        text = text.replace("yfinance:   {enabled: true}", "yfinance:   {enabled: false}", 1)
        text = text.replace("mt5:        {enabled: false,", "mt5:        {enabled: true,", 1)
    if auto is not None:
        text = text.replace("auto_enabled: true", f"auto_enabled: {str(auto).lower()}")
    path.write_text(text, encoding="utf-8")
    return path


def _build(tmp_path, path, now=NOW):
    with patch("agentic_fx.service.PriceProvider") as pp, \
         patch("agentic_fx.service._check_llama_swap"):
        pp.return_value.healthcheck.return_value = "mt5"
        app = build_app(tmp_path, settings=_build_app_settings(path), runner=FakeRunner([]),
                        clock=FixedClock(now), embedding_fn=FakeEmbedding())
    app.scheduler.on_improve_tick = None
    return app


def _bar(t):
    index = int(t.timestamp() // 300)
    base = 30000.0 + (index % 7) * 0.01
    return (base, base + 0.05, base - 0.05, base + 0.02)


def _bridge(requests):
    def request(url, headers=None, timeout=None):
        query = parse_qs(urlparse(url).query)
        start = datetime.fromisoformat(unquote(query["from"][0]))
        end = datetime.fromisoformat(unquote(query["to"][0]))
        requests.append((url, dict(headers or {}), timeout))
        bars, t = [], start
        while t <= end:
            if is_market_open(t):
                o, h, low, c = _bar(t)
                bars.append({"time": t.isoformat(), "open": o, "high": h, "low": low,
                             "close": c, "volume": 10.0})
            t += WIDTH
        payload = {"symbol": "JP225", "interval": "5m", "bars": bars}
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))
    return request


@pytest.mark.parametrize("kw,expected", [
    ({}, True), ({"auto": False}, False), ({"eval_source": "none"}, False),
    ({"primary": "yfinance", "watch": "[]"}, False), ({"watch": "[]"}, False)])
def test_the_hook_is_registered_only_for_an_eligible_configuration(tmp_path, kw, expected):
    app = _build(tmp_path, _config(tmp_path, **kw))
    try:
        assert (app.history_reference_tick is not None) is expected
        if expected:
            assert app.scheduler._history_reference == app.history_reference_tick.poll
            assert app.history_reference_tick._state_fn == app.outage.state_from
        else:
            assert app.scheduler._history_reference is None
    finally:
        app.close()


def test_a_scheduler_tick_asks_the_bridge_and_writes_the_missing_bars_and_the_state(tmp_path):
    app = _build(tmp_path, _config(tmp_path))
    try:
        tick = app.history_reference_tick
        end = datetime.fromtimestamp((NOW.timestamp() - 1800) // 300 * 300, UTC)
        rows = [("JP225", "5m", t.isoformat(), *_bar(t), 10.0, None)
                for t in (end - timedelta(days=3) + WIDTH * i for i in range(3 * 288 - 100))
                if is_market_open(t)]
        ohlcv.import_history_bars(app.conn_core, rows, source="mt5")
        before = app.conn_core.execute(
            "SELECT COUNT(*) FROM ohlcv_history WHERE symbol='JP225'").fetchone()[0]
        requests: list = []
        tick._request = _bridge(requests)
        tick._wait_for = lambda seconds: False
        tick._next_due = None
        _scheduler_tick_once(app)
        assert tick.join(60)
        assert app.outage.state_from(app.conn_core) != "ready" and requests == []
        assert alert_state.get(app.conn_core, alert_state.HISTORY_REFERENCE_STATE_KEY) is None
        tick._state_fn = lambda conn: "ready"
        tick._next_due = None
        _scheduler_tick_once(app)
        assert tick.join(60)
        assert requests and all(r[2] == 5.0 for r in requests)
        after = app.conn_core.execute(
            "SELECT COUNT(*) FROM ohlcv_history WHERE symbol='JP225'").fetchone()[0]
        assert after > before
        state = json.loads(alert_state.get(app.conn_core, alert_state.HISTORY_REFERENCE_STATE_KEY))
        assert state["reason"] is None and state["symbols"]["JP225"]["result"] == "ok"
    finally:
        app.close()


def test_run_service_keeps_resources_while_the_reference_thread_runs(tmp_path):
    app = _seam_app(tmp_path, FakeRunner([]))
    joins: list = []
    app.history_reference_tick = SimpleNamespace(
        join=lambda timeout=None: (joins.append(timeout), False)[1])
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
    assert rc == 1
    assert len(joins) == 1 and joins[0] is not None
    assert {"conn_core", "conn_signal", "conn_admission", "instance_lock"} <= closed["busy"]


def test_run_service_closes_normally_when_the_reference_thread_has_stopped(tmp_path):
    app = _seam_app(tmp_path, FakeRunner([]))
    app.history_reference_tick = SimpleNamespace(join=lambda timeout=None: True)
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
    assert "conn_core" not in closed["busy"] and rc == 0


def test_a_scheduler_tick_makes_no_request_while_a_manual_run_holds_the_fetch_lock(tmp_path):
    from agentic_fx.store.history_fetch_lock import history_fetch_lock
    app = _build(tmp_path, _config(tmp_path))
    try:
        tick = app.history_reference_tick
        requests: list = []
        tick._request = _bridge(requests)
        tick._wait_for = lambda seconds: False
        tick._state_fn = lambda conn: "ready"
        tick._next_due = None
        with history_fetch_lock(tmp_path / "data"):
            _scheduler_tick_once(app)
            assert tick.join(60)
        assert requests == []
        state = json.loads(alert_state.get(app.conn_core, alert_state.HISTORY_REFERENCE_STATE_KEY))
        assert state["reason"] == "fetch_in_progress"
    finally:
        app.close()
