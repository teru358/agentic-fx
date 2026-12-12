"""status の kill switch 欄が理由つきの部分応答のとき、web の分類は「不明」に倒す。"""
import pytest

from afx_ops.web import marks


@pytest.mark.parametrize("raw", [
    {"state_error": "missing"},
    {"state_error": "unreadable"},
    {"state_error": "missing", "record_only": True},
    {"state_error": "unreadable", "record_only": True},
])
def test_a_partial_kill_switch_is_classified_unknown(raw):
    assert marks.classify_kill_switch(raw) == marks._UNKNOWN
    assert marks.kill_switch_leftover(raw) is None
