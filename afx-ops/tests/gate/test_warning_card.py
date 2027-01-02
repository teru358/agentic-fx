"""承認カードの `warnings`。落とさない段落で、最大の大きさでも本文の上限に収まる。"""
from __future__ import annotations

import pytest

from afx_ops.gate import render
from afx_ops.gate.render import BODY_CHARS, render_approval

from afx_ops import base_text
from afx_ops.api_client import Reply

from .test_base_card import (CHANGE, CONFIRM, MISMATCH, RECORD, _adapter, _Client, _detail,
                             _plain, _request)

FLOOR = {"code": "floor_failed", "text": "警告: 収益性の床を満たしていません: holdout: pf=0.842"}


def test_the_warning_is_right_after_the_heading():
    sections = _plain(render_approval(RECORD, _detail(warnings=[FLOOR]))).split("\n\n")
    assert sections[0].startswith("[承認]\n#7 ") and sections[1] == FLOOR["text"]


def test_an_empty_or_absent_list_changes_nothing():
    assert render_approval(RECORD, _detail(warnings=[])) == render_approval(RECORD, _detail())


@pytest.mark.parametrize("view", ["x", {}, 1, [None], [{"code": "a"}], [{"text": 5}]])
def test_a_broken_list_is_shown_as_unreadable(view):
    assert render.WARNINGS_UNREADABLE in _plain(render_approval(RECORD, _detail(warnings=view)))


def test_extra_items_are_counted():
    long = {"code": "x", "text": "警告: " + "あ" * 396}
    content = _plain(render_approval(RECORD, _detail(warnings=[long] * 5)))
    assert content.count("警告: ああ") == 3 and "ほかに 2 件" in content


def test_short_warnings_are_all_shown():
    warnings = [{"code": "x", "text": f"警告: 指標の検査 {i}"} for i in range(9)]
    content = _plain(render_approval(RECORD, _detail(warnings=warnings)))
    assert all(item["text"] in content for item in warnings) and "ほかに" not in content


@pytest.mark.parametrize("view", [None])
def test_a_null_value_is_unreadable_and_a_missing_key_is_not(view):
    detail = {**_detail(), "warnings": view}
    assert render.WARNINGS_UNREADABLE in _plain(render_approval(RECORD, detail))
    assert render.WARNINGS_UNREADABLE not in _plain(render_approval(RECORD, _detail()))


def test_every_warning_survives_the_largest_card():
    # 全文字が escape で伸びる最大の警告と、長い他の段落
    warnings = [{"code": "x", "text": f"W{i}" + "*" * 2000} for i in range(9)]
    change = {**CHANGE, "summary": "*" * 2000, "params": {"items": [
        {"key": "*" * 80, "old": "*" * 80, "new": "*" * 80}] * 10, "omitted": 99}}
    detail = _detail(MISMATCH, warnings=warnings, change=change,
                     candidate_origin="reevaluation", reevaluation={"name": "a" * 64, "rows": []})
    content = render_approval(RECORD, detail)
    assert len(content) <= BODY_CHARS
    assert content.startswith("[承認]\n#7 ")
    for i in range(3):
        assert f"W{i}" in content
    assert "ほかに 6 件" in content and "詳細: web の承認 #7" in content


@pytest.mark.parametrize("detail", [
    {"status": "pending", "warnings": [FLOOR]},
    {"status": "pending", "warnings": [FLOOR], "change": {"reason": 5}},
    {"status": "pending", "warnings": [FLOOR], "change": {"kind": 5}},
])
def test_the_short_card_keeps_the_warning(detail):
    content = _plain(render_approval(RECORD, detail))
    assert FLOOR["text"] in content


@pytest.mark.parametrize("action", ["claim", "approve", "retry"])
def test_the_confirmation_repeats_the_warnings_before_the_base_warning(action):
    client = _Client(Reply(200, _detail(MISMATCH, warnings=[FLOOR]), None))
    result = _adapter(client)._with_base_warning(_request(action), CONFIRM)
    assert result.text.split("\n")[:2] == ["Confirm this decision.",
                                           render.warning_lines({"warnings": [FLOOR]})[0]]
    assert base_text.warning_line(MISMATCH) in result.text


def test_the_confirmation_carries_the_warning_without_a_base_warning():
    client = _Client(Reply(200, _detail(None, warnings=[FLOOR]), None))
    result = _adapter(client)._with_base_warning(_request("claim"), CONFIRM)
    assert _plain(result.text).endswith(FLOOR["text"])
