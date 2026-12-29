"""約定したときの決済通貨→口座通貨の換算率を、約定の遷移と同じ transaction で注文に残す。"""
from datetime import timedelta

import pytest

from agentic_fx.backtest.metrics import _closed_metrics
from agentic_fx.core import sizing
from agentic_fx.core.contracts import Bar, ConversionRate, Origin, TradeIntent
from agentic_fx.ops.performance_view import _risk_multiple

from tests.core._fund_system import NOW, SETTINGS, SPEC, System

BAR_AT = NOW + timedelta(minutes=1)
TICK_AT = BAR_AT + timedelta(seconds=90)


def _dipping_bar(spread=None) -> Bar:
    return Bar("EURUSD", "1m", BAR_AT, 1.1000, 1.1001, 1.0980, 1.0995, 0.0, spread=spread)


def _placed(tmp_path) -> System:
    system = System(tmp_path, usd=150.0)
    assert system.open(system.mission(), "limit")["result"] == "pending"
    assert system.row()["fill_quote_rate"] is None
    system.tick(NOW)  # 約定は、許し始めた時刻より後の足からしか起きない
    return system


def test_a_market_order_keeps_the_rate_of_the_gate_as_its_fill_rate(tmp_path):
    system = System(tmp_path, usd=150.0)
    assert system.open(system.mission())["result"] == "opened"
    assert system.row()["fill_quote_rate"] == 150.0


def test_the_snapshot_open_path_keeps_the_snapshot_rate_as_the_fill_rate(tmp_path):
    system = System(tmp_path, usd=149.0)
    intent = TradeIntent.from_llm_dict(
        {"action": "open", "pair": "EURUSD", "direction": "long", "entry_type": "market",
         "horizon": "day", "stop_loss": 1.095, "take_profit": 1.11, "reasoning": "t"},
        origin=Origin.SCHEDULER, ref_price=system.executor.quote_fn("EURUSD").ask)
    iid, _ = system.executor.record_and_validate_intent(intent, system.mission())
    snapshot = system.executor.gather_open_snapshot(intent, exposure_pairs=[])
    system.rates.usd = 160.0

    system.executor.open_from_snapshot(intent, iid, snapshot, max_snapshot_age_sec=60)

    assert system.row()["fill_quote_rate"] == 149.0


@pytest.mark.parametrize("bar_spread", [None, 0.0001], ids=["configured", "reservation"])
def test_a_limit_fill_keeps_the_rate_of_the_recheck_not_the_one_of_the_order(
        tmp_path, bar_spread):
    system = _placed(tmp_path)
    system.rates.usd = 145.0  # 率が上がると 1 取引のリスク上限で止まるので、下げる
    system.bars["EURUSD"] = _dipping_bar(bar_spread)

    system.tick(TICK_AT)

    row = system.row()
    assert row["status"] == "open"
    assert (row["entry_quote_rate"], row["fill_quote_rate"]) == (150.0, 145.0)


@pytest.mark.parametrize("bar_spread", [None, 0.0001], ids=["configured", "reservation"])
def test_the_saved_rate_is_the_very_one_the_recheck_used(tmp_path, monkeypatch, bar_spread):
    system = _placed(tmp_path)
    calls = [150.0]

    def moving(ccy, account_ccy, now, *, deadline_check=None):
        if ccy != "USD":
            return system.rates(ccy, account_ccy, now)
        calls.append(calls[-1] - 0.5)
        return ConversionRate(calls[-1], ccy, account_ccy, (now,))

    system.executor.rate_fn = moving
    checked = []
    real = sizing.exceeds_trade_risk

    def spy(**kwargs):
        checked.append(kwargs["quote_to_account"].value)
        return real(**kwargs)

    monkeypatch.setattr(sizing, "exceeds_trade_risk", spy)
    system.bars["EURUSD"] = _dipping_bar(bar_spread)

    system.tick(TICK_AT)

    assert system.row()["status"] == "open"
    assert system.row()["fill_quote_rate"] == checked[-1]


def test_a_limit_stays_unfilled_while_the_rate_cannot_be_read(tmp_path):
    system = _placed(tmp_path)
    system.rates.usd = None
    system.bars["EURUSD"] = _dipping_bar()

    system.tick(TICK_AT)

    row = system.row()
    assert (row["status"], row["filled_at"], row["fill_quote_rate"]) == ("pending_fill", None, None)


@pytest.mark.parametrize("entry_type", ["market", "limit"])
def test_the_rate_is_written_by_the_same_update_as_the_fill_time(tmp_path, entry_type):
    system = System(tmp_path, usd=150.0)
    system.conn.execute(
        "CREATE TEMP TRIGGER fill_needs_rate AFTER UPDATE ON orders "
        "WHEN NEW.filled_at IS NOT NULL AND NEW.fill_quote_rate IS NULL "
        "BEGIN SELECT RAISE(ABORT, 'filled without a rate'); END")
    system.conn.commit()
    assert system.open(system.mission(), entry_type)["result"] in ("opened", "pending")
    system.tick(NOW)
    system.bars["EURUSD"] = _dipping_bar()

    system.tick(TICK_AT)

    assert system.row()["filled_at"] is not None
    assert system.row()["fill_quote_rate"] == 150.0


def test_r_reads_the_fill_rate_the_scheduler_wrote_and_the_pnl_uses_the_close_rate(tmp_path):
    system = _placed(tmp_path)
    system.rates.usd = 145.0
    system.bars["EURUSD"] = _dipping_bar()
    system.tick(TICK_AT)
    system.rates.usd = 120.0
    system.executor.close_order(system.row(), 1.1030, "llm_close")
    row = system.row()

    contract = SPEC.contract_size * row["quantity"]
    commission = SETTINGS.risk.commission_per_lot * row["quantity"]
    assert row["realized_pnl"] == pytest.approx(
        (1.1030 - row["avg_fill_price"]) * contract * 120.0 - commission)
    expected = row["realized_pnl"] / ((row["avg_fill_price"] - row["stop_loss"]) * contract * 145.0)
    (*_, r_values) = _closed_metrics([row], "JPY")
    assert r_values == [pytest.approx(expected)]
    screen = _risk_multiple(row, "JPY", '{"stop_loss": %r}' % row["stop_loss"])
    assert screen == (pytest.approx(expected), False)
