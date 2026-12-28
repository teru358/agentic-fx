"""中間値だけの気配 (実測の売値・買値が無い) で約定価格を決めるときは、設定値の spread を費用に数える。"""
from dataclasses import replace
from datetime import timedelta

import pytest

from agentic_fx.core import sizing
from agentic_fx.core.contracts import Origin, Quote, TradeIntent
from agentic_fx.core.risk_gate import evaluate
from agentic_fx.store import order_protection, orders

from tests.core.test_executor import _open_intent, _setup
from tests.core.test_risk_gate import NOW, RISK, SPEC, _ctx, _intent
from tests.core.test_scheduler_protection import D, M, World

RULE = RISK.pair_rules["USDJPY"]
SPREAD = RULE.assumed_spread_pips * SPEC.pip_size
HALF = SPREAD / 2
MID = 148.50


def mid_quote(source="yfinance", ts=NOW):
    return Quote("USDJPY", MID, MID, ts, source, observed_spread=None)


@pytest.mark.parametrize("source", ["yfinance", "twelvedata"])
def test_a_mid_only_quote_gets_half_the_configured_spread_on_each_side(source):
    bid, ask = sizing.fill_sides(mid_quote(source), RULE, SPEC)
    assert (bid, ask) == (pytest.approx(MID - HALF), pytest.approx(MID + HALF))


@pytest.mark.parametrize("quote", [
    Quote("USDJPY", 148.49, 148.53, NOW, "mt5", observed_spread=148.53 - 148.49),
    Quote("USDJPY", MID, MID, NOW, "mt5", observed_spread=None),          # 売値と買値が同じ tick
    Quote("USDJPY", MID, MID, NOW, "mt5-live", observed_spread=None),
    Quote("USDJPY", 148.49, 148.51, NOW, "twelvedata", observed_spread=None),
    Quote("USDJPY", MID, MID, NOW, "test", observed_spread=0.0),
])
def test_a_quote_with_real_sides_is_left_as_it_is(quote):
    assert sizing.fill_sides(quote, RULE, SPEC) == (quote.bid, quote.ask)


def test_a_pair_without_a_rule_is_left_as_it_is():
    assert sizing.fill_sides(mid_quote(), None, SPEC) == (MID, MID)


def _market(direction, **over):
    long = direction == "long"
    return _intent(direction=direction, entry_type="market", limit_price=None,
                   expires_in=None, stop_loss=148.00 if long else 149.00,
                   take_profit=149.60 if long else 147.40, **over)


@pytest.mark.parametrize("direction,sign", [("long", 1), ("short", -1)])
def test_the_gate_estimate_covers_the_loss_of_a_mid_only_market_entry(direction, sign):
    r = evaluate(_market(direction), _ctx(quote=mid_quote()), RISK)
    assert r.accepted, r.reasons
    assert r.entry_price == pytest.approx(MID + sign * HALF)
    assert r.spread == pytest.approx(SPREAD)
    sl = 148.00 if sign > 0 else 149.00
    qty = r.size.quantity
    actual = sign * (r.entry_price - sl) * SPEC.contract_size * qty   # SL の価格で決済
    estimate = qty * r.size.loss_per_lot - qty * RISK.commission_per_lot
    # 検査の上乗せは、売値・買値のある気配と同じ spread 1 回分だけ
    assert estimate - actual == pytest.approx(SPREAD * SPEC.contract_size * qty)


def test_the_slippage_check_compares_quotes_not_the_added_cost():
    tight = RISK.model_copy(update={"max_slippage_pct": HALF / MID * 100 / 2})
    r = evaluate(_market("long", ref_price=MID), _ctx(quote=mid_quote()), tight)
    assert r.accepted, r.reasons


