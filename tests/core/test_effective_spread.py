"""実 spread と設定値の大きいほうで、新規の RR・数量・損失額・総リスクを測る。"""
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from agentic_fx.core import risk_gate, sizing
from agentic_fx.core.contracts import (
    ConversionRate, Horizon, InstrumentSpec, Origin, Quote, TradeIntent)
from agentic_fx.core.risk_gate import GateContext, evaluate
from tests.core.test_risk_gate import RISK

NOW = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
SPECS = {
    "USDJPY": InstrumentSpec("USDJPY", 0.01, 0.01, 50.0, 0.01, 100_000, "USD", "JPY"),
    "EURUSD": InstrumentSpec("EURUSD", 0.0001, 0.01, 50.0, 0.01, 100_000, "EUR", "USD"),
}
BASE = {"USDJPY": 148.50, "EURUSD": 1.1000}
# 1.0 pips の実測でも、引き算の誤差で設定値を僅かに上回る価格の組
NOISY_PAIR = {"USDJPY": (148.51, 148.52), "EURUSD": (1.1018, 1.1019)}


def quote_for(pair, observed_pips=None, *, prices=None):
    pip = SPECS[pair].pip_size
    bid, ask = prices or (BASE[pair] - pip / 2, BASE[pair] + pip / 2)
    observed = ask - bid if prices else (
        None if observed_pips is None else observed_pips * pip)
    return Quote(pair, bid, ask, NOW, "test", observed_spread=observed)


def run(pair, direction, quote, *, tp_pips=80, sl_pips=40, existing=0.0, risk=RISK):
    spec = SPECS[pair]
    pip, entry = spec.pip_size, BASE[pair]
    sign = 1 if direction == "long" else -1
    intent = TradeIntent.from_llm_dict(
        {"action": "open", "pair": pair, "direction": direction, "entry_type": "limit",
         "horizon": "day", "limit_price": entry, "expires_in": "4h",
         "stop_loss": entry - sign * sl_pips * pip,
         "take_profit": entry + sign * tp_pips * pip, "reasoning": "t"},
        origin=Origin.SCHEDULER)
    quote_rate = 1.0 if pair == "USDJPY" else 150.0
    base_rate = 148.5 if pair == "USDJPY" else 165.0
    ctx = GateContext(
        quote=quote, spec=spec, equity=1_000_000.0, hwm=1_000_000.0,
        daily_start_equity=1_000_000.0, open_position_count=0,
        existing_risk_account=existing, existing_notional_account=0.0,
        kill_switch_latched=False, has_unresolved_unknown=False, now=NOW,
        account_currency="JPY",
        quote_to_account=ConversionRate(quote_rate, spec.quote_currency, "JPY", (NOW,)),
        base_to_account=ConversionRate(base_rate, spec.base_currency, "JPY", (NOW,)))
    return evaluate(intent, ctx, risk)


CASES = [(p, d) for p in ("USDJPY", "EURUSD") for d in ("long", "short")]


@pytest.mark.parametrize("pair,direction", CASES)
def test_smaller_or_missing_observation_keeps_the_configured_value(pair, direction):
    baseline = run(pair, direction, quote_for(pair, None))
    for quote in (quote_for(pair, 0.4), quote_for(pair, 0.0), quote_for(pair, 1.0),
                  quote_for(pair, prices=NOISY_PAIR[pair])):
        result = run(pair, direction, quote)
        assert result.spread_source == "configured"
        assert result.spread == 1.0 * SPECS[pair].pip_size
        assert result.size == baseline.size and result.reasons == baseline.reasons


@pytest.mark.parametrize("pair", ["USDJPY", "EURUSD"])
def test_the_noisy_pair_really_exceeds_without_a_tolerance(pair):
    bid, ask = NOISY_PAIR[pair]
    assert ask - bid > 1.0 * SPECS[pair].pip_size


