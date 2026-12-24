"""承認詳細の web 面の `warnings`。概要の form と同じタブに切らずに出す。"""
from __future__ import annotations

import pytest

from afx_ops.web import render
from afx_ops.web.render import render_approval, render_approval_view

from test_base_section import CHANGE, _data, _page

TEXT = "警告: 収益性の床を満たしていません: holdout: pf=0.842"
FLOOR = [{"code": "floor_failed", "text": TEXT}]


@pytest.mark.parametrize("change", [dict(CHANGE), None, {"name": 5}])
def test_the_warning_is_in_the_overview_above_the_values(change):
    data = _data(warnings=FLOOR, change=change, in_sample={"USDJPY": {"pf": 1.2}})
    page = _page(data)
    assert TEXT in page
    assert page.index(TEXT) < page.index("<h3>")


def test_a_null_value_is_shown_as_unreadable():
    assert render.WARNINGS_UNREADABLE in _page({**_data(), "warnings": None})


@pytest.mark.parametrize("view", ["x", {}, [None], [{"text": 3}]])
def test_a_broken_list_is_shown_as_unreadable(view):
    assert render.WARNINGS_UNREADABLE in _page(_data(warnings=view))


def test_no_warning_adds_nothing():
    assert _page(_data(warnings=[])) == _page(_data())


def test_the_text_is_escaped_and_never_cut():
    text = "<b>" + "x" * 2000 + "END"
    page = _page(_data(warnings=[{"code": "c", "text": text}]))
    assert "<b>x" not in page and "xEND" in page


def test_a_warning_that_cannot_fit_clips_the_page_and_drops_the_form():
    data = _data(warnings=[{"code": "c", "text": "x" * (70 * 1024)}])
    view = render_approval_view(data)
    assert view.clipped and view.block == ""
    assert b"Output clipped" in render_approval(data)
