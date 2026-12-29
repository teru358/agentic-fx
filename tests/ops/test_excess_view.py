"""承認の詳細に出す上乗せの文と警告。"""
from __future__ import annotations

import copy

import pytest

from agentic_fx.ops import approval_warnings, excess_view
from tests.excess_support import DIRECTIONS, EXCESS


def _excess(**changes):
    out = copy.deepcopy(EXCESS)
    out.update(declared=["long", "short"], direction_proposals={"long": 1300, "short": 100},
               limit_proposals=0, findings=[], tried_versions={"USDJPY": 801})
    out["limits"] = {**out["limits"], "min_direction_proposals": 10}
    out.update(changes)
    return out


def _payload(excess=None, **changes):
    return {"kind": "strategy", "excess": excess if excess is not None else _excess(**changes)}


def _side(proposals, scored, mean, base, value):
    return {"proposals": proposals, "scored": scored, "mean_r": mean,
            "baseline_r": base, "value": value}


def test_lines_follow_the_design_example():
    payload = _payload(
        declared=["long"], direction_proposals={"long": 1341, "short": 0},
        by_direction={"long": _side(1341, 1341, 0.10, 0.03, 0.07),
                      "short": _side(0, 0, None, None, None)})
    assert excess_view.lines(payload) == [
        "上乗せ +0.06R (90%: −0.01〜+0.13、1,341 件)。強みは未証明",
        "買い 1,341 件 平均 +0.10R (選ばず買うと +0.03R)",
        "売り 0 件。売りの宣言なし",
        "同じ通貨・足で試した版: 801 (独立した試行の数ではない)",
    ]


@pytest.mark.parametrize("interval,tail", [
    ([0.0, 0.2], "強みは未証明"), ([-0.1, 0.2], "強みは未証明"),
    ([0.01, 0.2], "誤差の外 (試した版の数に注意)"), (None, "強みは未証明")])
def test_the_verdict_follows_the_lower_bound(interval, tail):
    first = excess_view.lines(_payload(interval=interval))[0]
    assert first.endswith("。" + tail)
    assert "証明済" not in first


def test_an_old_payload_is_not_measured_never_zero():
    assert excess_view.lines({"kind": "strategy"}) == ["上乗せ: 未計測"]
    assert excess_view.warnings({"kind": "strategy"}) == []
    assert approval_warnings.build({"kind": "strategy"}, {}) == []


def test_indicator_approvals_show_nothing():
    assert excess_view.lines({"kind": "indicator"}) == []
    assert excess_view.warnings({"kind": "indicator"}) == []


def test_a_clean_result_has_no_warning():
    assert excess_view.warnings(_payload()) == []


@pytest.mark.parametrize("changes,expected", [
    ({"declared": None}, "向きの宣言がありません"),
    ({"findings": [{"reason": "direction_undeclared", "direction": "short"}]},
     "宣言していない向き (売り) の提案があります"),
    ({"findings": [{"reason": "direction_missing", "direction": "long"}]},
     "宣言した向き (買い) の in-sample の提案が 10 件未満です"),
    ({"findings": [{"reason": "limit_not_scorable", "direction": None}], "value": None,
      "reason": "limit_not_scorable"}, "指値の提案があるので上乗せを計算できません"),
    ({"value": -0.02}, "上乗せが 0 以下です (−0.02R)"),
    ({"value": 0.0}, "上乗せが 0 以下です"),
    ({"value": None, "reason": "too_few_scored"},
     "上乗せを計算できません (採点できた提案が 30 件未満)"),
    ({"value": None, "reason": "too_many_unscorable"}, "上乗せを計算できません"),
    ({"value": None, "reason": "timeout"}, "上乗せを計算できません"),
    ({"value": None, "reason": "measure_failed"}, "上乗せを計算できません"),
    ({"by_direction": {"long": _side(50, 0, None, None, None),
                       "short": _side(0, 0, None, None, None)}},
     "買いだけ。相場の上昇に頼っていないか確かめてください"),
    ({"by_direction": {"long": _side(0, 0, None, None, None),
                       "short": _side(50, 0, None, None, None)}},
     "売りだけ。相場の下落に頼っていないか確かめてください"),
])
def test_each_condition_warns(changes, expected):
    found = excess_view.warnings(_payload(**changes))
    assert any(expected in text for text in found), found
    assert all(text.startswith("警告: ") and len(text) <= 400 for text in found)
    built = approval_warnings.build(_payload(**changes), {})
    assert [item["text"] for item in built] == found
    assert {item["code"] for item in built} == {"excess"}


