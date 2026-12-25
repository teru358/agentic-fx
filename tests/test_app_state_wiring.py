"""build_app の実配線 (実 file): 状態ファイルを読めない間の発注・決済・観測。"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from agentic_fx.config import load_settings
from agentic_fx.core.accounting import record_snapshot
from agentic_fx.core.app_state_health import (
    MISSING, OK, UNAVAILABLE_STATE, UNOBSERVED, UNREADABLE)
from agentic_fx.core.contracts import (
    Action, ConversionRate, Direction, EntryType, FixedClock, Horizon,
    InstrumentSpec, Origin, Quote, TradeIntent)
from agentic_fx.service import build_app
from agentic_fx.store import intents as intents_store, missions, orders
from agentic_fx.store.state import StateMissing, StateStore

NOW = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
SPEC = InstrumentSpec(
    symbol="USDJPY", pip_size=0.01, min_lot=0.01, max_lot=50.0, lot_step=0.01,
    contract_size=100_000, base_currency="USD", quote_currency="JPY")
VALID = {"initialized": True, "kill_switch_latched": False}


def _state_path(root):
    return Path(root) / "data" / "state" / "app_state.json"


def _write_state(root, payload=VALID):
    path = _state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _build(tmp_path):
    (tmp_path / "config").mkdir()
    src = open("config/settings.yaml.example", encoding="utf-8").read()
    (tmp_path / "config" / "settings.yaml").write_text(src)
    with patch("agentic_fx.service.PriceProvider") as pp, \
         patch("agentic_fx.service._check_llama_swap"):
        pp.return_value.healthcheck.return_value = "yfinance"
        pp.return_value.get_quote.return_value = Quote(
            "USDJPY", 148.49, 148.51, NOW, "test", observed_spread=None)
        pp.return_value.spec.return_value = SPEC
        pp.return_value.to_account_rate.side_effect = (
            lambda ccy, account_ccy, **kw: ConversionRate(
                1.0 if ccy == account_ccy else 148.51, ccy, account_ccy,
                (kw["reference_ts"],)))
        return build_app(
            tmp_path, settings=load_settings(tmp_path / "config" / "settings.yaml"),
            clock=FixedClock(NOW), quote_fn=lambda p: Quote(
                p, 148.49, 148.51, NOW, "test", observed_spread=None),
            spec_fn=lambda p: SPEC)


def _ready_account(app):
    record_snapshot(app.conn_core, now=NOW, balance=1_000_000, equity=1_000_000)
    with app.core_lock:
        app.executor.paper_dd_health.record_valid(NOW)
    app.scheduler.app_state_health.observe()


def _open_intent():
    return TradeIntent(action=Action.OPEN, origin=Origin.SCHEDULER,
                       reasoning="t", pair="USDJPY", direction=Direction.LONG,
                       entry_type=EntryType.MARKET, horizon=Horizon.DAY,
                       stop_loss=147.5, take_profit=152.0)


def _handle(app, intent):
    mid = missions.start(app.conn_core, "trade", "local", "m", NOW)
    with app.core_lock:
        return app.executor.handle_intent(intent, mid)


def _activity(root):
    return (Path(root) / "logs" / "activity.log").read_text(encoding="utf-8")


@pytest.fixture
def app(tmp_path, monkeypatch):
    built = _build(tmp_path)
    # データ停止の判定はここの対象ではない。常に ready として、状態ファイルだけを動かす。
    monkeypatch.setattr(type(built.outage), "state",
                        property(lambda self: "ready"))
    yield built
    built.close()


def test_the_running_store_requires_the_file_and_all_readers_share_it(app):
    assert app.state._must_exist is True
    assert app.scheduler.state is app.state
    assert app.executor.state is app.state
    assert app.ops._state_store is app.state


def test_scheduler_and_executor_get_the_same_gate_function(app):
    assert app.scheduler.state_fn is app.executor.state_fn
    assert app.scheduler.app_state_health is not None


def test_before_the_first_observation_the_gate_is_closed(app):
    health = app.scheduler.app_state_health
    assert health.value == UNOBSERVED
    assert app.executor.state_fn() == UNAVAILABLE_STATE
    health.observe()
    assert health.value == OK
    assert app.executor.state_fn() == "ready"


@pytest.mark.no_app_state_seed
def test_build_app_does_not_start_without_the_state_file(tmp_path):
    with pytest.raises(StateMissing):
        _build(tmp_path)


@pytest.mark.parametrize("how", ["missing", "corrupt"])
def test_open_after_the_observation_is_rejected_with_a_record(app, tmp_path, how):
    _ready_account(app)
    if how == "missing":
        _state_path(tmp_path).unlink()
    else:
        _state_path(tmp_path).write_text("{", encoding="utf-8")
    app.scheduler.app_state_health.observe()
    result = _handle(app, _open_intent())
    assert result["result"] == "rejected"
    assert result["reasons"] == ["app state unavailable (fail closed)"]
    assert "data state" not in result["reasons"][0]
    assert orders.list_by_status(app.conn_core, "open", "submitting",
                                 "pending_fill") in (None, [])
    assert "gate_rejected" in _activity(tmp_path)


def test_open_in_the_window_before_the_next_observation_places_no_order(
        app, tmp_path):
    _ready_account(app)
    _state_path(tmp_path).unlink()
    assert app.scheduler.app_state_health.value == OK
    with pytest.raises(StateMissing):
        _handle(app, _open_intent())
    assert not orders.list_by_status(app.conn_core, "open", "submitting",
                                     "pending_fill")


def test_open_is_accepted_when_the_state_is_readable(app):
    _ready_account(app)
    result = _handle(app, _open_intent())
    assert result["result"] != "rejected", result


@pytest.mark.parametrize("how", ["missing", "corrupt"])
def test_close_still_goes_through(app, tmp_path, how):
    _ready_account(app)
    opened = _handle(app, _open_intent())
    oid = opened["order_id"]
    assert oid is not None
    if how == "missing":
        _state_path(tmp_path).unlink()
    else:
        _state_path(tmp_path).write_text("{", encoding="utf-8")
    app.scheduler.app_state_health.observe()
    close = TradeIntent(action=Action.CLOSE, origin=Origin.SCHEDULER,
                        reasoning="t", order_id=oid)
    result = _handle(app, close)
    assert result["result"] == "closed"


def test_the_service_status_reports_the_cause_and_the_gate_closes(app, tmp_path):
    _ready_account(app)
    _state_path(tmp_path).unlink()
    app.scheduler.app_state_health.observe()
    assert app.scheduler.app_state_health.value == MISSING
    from agentic_fx.ops.contracts import Principal
    data = app.ops.status(Principal.OPS_WEB)
    assert data["kill_switch"] == {"state_error": "missing", "record_only": True}
    _write_state(tmp_path)
    app.scheduler.app_state_health.observe()
    assert app.ops.status(Principal.OPS_WEB)["kill_switch"]["record_only"] is True
    assert "state_error" not in app.ops.status(Principal.OPS_WEB)["kill_switch"]
    _state_path(tmp_path).write_text("[" * 100_000, encoding="utf-8")
    app.scheduler.app_state_health.observe()
    assert app.scheduler.app_state_health.value == UNREADABLE


@pytest.mark.parametrize("how", ["missing", "corrupt"])
def test_both_gates_close_together_after_an_observed_failure(app, tmp_path, how):
    _ready_account(app)
    if how == "missing":
        _state_path(tmp_path).unlink()
    else:
        _state_path(tmp_path).write_text("{", encoding="utf-8")
    with app.core_lock:
        app.scheduler.tick(NOW)
    assert app.scheduler.state_fn() == UNAVAILABLE_STATE
    assert app.executor.state_fn() == UNAVAILABLE_STATE
    _write_state(tmp_path)
    with app.core_lock:
        app.scheduler.tick(NOW)
    assert app.scheduler.state_fn() == "ready"
    assert app.executor.state_fn() == "ready"
