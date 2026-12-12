"""取り込み済みの足の履歴への写しの配線: 条件を満たす構成だけ scheduler に登録され、停止で資源を閉じない。"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_fx.config import load_settings as _build_app_settings
from agentic_fx.core.contracts import Bar, FixedClock
from agentic_fx.runners.fake_runner import FakeRunner
from agentic_fx.service import _scheduler_tick_once, build_app, run_service
from agentic_fx.store import alert_state, ohlcv
from tests.store.test_rag import FakeEmbedding
from tests.test_service_app import (
    NOW, _init, _no_real_network, _seam_app)

UTC = timezone.utc


def _config(tmp_path, *, eval_source="mt5", primary="mt5", auto=None):
    _init(tmp_path)
    path = Path(tmp_path) / "config" / "settings.yaml"
    text = path.read_text(encoding="utf-8")
    text = text.replace('eval_source: "none"', f'eval_source: "{eval_source}"')
    text = text.replace('base_interval: "1m"', 'base_interval: "5m"')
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


@pytest.mark.parametrize("kw,expected", [
    ({}, True), ({"auto": False}, False), ({"eval_source": "none"}, False),
    ({"primary": "yfinance"}, False)])
def test_the_hook_is_registered_only_for_an_eligible_configuration(tmp_path, kw, expected):
    app = _build(tmp_path, _config(tmp_path, **kw))
    try:
        assert (app.history_promote_tick is not None) is expected
        if expected:
            assert app.scheduler._history_promote == app.history_promote_tick.poll
        else:
            assert app.scheduler._history_promote is None
    finally:
        app.close()


def test_a_scheduler_tick_writes_the_rows_and_the_state(tmp_path):
    app = _build(tmp_path, _config(tmp_path))
    try:
        start = NOW.replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)
        minutes = [Bar("USDJPY", "1m", start + timedelta(minutes=i), 150.0 + i * 0.01,
                       150.2 + i * 0.01, 149.9 + i * 0.01, 150.1 + i * 0.01, 5.0)
                   for i in range(60)]
        hour = Bar("USDJPY", "1h", start, minutes[0].open, max(b.high for b in minutes),
                   min(b.low for b in minutes), minutes[-1].close, 300.0)
        ohlcv.upsert_cache_bars(app.conn_core, minutes + [hour], source="mt5-live")
        _scheduler_tick_once(app)
        assert app.history_promote_tick.join(30)
        count = app.conn_core.execute(
            "SELECT COUNT(*) FROM ohlcv_history WHERE symbol='USDJPY' AND interval='5m' "
            "AND source='mt5'").fetchone()[0]
        assert count == 12
        state = json.loads(alert_state.get(app.conn_core, alert_state.HISTORY_PROMOTE_STATE_KEY))
        assert state["pairs"]["USDJPY"]["result"] == "ok"
        assert state["pairs"]["USDJPY"]["inserted"] == 12
    finally:
        app.close()


def test_run_service_keeps_resources_while_the_promote_thread_runs(tmp_path):
    app = _seam_app(tmp_path, FakeRunner([]))
    joins: list = []
    app.history_promote_tick = SimpleNamespace(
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


def test_run_service_closes_normally_when_the_promote_thread_has_stopped(tmp_path):
    app = _seam_app(tmp_path, FakeRunner([]))
    app.history_promote_tick = SimpleNamespace(join=lambda timeout=None: True)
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
