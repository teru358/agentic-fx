"""換算できない決済でも、注文に保存した発注時のレートで損益が口座に載る。"""
import math
from datetime import timedelta

import pytest

from agentic_fx.core import accounting
from agentic_fx.core.contracts import Bar
from agentic_fx.store import orders

from tests.core._fund_system import NOW, SETTINGS, Crash, System

LATER = NOW + timedelta(minutes=1)
CLOSE_PRICE = 1.0950


def _opened(tmp_path, usd: float = 150.0) -> dict:
    system = System(tmp_path, usd=usd)
    assert system.open(system.mission())["result"] == "opened"
    row = system.row()
    system.close_process()
    return row


def _expected(row: dict, rate: float, price: float = CLOSE_PRICE) -> float:
    gross = (price - row["avg_fill_price"]) * 100_000 * row["quantity"]
    return gross * rate - SETTINGS.risk.commission_per_lot * row["quantity"]


def _assert_on_account(system: System, rate: float, source: str, price: float = CLOSE_PRICE):
    row = system.row()
    assert row["status"] == "closed"
    pnl = _expected(row, rate, price)
    assert row["realized_pnl"] == pytest.approx(pnl)
    assert pnl < 0
    balance, equity = system.broker.equity()
    assert balance == equity == pytest.approx(1_000_000 + pnl)
    [closed] = system.log("order_closed")
    assert f"rate={source}" in closed


def test_the_order_keeps_the_rate_used_by_the_gate(tmp_path):
    assert _opened(tmp_path)["entry_quote_rate"] == 150.0


def test_the_snapshot_open_path_keeps_the_snapshot_rate(tmp_path):
    from agentic_fx.core.contracts import Origin, TradeIntent
    system = System(tmp_path, usd=149.0)
    intent = TradeIntent.from_llm_dict(
        {"action": "open", "pair": "EURUSD", "direction": "long", "entry_type": "market",
         "horizon": "day", "stop_loss": 1.095, "take_profit": 1.11, "reasoning": "t"},
        origin=Origin.SCHEDULER, ref_price=system.executor.quote_fn("EURUSD").ask)
    iid, _ = system.executor.record_and_validate_intent(intent, system.mission())
    snapshot = system.executor.gather_open_snapshot(intent, exposure_pairs=[])
    system.rates.usd = 160.0

    system.executor.open_from_snapshot(intent, iid, snapshot, max_snapshot_age_sec=60)

    assert system.row()["entry_quote_rate"] == 149.0


def test_the_saved_rate_cannot_be_changed(tmp_path):
    system = System(tmp_path)
    system.open(system.mission())

    with pytest.raises(ValueError, match="immutable"):
        orders.update_fields(system.conn, 1, now=NOW, entry_quote_rate=1.0)


@pytest.mark.parametrize("current, last_good, rate, source", [
    (None, None, 150.0, "entry"),
    (None, 155.0, 155.0, "last_good"),
    (160.0, 155.0, 160.0, "current"),
])
@pytest.mark.parametrize("path", ["direct", "snapshot"])
def test_the_rate_is_current_then_last_good_then_entry(
        tmp_path, path, current, last_good, rate, source):
    _opened(tmp_path)
    system = System(tmp_path, now=LATER, usd=last_good)
    if last_good is not None:
        system.executor.resolve_close_rate("USD", LATER)
    system.rates.usd = current
    row = system.row()

    if path == "direct":
        system.executor.close_order(row, CLOSE_PRICE, "llm_close")
    else:
        snapshot = system.executor.gather_close_snapshot(row)
        system.executor.close_order_from_snapshot(row, snapshot, "llm_close")

    price = system.row()["close_price"]
    _assert_on_account(system, rate, source, price)
    degraded = system.log("close_pnl_rate_degraded")
    if source == "current":
        assert degraded == []
    else:
        text = {"entry": "発注時に保存したレート", "last_good": "最後の健全レート"}[source]
        [line] = degraded
        assert text in line and "no rate for USD" in line and "次回同期" not in line


def test_a_stop_hit_right_after_start_counts_toward_the_daily_loss(tmp_path):
    _opened(tmp_path)
    ts = NOW + timedelta(minutes=1)
    system = System(tmp_path, now=ts, usd=None)
    system.bars["EURUSD"] = Bar("EURUSD", "1m", ts, 1.1000, 1.1001, 1.0900, 1.0920, 0.0)
    at = ts + timedelta(seconds=90)

    system.tick(at)

    row = system.row()
    _assert_on_account(system, 150.0, "entry", row["close_price"])
    equity, _hwm = accounting.current_account(system.conn, at)
    base = accounting.daily_start_equity(system.conn, at)
    assert equity == pytest.approx(1_000_000 + row["realized_pnl"])
    assert base - equity == pytest.approx(-row["realized_pnl"])


@pytest.mark.parametrize("current, rate, source", [
    (None, 150.0, "entry"), (160.0, 160.0, "current")])
def test_a_close_retried_after_a_crash_uses_the_same_order_of_rates(
        tmp_path, current, rate, source):
    _opened(tmp_path)
    system = System(tmp_path, now=LATER)
    system.broker.crash = ("close", "before")
    with pytest.raises(Crash):
        system.executor.close_order(system.row(), CLOSE_PRICE, "sl")
    system.close_process()

    system = System(tmp_path, now=LATER, usd=current)
    assert system.row()["status"] == "closing"
    system.tick(LATER)

    _assert_on_account(system, rate, source)
    assert "reason=sl" in system.log("order_closed")[0]


@pytest.mark.parametrize("stored", [None, 0.0, -150.0, math.inf, "150"])
def test_an_unusable_saved_rate_leaves_the_pnl_undetermined(tmp_path, stored):
    _opened(tmp_path)
    system = System(tmp_path, now=LATER, usd=None)
    system.conn.execute("UPDATE orders SET entry_quote_rate=?", (stored,))
    if stored == "150":
        # REAL の列は数に読める文字列を数にするので、数に読めない値で確かめる
        system.conn.execute("UPDATE orders SET entry_quote_rate='abc'")
    system.conn.commit()

    system.executor.close_order(system.row(), CLOSE_PRICE, "sl")

    assert system.row()["status"] == "closed"
    assert system.row()["realized_pnl"] is None
    [line] = system.log("close_pnl_rate_degraded")
    assert "未確定" in line and "次回同期" not in line
    assert "rate=none" in system.log("order_closed")[0]
