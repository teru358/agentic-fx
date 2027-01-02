"""評価した日数と、期間を等分した区切りごとの取引数。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.backtest.metrics import (
    AGENT_METRIC_KEYS, AGENT_METRIC_KEYS_WITH_EVAL_BARS, METRIC_KEYS, compute_metrics)
from agentic_fx.backtest.runner import BacktestResult

KEYS = ("eval_days", "month_blocks", "month_blocks_active", "month_blocks_peak")
START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _row(filled_at, id_=1, status="closed"):
    row = {"id": id_, "status": status, "realized_pnl": 10.0, "avg_fill_price": 148.0,
           "stop_loss": 147.8, "quantity": 0.1, "pair": "USDJPY"}
    if filled_at != "missing":
        row["filled_at"] = filled_at.isoformat() if isinstance(filled_at, datetime) else filled_at
    return row


def _metrics(fills, *, days=90.0, first=START, orders=None):
    result = BacktestResult(
        orders=orders if orders is not None else [_row(at, i) for i, at in enumerate(fills)],
        equity_curve=[(START.isoformat(), 1_000_000.0)], start=START - timedelta(hours=1),
        end=START + timedelta(days=days), source="dukascopy", fallback_spread_used=False,
        first_decision_at=first, account_currency="JPY")
    return compute_metrics(result)


def _picked(metrics):
    return tuple(metrics[key] for key in KEYS)


def test_period_is_cut_into_equal_blocks_and_trades_are_counted_once():
    # 90 日を 3 区切り (30 日ずつ)
    fills = [START, START + timedelta(days=1), START + timedelta(days=75)]
    assert _picked(_metrics(fills)) == (90, 3, 2, 2)


@pytest.mark.parametrize("offset, expected", [
    (timedelta(days=30) - timedelta(microseconds=1), (1, 2)),
    (timedelta(days=30), (2, 1)),
    (timedelta(days=60) - timedelta(microseconds=1), (2, 1)),
])
def test_a_fill_on_a_boundary_belongs_to_the_later_block(offset, expected):
    m = _metrics([START, START + offset])
    assert (m["month_blocks_active"], m["month_blocks_peak"]) == expected


def test_boundaries_are_exact_when_the_block_is_not_a_whole_number_of_days():
    # 100 日を 3 区切り。境界は 100/3 日で、直前は前の区切り、ちょうどは後の区切り
    edge = timedelta(days=100) / 3
    just_after = edge + timedelta(microseconds=1)
    assert _metrics([START, START + just_after], days=100)["month_blocks_active"] == 2
    assert _metrics([START, START + edge - timedelta(microseconds=1)], days=100)[
        "month_blocks_active"] == 1


@pytest.mark.parametrize("bad", [
    "missing", None, "", "いつか", 5, "2026-01-02T00:00:00",
    START - timedelta(microseconds=1), START + timedelta(days=90),
    START + timedelta(days=400),
])
def test_an_unusable_fill_time_leaves_the_month_counts_unknown(bad):
    m = _metrics([START, bad])
    assert _picked(m) == (90, 3, None, None)
    assert m["trades"] == 2


def test_without_the_first_decision_all_four_are_unknown():
    assert _picked(_metrics([START], first=None)) == (None, None, None, None)
    assert _picked(_metrics([], first=None)) == (None, None, None, None)


def test_an_empty_period_is_unknown():
    assert _picked(_metrics([], days=0)) == (None, None, None, None)


def test_zero_trades_still_records_the_period():
    assert _picked(_metrics([])) == (90, 3, 0, 0)


@pytest.mark.parametrize("days, expected", [
    (0.1, (1, 1)), (2.5, (3, 1)), (2.49, (2, 1)), (20.0, (20, 1)),
    # 区切りの数は丸める前の長さから決める
    (45.66, (46, 2)), (45.6, (46, 1)), (365.0, (365, 12)),
])
def test_days_and_block_count_round_half_up(days, expected):
    m = _metrics([], days=days)
    assert (m["eval_days"], m["month_blocks"]) == expected


def test_only_closed_orders_are_counted():
    orders = [_row(START, 1), _row("missing", 2, status="rejected"),
              _row(START + timedelta(days=40), 3, status="open")]
    assert _picked(_metrics([], orders=orders)) == (90, 3, 1, 1)


def test_the_new_keys_are_saved_but_not_for_agents():
    assert set(KEYS) <= METRIC_KEYS
    assert not set(KEYS) & AGENT_METRIC_KEYS
    assert not set(KEYS) & AGENT_METRIC_KEYS_WITH_EVAL_BARS
