"""承認詳細の web 面の上乗せ。概要に切らずに出す。"""
from __future__ import annotations

import pytest

from test_base_section import CHANGE, _data, _page

LINES = ["上乗せ +0.06R (90%: −0.01〜+0.13、1,341 件)。強みは未証明", "売り 0 件。売りの宣言なし"]


@pytest.mark.parametrize("change", [dict(CHANGE), None, {"name": 5}])
def test_the_lines_are_in_the_overview_above_the_values(change):
    data = _data(excess_lines=LINES, change=change, in_sample={"USDJPY": {"pf": 1.2}})
    page = _page(data)
    for line in LINES:
        assert page.index(line) < page.index("<h3>")


def test_not_measured_is_shown():
    assert "上乗せ: 未計測" in _page(_data(excess_lines=["上乗せ: 未計測"]))


def test_nothing_to_show_adds_nothing():
    assert _page(_data(excess_lines=[])) == _page(_data())


@pytest.mark.parametrize("lines", ["x", {}, None, [1], [""]])
def test_a_broken_value_is_shown_as_unreadable(lines):
    assert "上乗せの記録を読めません" in _page(_data(excess_lines=lines))


def test_the_text_is_escaped():
    page = _page(_data(excess_lines=["<b>x</b>"]))
    assert "<b>x" not in page and "&lt;b&gt;x" in page


def test_past_verdict_lines_are_in_the_overview():
    page = _page(_data(past_verdict_lines=["過去の週次の判定 (今の記録)", "<b>x</b>"]))
    assert "過去の週次の判定" in page
    assert "&lt;b&gt;x&lt;/b&gt;" in page
