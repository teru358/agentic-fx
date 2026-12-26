from dataclasses import replace
import json

import pytest

from agentic_fx.runners.base import MissionResult
from tests.loops.test_trade_loop import _loop, QUOTE
from tests.loops.test_trade_loop_signal import _add_signal


@pytest.mark.parametrize("trigger", ["cron", "signal"])
@pytest.mark.parametrize("direction", ["long", "short"])
@pytest.mark.parametrize("shift,expected", [(0.0, "opened"), (0.3, "rejected")])
def test_mission_reference_slippage(tmp_path, trigger, direction, shift, expected):
    payload = {"action": "open", "pair": "USDJPY", "direction": direction,
               "entry_type": "market", "horizon": "day",
               "stop_loss": 147.0 if direction == "long" else 150.0,
               "take_profit": 151.5 if direction == "long" else 145.5,
               "ref_price": 1.0}
    output = payload if trigger == "cron" else {"decision": "accept", "reject_code": None}
    conn, loop, runner, _ = _loop(tmp_path, [MissionResult("completed", output, [])])
    if trigger == "signal":
        _add_signal(conn, direction=direction)
        conn.execute("UPDATE signals SET payload_json=?", (json.dumps(payload),))
    started = False
    original = runner.run
    def run(mission):
        nonlocal started
        started = True
        return original(mission)
    runner.run = run
    def quote(pair):
        return replace(QUOTE, bid=QUOTE.bid + (shift if started else 0),
                       ask=QUOTE.ask + (shift if started else 0))
    loop.executor.quote_fn = quote
    out = loop.run_once(trigger)
    assert out["result"] == expected
    if shift:
        assert any("slippage" in reason for reason in out["reasons"])
    row = conn.execute("SELECT payload_json FROM trade_intents").fetchone()
    assert json.loads(row[0])["ref_price"] == (QUOTE.ask if direction == "long" else QUOTE.bid)


@pytest.mark.parametrize("trigger", ["cron", "signal"])
@pytest.mark.parametrize("kind,expected", [("market", "rejected"), ("limit", "pending"), ("hold", "hold")])
def test_failed_start_quote(tmp_path, trigger, kind, expected):
    if trigger == "signal" and kind == "hold":
        pytest.skip("signal decision has no hold")
    payload = {"action": "open", "pair": "USDJPY", "direction": "long",
               "entry_type": kind, "horizon": "day", "stop_loss": 147.0,
               "take_profit": 151.5, "ref_price": 148.51}
    if kind == "limit":
        payload.update(limit_price=148.2, expires_in="4h")
    if kind == "hold":
        payload = {"action": "hold"}
    output = payload if trigger == "cron" else {"decision": "accept", "reject_code": None}
    conn, loop, runner, _ = _loop(tmp_path, [MissionResult("completed", output, [])])
    if trigger == "signal":
        _add_signal(conn)
        conn.execute("UPDATE signals SET payload_json=?", (json.dumps(payload),))
    started = False
    original = runner.run
    def run(mission):
        nonlocal started
        started = True
        return original(mission)
    runner.run = run
    def quote(pair):
        if not started:
            raise RuntimeError("unavailable")
        return QUOTE
    loop.executor.quote_fn = quote
    out = loop.run_once(trigger)
    assert out["result"] == expected
    if kind == "market":
        assert "reference" in out["reasons"][0]


def test_cron_collects_each_pair_before_runner_without_core_lock(tmp_path):
    conn, loop, runner, _ = _loop(tmp_path, [MissionResult(
        "completed", {"action": "hold"}, [])])
    loop.settings = loop.settings.model_copy(update={"pairs": ["EURUSD", "USDJPY"]})
    calls = []
    def quote(pair):
        assert not loop._core_lock._is_owned()
        calls.append(pair)
        if pair == "EURUSD":
            raise RuntimeError("unavailable")
        return QUOTE
    original = runner.run
    def run(mission):
        assert calls == ["EURUSD", "USDJPY"]
        return original(mission)
    loop.executor.quote_fn = quote
    runner.run = run
    assert loop.run_once("cron")["result"] == "hold"


def test_cron_uses_the_quote_of_the_ordered_pair(tmp_path):
    payload = {"action": "open", "pair": "USDJPY", "direction": "long",
               "entry_type": "market", "horizon": "day",
               "stop_loss": 147.0, "take_profit": 151.5}
    conn, loop, _, _ = _loop(tmp_path, [MissionResult("completed", payload, [])])
    loop.settings = loop.settings.model_copy(update={"pairs": ["EURUSD", "USDJPY"]})
    other = replace(QUOTE, bid=1.1000, ask=1.1002)
    loop.executor.quote_fn = lambda pair: QUOTE if pair == "USDJPY" else other
    loop.run_once("cron")
    row = conn.execute("SELECT payload_json FROM trade_intents").fetchone()
    assert json.loads(row[0])["ref_price"] == QUOTE.ask


@pytest.mark.parametrize("pairs,expected", [(["USDJPY"], ["USDJPY"]), (["EURUSD"], [])])
def test_signal_collects_only_a_tradable_pair_without_core_lock(tmp_path, pairs, expected):
    conn, loop, runner, _ = _loop(tmp_path, [MissionResult(
        "completed", {"decision": "accept", "reject_code": None}, [])])
    _add_signal(conn)
    loop.settings = loop.settings.model_copy(update={"pairs": pairs})
    calls, before_run = [], []
    def quote(pair):
        calls.append((pair, loop._core_lock._is_owned()))
        return QUOTE
    original = runner.run
    def run(mission):
        before_run.append(list(calls))
        return original(mission)
    loop.executor.quote_fn = quote
    runner.run = run
    loop.run_once("signal")
    assert before_run == [[(pair, False) for pair in expected]]
