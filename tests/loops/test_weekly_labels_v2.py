"""週次の判定の語。報告と監理の表示が、同じ記録から同じ文を出す。"""
import itertools

import pytest

from agentic_fx import weekly_review_report as report
from agentic_fx.ops import supervise_view
from agentic_fx.store import weekly_review as store

TEXTS = {
    ("indeterminate", False): ("observing", "観測中 (判定できない)"),
    ("indeterminate", True): ("observing", "観測中 (判定できない)"),
    ("insufficient", False): ("observing", "観測中 (期間か件数が足りない)"),
    ("insufficient", True): ("observing", "観測中 (期間か件数が足りない)"),
    ("near_zero", False): ("observing", "観測中・要確認 (平均が 0 に近い)"),
    ("near_zero", True): ("observing", "観測中・要確認 (平均が 0 に近い)"),
    ("above_floor", False): ("passed", "合格 (機械採点上は床超え)"),
    ("above_floor", True): ("observing", "観測中・要確認 (平均は床超え)"),
    ("stop_candidate", False): ("stop_candidate", "停止候補"),
    ("stop_candidate", True): ("stop_candidate", "停止候補"),
}


def _row(state="ok", sign="above_floor", reasons=(), **changes) -> dict:
    return {"state": state, "state_reason": "no_generation_record", "sign": sign,
            "reasons": list(reasons), "name": "alpha", "content_hash": "a" * 64, "n": 0,
            "excess_value": 0.2, **changes}


def _view(row, version=store.RULE_VERSION) -> dict:
    week = {"week": "2026-12-25", "status": "completed", "evaluation": "normal",
            "rule_version": version}
    forward = {"name": "alpha", "content_hash": "a" * 64,
               "generation": {"source": "journal", "op_id": 1}}
    return supervise_view._weekly(week, {("alpha", "a" * 64, 0, 1): row}, forward)


@pytest.mark.parametrize("state,sign,reasons", list(itertools.product(
    ["ok", "failed", "undetermined"],
    ["indeterminate", "insufficient", "near_zero", "above_floor", "stop_candidate"],
    [[], ["no_recent_decisions"]])))
def test_every_combination_reads_the_same_in_the_report_and_the_view(state, sign, reasons):
    row = _row(state, sign, reasons)
    label, text = TEXTS[sign, bool(reasons)]
    if state != "ok":
        label, text = "observing", "観測中 (判定できない: no_generation_record)"
    view = _view(row)
    assert (view["label"], view["label_text"]) == (label, text)
    assert view["needs_review"] == (sign == "near_zero" or bool(reasons))
    assert report._verdict(row) == text


def test_a_strategy_that_could_not_be_summed_still_shows_its_reasons():
    lines = report._strategy_lines(_row("failed", "indeterminate", ["no_recent_decisions"]))
    assert "  - 要確認の理由: 直近 2 週に採否のある signal がない" in lines


def test_the_view_gives_the_reason_with_its_counts():
    row = _row(reasons=["unscored_share"],
               decisions={"unscored_share": {"unscored": 8, "total": 10}})
    assert _view(row)["reason_texts"] == ["採点できない採否が多い (8/10 件)"]


@pytest.mark.parametrize("version,note", [
    (store.RULE_VERSION - 1, "前の規則の判定"), (store.RULE_VERSION, None)])
def test_only_a_week_of_an_earlier_rule_is_marked(version, note):
    assert _view(_row(), version)["rule_note"] == note
