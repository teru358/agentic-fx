"""status の kill switch 欄が理由つきの部分応答のとき、web の分類は「不明」に倒す。"""
import pytest

from afx_ops.web import marks


@pytest.mark.parametrize("raw", [
    {"state_error": "missing"},
    {"state_error": "unreadable"},
    {"state_error": "missing", "record_only": True},
    {"state_error": "unreadable", "record_only": True},
])
def test_a_partial_kill_switch_is_classified_unknown_with_its_reason(raw):
    level, word = marks.classify_kill_switch(raw)
    assert level == marks.UNKNOWN and word.startswith(marks.UNKNOWN_WORD + " (状態ファイル")
    assert marks.kill_switch_leftover(raw) is None


from afx_ops.web import render


def _html(kill):
    return render.render_status({"kill_switch": kill, "equity": 1.0, "balance": 1.0}).decode()


@pytest.mark.parametrize("value,reason", [("missing", "ありません"), ("unreadable", "読めません")])
@pytest.mark.parametrize("record_only", [True, False])
def test_the_unknown_card_carries_the_reason(value, reason, record_only):
    raw = {"state_error": value, **({"record_only": True} if record_only else {})}
    verdict = marks.classify_kill_switch(raw)
    assert verdict[0] == marks.UNKNOWN
    assert verdict[1] == f"{marks.UNKNOWN_WORD} (状態ファイルが{reason})"


@pytest.mark.parametrize("value", ["mystery", 5, ["missing"], {"a": 1}, True])
def test_an_unknown_error_value_is_just_unknown(value):
    raw = {"state_error": value, "record_only": True}
    assert marks.classify_kill_switch(raw) == marks._UNKNOWN


@pytest.mark.parametrize("value,reason", [("missing", "ありません"), ("unreadable", "読めません")])
def test_the_status_page_shows_the_reason_and_the_row(value, reason):
    html = _html({"state_error": value, "record_only": True})
    assert f"状態ファイルが{reason}" in html
    assert "<dt>state_error</dt>" in html and f"<dd>{value}</dd>" in html
    assert "記録のみ" not in html


def test_the_status_page_never_echoes_an_unknown_error_value():
    html = _html({"state_error": "<script>alert(1)</script>-secret", "record_only": True})
    assert "secret" not in html and "<script>" not in html
    assert marks.UNKNOWN_WORD in html
