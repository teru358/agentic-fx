"""本物の build_app で、producer の状態が戦略の一覧に出ることを確かめる。"""
from __future__ import annotations

import shutil
from datetime import timedelta

import pytest
import yaml

from agentic_fx.core.contracts import Bar
from agentic_fx.ops.contracts import Principal
from agentic_fx.store import ohlcv
from tests import test_e2e_plugin_signal as e2e
from tests.test_e2e_plugin_signal import (
    H, NOW_PRODUCER, _build_app, _install_settings, _submit_and_approve, _write_plugin)
from tests.test_service_app import _no_real_network


def _row(app):
    data = app.ops.supervise_strategies(Principal.SUPERVISOR)
    assert [r["name"] for r in data["strategies"]] == ["sma_cross"]
    return data["strategies"][0]["live_evaluation"]


def _judge(app, now):
    app.scheduler.unlocked_state_fn = lambda: "ready"
    app.scheduler.on_signal_maintenance(now)


def _bars(conn, count, end):
    ohlcv.upsert_cache_bars(
        conn, [Bar("USDJPY", "1h", end - timedelta(hours=count - 1 - i),
                   150.0, 150.0, 150.0, 150.0, 10.0) for i in range(count)],
        source="yfinance")


def test_listing_follows_the_running_producer(tmp_path):
    _install_settings(tmp_path)
    _submit_and_approve(tmp_path)
    with _no_real_network():
        app = _build_app(tmp_path, runner=None, bars={})
        try:
            pair = {"pair": "USDJPY", "state": "not_yet", "last_evaluated_at": None,
                    "last_bar_time": None}
            assert _row(app) == {"state": "loaded", "pairs": [pair]}

            _bars(app.conn_core, 3, H)
            _judge(app, NOW_PRODUCER)
            blocked = _row(app)["pairs"][0]
            assert blocked["state"] == "blocked"
            assert blocked["reason"] == "insufficient_bars"
            assert blocked["available_bars"] == 3 < blocked["required_bars"]

            _bars(app.conn_core, 250, H)
            _judge(app, NOW_PRODUCER)
            assert _row(app)["pairs"] == [{
                "pair": "USDJPY", "state": "judged",
                "last_evaluated_at": NOW_PRODUCER.isoformat(),
                "last_bar_time": H.isoformat()}]
        finally:
            app.close()


def test_a_strategy_deployed_after_startup_awaits_a_restart(tmp_path):
    _install_settings(tmp_path)
    with _no_real_network():
        app = _build_app(tmp_path, runner=None, bars={})
        try:
            _submit_and_approve(tmp_path)
            assert _row(app) == {"state": "awaiting_restart"}
        finally:
            app.close()


def test_a_later_request_that_lapsed_does_not_hide_the_approval(tmp_path):
    _install_settings(tmp_path)
    with _no_real_network():
        app = _build_app(tmp_path, runner=None, bars={})
        try:
            _submit_and_approve(tmp_path)
            app.conn_core.execute(
                "INSERT INTO approval_requests (kind, payload_json, status, created_at, decided_at) "
                "SELECT kind, payload_json, 'expired', created_at, '2099-01-01T00:00:00+00:00' "
                "FROM approval_requests WHERE status='approved' AND payload_json LIKE '%sma_cross%'")
            app.conn_core.commit()
            assert _row(app) == {"state": "awaiting_restart"}
        finally:
            app.close()


def test_an_unapproved_version_is_not_said_to_await_a_restart(tmp_path):
    _install_settings(tmp_path)
    _write_plugin(tmp_path)
    with _no_real_network():
        app = _build_app(tmp_path, runner=None, bars={})
        try:
            assert _row(app) == {"state": "not_approved"}
        finally:
            app.close()


def test_a_strategy_whose_indicator_is_unresolved_at_startup_is_reported(
        tmp_path, monkeypatch):
    source = tmp_path / "source"
    shutil.copytree(e2e._SMA_CROSS_DIR, source)
    config = source / "config.yaml"
    config.write_text(
        config.read_text(encoding="utf-8")
        + "indicators:\n  missing: {plugin: no_such_indicator, pin: '" + "0" * 64 + "'}\n",
        encoding="utf-8")
    monkeypatch.setattr(e2e, "_SMA_CROSS_DIR", source)
    _install_settings(tmp_path)
    _submit_and_approve(tmp_path)
    with _no_real_network():
        app = _build_app(tmp_path, runner=None, bars={})
        try:
            assert _row(app) == {"state": "excluded_at_startup",
                                 "reason": "indicator_unresolved"}
        finally:
            app.close()


def test_a_strategy_removed_at_startup_is_reported(tmp_path, monkeypatch):
    # 保持の期間 (20 日) には収まらない本数を要る版にする
    source = tmp_path / "source"
    shutil.copytree(e2e._SMA_CROSS_DIR, source)
    config = source / "config.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace(
        "max_bars: 200", "max_bars: 800"), encoding="utf-8")
    monkeypatch.setattr(e2e, "_SMA_CROSS_DIR", source)
    _install_settings(tmp_path)
    _submit_and_approve(tmp_path)
    path = tmp_path / "config" / "settings.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["datafeed"]["cache_retention_days"] = 20
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    with _no_real_network():
        app = _build_app(tmp_path, runner=None, bars={})
        try:
            assert _row(app) == {"state": "excluded_at_startup",
                                 "reason": "closed_bars_unavailable"}
        finally:
            app.close()