@pytest.mark.parametrize("pair,direction", CASES)
def test_a_wider_observation_moves_quantity_and_loss(pair, direction):
    configured = run(pair, direction, quote_for(pair, None))
    wide = run(pair, direction, quote_for(pair, 4.4))
    assert wide.spread_source == "measured"
    assert wide.accepted and configured.accepted
    assert wide.size.loss_per_lot > configured.size.loss_per_lot
    assert wide.size.quantity < configured.size.quantity


@pytest.mark.parametrize("pair,direction", CASES)
def test_a_wider_observation_rejects_on_reward_risk_with_the_spread_in_the_text(
        pair, direction):
    # (64-1)/(40+1)=1.54 は通り、(64-4.4)/(40+4.4)=1.34 は通らない
    assert run(pair, direction, quote_for(pair, None), tp_pips=64).accepted
    wide = run(pair, direction, quote_for(pair, 4.4), tp_pips=64)
    assert wide.reasons == ["rr 1.34 < 1.5 (spread 4.4pips measured)"]
    plain = run(pair, direction, quote_for(pair, None), tp_pips=50)
    assert plain.reasons == ["rr 1.20 < 1.5"]


def test_total_risk_counts_the_new_order_at_the_wider_spread():
    configured = run("USDJPY", "long", quote_for("USDJPY", None))
    cap = 1_000_000 * RISK.max_total_risk_pct / 100
    wide = run("USDJPY", "long", quote_for("USDJPY", 4.4))
    wide_new = wide.size.quantity * wide.size.loss_per_lot
    # 広い spread の新規分だけがちょうど収まる既存分を置き、1 だけ超えさせる
    assert run("USDJPY", "long", quote_for("USDJPY", 4.4),
               existing=cap - wide_new).accepted
    over = run("USDJPY", "long", quote_for("USDJPY", 4.4), existing=cap - wide_new + 1)
    assert len(over.reasons) == 1
    assert over.reasons[0].startswith("total risk")
    assert over.reasons[0].endswith("(spread 4.4pips measured)")
    plain = run("USDJPY", "long", quote_for("USDJPY", None), existing=cap)
    assert plain.reasons == [f"total risk {cap + configured.size.quantity * configured.size.loss_per_lot:.0f} > cap {cap:.0f}"]


def test_a_sizing_failure_names_the_measured_spread():
    # 最小 lot でも上限を超える損切り幅
    result = run("USDJPY", "long", quote_for("USDJPY", 4.4), sl_pips=600, tp_pips=1500,
                 risk=RISK.model_copy(update={"pair_rules": {
                     "USDJPY": RISK.pair_rules["USDJPY"].model_copy(
                         update={"sl_distance_max_pips": 1000})}}))
    assert result.reasons[0].startswith("sizing failed:")
    assert result.reasons[0].endswith("(spread 4.4pips measured)")


@pytest.mark.parametrize("observed", [float("nan"), float("inf"), -0.01])
def test_an_unusable_observation_is_rejected_by_the_gate(observed):
    quote = replace(quote_for("USDJPY"), observed_spread=observed)
    result = run("USDJPY", "long", quote)
    assert result.reasons == ["invalid context data (fail closed): observed_spread"]


def test_a_pair_without_rules_is_still_reported_as_such():
    result = run("USDJPY", "long", quote_for("USDJPY", 4.4),
                 risk=RISK.model_copy(update={"pair_rules": {}}))
    assert "pair_rules missing for USDJPY" in result.reasons
    assert "sizing failed: pair_rules missing for USDJPY" in result.reasons


@pytest.mark.parametrize("fn", [risk_gate.entry_reasons, sizing.compute_size,
                                sizing.exceeds_trade_risk])
def test_the_spread_is_a_required_keyword(fn):
    import inspect
    parameter = inspect.signature(fn).parameters["spread"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty


def test_a_quote_cannot_be_built_without_saying_whether_the_spread_was_observed():
    with pytest.raises(TypeError, match="observed_spread"):
        Quote("USDJPY", 148.49, 148.51, NOW, "test")