@pytest.mark.parametrize("direction,sign", [("long", 1), ("short", -1)])
def test_open_and_llm_close_on_a_mid_quote_cost_exactly_one_spread(tmp_path, direction, sign):
    conn, ex, _, mid = _setup(tmp_path)
    ex.quote_fn = lambda p: mid_quote()
    intent = _open_intent(direction=direction, entry_type="market", limit_price=None,
                          expires_in=None, stop_loss=148.00 if sign > 0 else 149.00,
                          take_profit=149.60 if sign > 0 else 147.40)
    oid = ex.handle_intent(intent, mid)["order_id"]
    row = orders.get(conn, oid)
    assert row["avg_fill_price"] == pytest.approx(MID + sign * HALF)
    close = TradeIntent.from_llm_dict({"action": "close", "order_id": oid},
                                      origin=Origin.SCHEDULER)
    assert ex.handle_intent(close, mid)["result"] == "closed"
    row = orders.get(conn, oid)
    assert row["realized_pnl"] == pytest.approx(-SPREAD * SPEC.contract_size * row["quantity"])


@pytest.mark.parametrize("direction,sign", [("long", 1), ("short", -1)])
def test_the_close_snapshot_uses_the_closing_side(tmp_path, direction, sign):
    conn, ex, _, mid = _setup(tmp_path)
    ex.quote_fn = lambda p: mid_quote()
    snapshot = ex.gather_close_snapshot({"id": 1, "pair": "USDJPY", "direction": direction})
    assert snapshot.price == pytest.approx(MID - sign * HALF)


def test_the_day_close_at_a_mid_quote_pays_the_closing_half(tmp_path):
    w = World(tmp_path)
    w.executor.quote_fn = lambda p: Quote(p, 148.5, 148.5, D + 2 * M, "yfinance",
                                          observed_spread=None)
    oid = w.held(at=D - 2 * M, horizon="day")
    w.add(D - 2 * M, 148.2, 148.2)
    w.tick(D + 4 * M)
    row = w.row(oid)
    assert (row["status"], row["close_reason"]) == ("closed", "day_rollover")
    assert row["close_price"] == pytest.approx(148.5 - HALF)


def test_a_close_retry_without_a_stored_price_uses_the_closing_side(tmp_path):
    w = World(tmp_path)
    w.executor.quote_fn = lambda p: mid_quote()
    oid = w.held()
    assert order_protection.get(w.conn, oid) is None
    assert w.sched._retry_price(w.row(oid)) == pytest.approx(MID - HALF)


@pytest.mark.parametrize("direction,sign", [("long", 1), ("short", -1)])
def test_a_mid_quote_trades_like_the_same_two_sided_quote_and_stays_within_the_estimate(
        tmp_path, direction, sign):
    two_sided = Quote("USDJPY", MID - HALF, MID + HALF, NOW, "mt5", observed_spread=SPREAD)
    sl = 148.00 if sign > 0 else 149.00
    seen = []
    for i, quote in enumerate((mid_quote(), two_sided)):
        (tmp_path / str(i)).mkdir()
        conn, ex, _, mid = _setup(tmp_path / str(i))
        ex.quote_fn = lambda p, quote=quote: quote
        intent = _open_intent(direction=direction, entry_type="market", limit_price=None,
                              expires_in=None, stop_loss=sl,
                              take_profit=149.60 if sign > 0 else 147.40)
        oid = ex.handle_intent(intent, mid)["order_id"]
        row = orders.get(conn, oid)
        gate = evaluate(_market(direction), _ctx(quote=quote), RISK)
        ex.close_order(row, sl, reason="sl")                      # SL の価格で決済
        loss = -orders.get(conn, oid)["realized_pnl"]
        estimate = row["quantity"] * ((abs(row["avg_fill_price"] - sl) + SPREAD)
                                      * SPEC.contract_size + RISK.commission_per_lot)
        assert loss <= estimate
        seen.append((row["avg_fill_price"], row["quantity"], loss, gate.size.loss_per_lot))
    assert seen[0] == pytest.approx(seen[1])
