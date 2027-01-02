"""時間足・頻度・月ごとの偏りの語と桁。daemon と afx-ops で同じ文になる。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from agentic_fx import metric_words as words
from agentic_fx.backtest.timeframes import TF_MINUTES

AFX_OPS = Path(__file__).resolve().parents[1] / "afx-ops" / "afx_ops" / "metric_words.py"
FULL = {"trades": 36, "eval_days": 365, "month_blocks": 12, "month_blocks_active": 9,
        "month_blocks_peak": 11}


def _ops():
    spec = importlib.util.spec_from_file_location("ops_metric_words_freq", AFX_OPS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(params=["daemon", "ops"])
def module(request):
    return words if request.param == "daemon" else _ops()


def test_timeframe_names_and_lengths_follow_the_replay(module):
    assert module.TIMEFRAME_MINUTES == TF_MINUTES


def test_timeframe_text(module):
    assert module.timeframe_text("1h", "5m") == "1h 足で判断 (再生は 5m 足)"
    assert module.timeframe_text("4h", None) == "4h 足で判断"
    assert module.timeframe_text(None, "1m") == "再生は 1m 足"
    assert module.timeframe_text("2h", "x\n") is None
    assert module.timeframe_text(["1h"], {"a": 1}) is None


def test_frequency_and_month_bias(module):
    assert module.frequency_items(FULL) == [
        "月に約 3.0 回 (約 12.0 か月で 36 回)", "取引のあった月 9/12・最多の月 11 回"]


def test_zero_trades(module):
    assert module.frequency_items({**FULL, "trades": 0, "month_blocks_active": 0,
                                   "month_blocks_peak": 0}) == [
        "月に 0 回 (約 12.0 か月で 0 回)", "取引のあった月 0/12・最多の月 0 回"]


def test_a_period_under_a_month_is_not_stretched(module):
    short = {"trades": 5, "eval_days": 20, "month_blocks": 1, "month_blocks_active": 1,
             "month_blocks_peak": 5}
    assert module.frequency_items(short) == ["約 20 日で 5 回"]
    assert module.frequency_items({"trades": 5, "eval_days": 30}) == ["約 30 日で 5 回"]
    assert module.frequency_items({"trades": 5, "eval_days": 31}) == [
        "月に約 4.9 回 (約 1.0 か月で 5 回)"]


@pytest.mark.parametrize("key, value", [
    ("trades", True), ("trades", -1), ("trades", 1.5), ("trades", None),
    ("eval_days", True), ("eval_days", -3), ("eval_days", 0), ("eval_days", 365.0),
    ("eval_days", "365"), ("eval_days", 10 ** 400), ("trades", 10 ** 400),
])
def test_unreadable_values_drop_the_items(module, key, value):
    assert module.frequency_items({**FULL, key: value, "eval_bars": 100000}, "1h") == []


@pytest.mark.parametrize("key, value", [
    ("month_blocks", True), ("month_blocks", 0), ("month_blocks", None),
    ("month_blocks_active", None), ("month_blocks_active", -1),
    ("month_blocks_active", 13), ("month_blocks_peak", True),
    ("month_blocks_peak", 37), ("month_blocks_peak", None),
])
def test_unreadable_month_counts_drop_only_the_bias(module, key, value):
    assert module.frequency_items({**FULL, key: value}) == [
        "月に約 3.0 回 (約 12.0 か月で 36 回)"]


def test_old_records_are_estimated_from_the_bar_count(module):
    # 1h 足 6257 本 = 365 日。偏りは再現しない
    old = {"trades": 36, "eval_bars": 6257, "month_blocks": 12, "month_blocks_active": 9,
           "month_blocks_peak": 11}
    assert module.frequency_items(old, "1h") == [
        "月に約 3.0 回 (約 12.0 か月で 36 回) (足の数から概算)"]
    assert module.frequency_items({**old, "eval_days": None}, "1h") == [
        "月に約 3.0 回 (約 12.0 か月で 36 回) (足の数から概算)"]


def test_the_estimate_is_hidden_below_sixty_days(module):
    # 120 本で 7 日。1029 本は 60.0 日、1028 本は 59.97 日
    assert module.frequency_items({"trades": 3, "eval_bars": 1029}, "1h") == [
        "月に約 1.5 回 (約 2.0 か月で 3 回) (足の数から概算)"]
    assert module.frequency_items({"trades": 3, "eval_bars": 1028}, "1h") == []


@pytest.mark.parametrize("bars, timeframe", [
    (None, "1h"), (True, "1h"), (-6000, "1h"), (6000.0, "1h"), (6000, None),
    (6000, "2h"), (6000, ["1h"]),
])
def test_without_a_usable_bar_count_nothing_is_estimated(module, bars, timeframe):
    assert module.frequency_items({"trades": 3, "eval_bars": bars}, timeframe) == []


def test_the_shared_items_do_not_carry_the_frequency(module):
    assert module.metric_items(FULL) == []
    assert module.frequency_items(None) == []