@pytest.mark.parametrize("scored,value,warns", [
    (30, 0.0, True), (30, -0.1, True), (29, -0.1, False), (30, 0.01, False)])
def test_a_losing_side_warns_from_30_scored(scored, value, warns):
    found = excess_view.warnings(_payload(by_direction={
        "long": _side(100, 100, 0.1, 0.0, 0.1),
        "short": _side(40, scored, 0.0, -value, value)}))
    assert ("警告: 売りは選ばず建てた場合より悪い" in found) is warns


def test_the_short_shape_of_a_failed_measurement_is_readable():
    payload = _payload({"rules": 1, "value": None, "reason": "measure_failed",
                        "error": "ValueError", "declared": ["long"],
                        "direction_proposals": {"long": 12, "short": 0},
                        "findings": [], "tried_versions": None})
    lines = excess_view.lines(payload)
    assert lines[0] == "上乗せは計算できません (計算に失敗した)"
    assert "買い 12 件" in lines[1]
    assert lines[-1] == "同じ通貨・足で試した版: 未計測"


def test_several_pairs_show_their_counts():
    lines = excess_view.lines(_payload(tried_versions={"USDJPY": 801, "EURUSD": 3}))
    assert lines[-1].startswith("同じ通貨・足で試した版: EURUSD 3、USDJPY 801")


@pytest.mark.parametrize("broken", [
    "x", ["x"], 1, True, {}, {"rules": 2}, {"rules": 1, "value": True},
    {"rules": 1, "value": "0.1"}, {"rules": 1, "value": float("nan")},
    {"rules": 1, "value": 0.1, "interval": "ab"},
    {"rules": 1, "value": 0.1, "by_direction": []},
    {"rules": 1, "value": 0.1, "scored": "many"},
    {"rules": 1, "value": 0.1, "tried_versions": {"USDJPY": "x"}},
    {"rules": 1, "value": None, "reason": {}},
    {"rules": 1, "value": 0.1, "findings": "x"},
])
def test_a_broken_record_never_raises_and_is_not_read_as_a_pass(broken):
    payload = {"kind": "strategy", "excess": broken}
    lines = excess_view.lines(payload)
    assert lines == [excess_view.UNREADABLE_LINE]
    built = approval_warnings.build(payload, {})
    assert built[0]["code"] == approval_warnings.UNREADABLE


def test_side_counts_cover_the_same_period_as_the_scores():
    """向きの検査は in-sample だけを数えるが、行には採点と同じ期間の件数を出す。"""
    payload = _payload(
        declared=["long"], direction_proposals={"long": 12, "short": 0},
        by_direction={"long": _side(24, 24, 0.10, 0.03, 0.07),
                      "short": _side(3, 3, 0.10, 0.03, 0.07)})
    shown = excess_view.lines(payload)
    assert "買い 24 件 平均 +0.10R (選ばず買うと +0.03R)" in shown
    assert "売り 3 件 平均 +0.10R (選ばず売ると +0.03R)" in shown
    warned = excess_view.warnings(payload)
    assert not any("だけ。" in text for text in warned)
    assert warned.count("警告: 宣言していない向き (売り) の提案があります") == 1


def test_an_undeclared_side_is_warned_once_when_the_check_also_found_it():
    payload = _payload(
        declared=["long"],
        findings=[{"reason": "direction_undeclared", "direction": "short"}])
    assert excess_view.warnings(payload).count(
        "警告: 宣言していない向き (売り) の提案があります") == 1


@pytest.mark.parametrize("changes", [
    {"interval": [0.2, -0.2]}, {"reason": "timeout"}, {"scored": 0}, {"scored": None}])
def test_a_value_that_contradicts_the_rest_of_the_record_is_not_shown(changes):
    payload = _payload(**{"interval": [0.02, 0.13], **changes})
    assert excess_view.lines(payload) == [excess_view.UNREADABLE_LINE]
    with pytest.raises(ValueError):
        excess_view.warnings(payload)
