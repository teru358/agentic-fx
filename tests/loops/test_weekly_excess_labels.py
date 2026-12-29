import pytest

from agentic_fx import weekly_review_labels as labels


def row(**kwargs):
    return {"state": "ok", "sign": "above_floor", "reasons": [],
            "rule_version": 3, **kwargs}


@pytest.mark.parametrize("value,expected", [(0.0499, "observing"), (0.05, "observing"),
                                               (0.0501, "passed")])
def test_excess_threshold(value, expected):
    assert labels.presentation(row(excess_value=value))[0] == expected


def test_unavailable_excess_is_observing_with_reason():
    label, _, text = labels.presentation(row(excess_reason="history_incomplete"))
    assert label == "observing" and "履歴が窓の終わりまで届かない" in text


def test_a_row_without_a_rule_version_is_read_with_the_current_rule():
    bare = {"state": "ok", "sign": "above_floor", "reasons": []}
    assert labels.presentation(bare)[0] == "observing"


def test_previous_rules_remain_readable():
    assert labels.presentation(row(rule_version=2))[0] == "passed"


@pytest.mark.parametrize("value", [None, -1, 1])
def test_stop_candidate_does_not_depend_on_excess(value):
    assert labels.presentation(row(sign="stop_candidate", excess_value=value))[0] == "stop_candidate"


def test_excess_display_includes_interval_count_and_uncertainty():
    text = labels.excess_text(row(excess_value=0.08, excess_low=-0.01,
                                  excess_high=0.13, excess_count=35))
    assert all(word in text for word in ('+0.08', '-0.01', '+0.13', '35', '強みは未証明'))


def test_excess_display_distinguishes_old_unmeasured_and_failure():
    assert '未計測' in labels.excess_text(row(rule_version=2))
    assert '履歴が窓の終わりまで届かない' in labels.excess_text(
        row(excess_reason='history_incomplete'))


@pytest.mark.parametrize('avg,excess,expected', [
    (0.0501, 0.0499, 'observing'),
    (0.0499, 0.0501, 'observing'),
    (0.0501, 0.0501, 'passed'),
    (0.0499, 0.0499, 'observing'),
])
def test_average_and_excess_are_both_required(avg, excess, expected):
    from tests.loops.test_weekly_review import END, summary
    from agentic_fx.weekly_review import judge
    judgement = judge(summary(avg=avg), end=END)
    assert labels.presentation(row(sign=judgement.sign, reasons=judgement.reasons,
                                   excess_value=excess))[0] == expected
