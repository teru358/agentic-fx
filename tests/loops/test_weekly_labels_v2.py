import itertools

import pytest

from agentic_fx import weekly_review_report as report
from agentic_fx.ops import supervise_view


@pytest.mark.parametrize('state,sign,reasons', list(itertools.product(
    ['ok', 'failed', 'undetermined'],
    ['indeterminate', 'insufficient', 'near_zero', 'above_floor', 'stop_candidate'],
    [[], ['no_recent_decisions']])))
def test_report_and_supervision_share_label(state, sign, reasons):
    row = {'state': state, 'state_reason': 'reason', 'sign': sign, 'reasons': reasons,
           'name': 'alpha', 'content_hash': 'a' * 64, 'n': 0}
    week = {'week': '2026-12-25', 'status': 'completed', 'evaluation': 'normal', 'rule_version': 1}
    forward = {'name': 'alpha', 'content_hash': 'a' * 64,
               'generation': {'source': 'journal', 'op_id': 1}}
    view = supervise_view._weekly(week, {('alpha', 'a' * 64, 0, 1): row}, forward)
    expected = ('observing' if state != 'ok' or sign in ('indeterminate', 'insufficient', 'near_zero')
                or (sign == 'above_floor' and reasons) else
                'passed' if sign == 'above_floor' else 'stop_candidate')
    assert view['label'] == expected
    assert view['needs_review'] == (sign == 'near_zero' or bool(reasons))
    assert view['rule_note'] == '前の規則の判定'
    assert {'observing': '観測中', 'passed': '合格', 'stop_candidate': '停止候補'}[expected] in report._verdict(row)
