"""R の分母は約定時の換算レートで口座通貨にする。backtest と成績の画面が同じ値を出す。"""
import math

import pytest

from agentic_fx.backtest.metrics import compute_metrics
from agentic_fx.backtest.runner import BacktestResult
from agentic_fx.ops import performance_view as pv

from tests.backtest.factories import H

# 50 pips x 0.1 lot x 100,000 = 50 USD。約定時 150 円なら 7,500 円
RISK_JPY = 7_500.0


def _row(*, pair="EURUSD", pnl=15_000.0, entry_rate=140.0, fill_rate=150.0, avg=1.1000,
         stop=1.0950, qty=0.1) -> dict:
    return {"id": 1, "status": "closed", "pair": pair, "realized_pnl": pnl,
            "avg_fill_price": avg, "stop_loss": stop, "quantity": qty,
            "entry_quote_rate": entry_rate, "fill_quote_rate": fill_rate}


def _metrics(row, account_currency="JPY"):
    return compute_metrics(BacktestResult(
        orders=[row], equity_curve=[(H.isoformat(), 1_000_000.0)], start=H, end=H,
        source="dukascopy", fallback_spread_used=False, account_currency=account_currency))


def _screen(row, account_currency="JPY"):
    return pv._risk_multiple(row, account_currency, '{"stop_loss": %r}' % row["stop_loss"])


def test_the_denominator_uses_the_rate_at_the_fill_not_at_the_order():
    assert _metrics(_row())["avg_r"] == pytest.approx(15_000 / RISK_JPY)
    assert _screen(_row()) == (pytest.approx(15_000 / RISK_JPY), False)


@pytest.mark.parametrize("stored", [None, 150.0, 0.0])
def test_an_order_settled_in_the_account_currency_uses_one(stored):
    row = _row(pair="USDJPY", avg=148.0, stop=147.8, pnl=1_000.0, fill_rate=stored)
    assert _metrics(row)["avg_r"] == pytest.approx(0.5)
    assert _screen(row) == (pytest.approx(0.5), False)


def test_an_old_row_without_the_column_in_the_account_currency_still_has_an_r():
    row = _row(pair="USDJPY", avg=148.0, stop=147.8, pnl=1_000.0)
    del row["fill_quote_rate"]
    assert _metrics(row)["avg_r"] == pytest.approx(0.5)
    assert _screen(row) == (pytest.approx(0.5), False)


@pytest.mark.parametrize("stored", [None, 0.0, -150.0, math.inf, math.nan])
def test_the_backtest_stops_on_an_unusable_rate(stored):
    with pytest.raises(ValueError, match="fill_quote_rate"):
        _metrics(_row(fill_rate=stored))


def test_the_screen_gives_no_r_without_a_recorded_rate_and_does_not_call_it_broken():
    assert _screen(_row(fill_rate=None)) == (None, False)


@pytest.mark.parametrize("stored", [0.0, -150.0, math.inf, math.nan, "abc"])
def test_the_screen_counts_an_unusable_rate_as_broken(stored):
    assert _screen(_row(fill_rate=stored)) == (None, True)


def test_the_account_currency_decides_whether_the_rate_applies():
    assert _metrics(_row(pnl=100.0), "USD")["avg_r"] == pytest.approx(100 / 50)
    assert _screen(_row(pnl=100.0), "USD") == (pytest.approx(2.0), False)
