"""承認カード (Discord) の上乗せの段落。文は daemon が作ったものをそのまま出す。"""
from __future__ import annotations

import pytest

from afx_ops.gate.render import BODY_CHARS, approval_blocks, render_approval

from .test_base_card import RECORD, _detail, _plain

LINES = ["上乗せ +0.06R (90%: −0.01〜+0.13、1,341 件)。強みは未証明",
         "買い 1,341 件 平均 +0.10R (選ばず買うと +0.03R)",
         "売り 0 件。売りの宣言なし",
         "同じ通貨・足で試した版: 801 (独立した試行の数ではない)"]


def test_the_lines_are_their_own_paragraph():
    sections = _plain(render_approval(RECORD, _detail(excess_lines=LINES))).split("\n\n")
    assert "\n".join(LINES) in sections
    assert approval_blocks(7, _detail(excess_lines=LINES)) == (False, False)


def test_not_measured_is_shown_and_does_not_block():
    detail = _detail(excess_lines=["上乗せ: 未計測"])
    assert "上乗せ: 未計測" in _plain(render_approval(RECORD, detail))
    assert approval_blocks(7, detail) == (False, False)


@pytest.mark.parametrize("detail", [_detail(), _detail(excess_lines=[])])
def test_nothing_to_show_adds_nothing(detail):
    assert render_approval(RECORD, detail) == render_approval(RECORD, _detail())


@pytest.mark.parametrize("lines", ["x", {}, None, [1], ["あ" * 201],
                                   ["上乗せの記録を読めません"]])
def test_unreadable_or_oversized_lines_remove_approval(lines):
    detail = _detail(excess_lines=lines)
    assert approval_blocks(7, detail)[0] is True
    assert len(render_approval(RECORD, detail)) <= BODY_CHARS


PAST = ["過去の週次の判定 (今の記録)", "  同じ版: 最後の週 2026-12-25 停止候補、採点 40 件、停止の候補になった週: 2",
        "  別の版 " + "b" * 12 + ": 最後の週 2026-12-18 観測中、採点 3 件"]


def test_past_verdict_lines_are_shown_without_blocking():
    detail = _detail(past_verdict_lines=PAST)
    text = _plain(render_approval(RECORD, detail))
    assert "同じ版: 最後の週" in text and "別の版" in text
    assert approval_blocks(7, detail) == (False, False)


def test_long_other_versions_are_dropped_first_without_blocking():
    detail = _detail(past_verdict_lines=PAST[:2] + ["  別の版 " + "あ" * 190] * 12)
    text = render_approval(RECORD, detail)
    assert len(text) <= BODY_CHARS
    assert "停止の候補になった週" in _plain(text)
    assert approval_blocks(7, detail) == (False, False)


@pytest.mark.parametrize("lines", ["x", None, [1]])
def test_unreadable_past_verdict_is_said_and_does_not_block(lines):
    detail = _detail(past_verdict_lines=lines)
    assert "読めません" in render_approval(RECORD, detail)
    assert approval_blocks(7, detail) == (False, False)


def test_a_stop_record_too_long_to_show_removes_approval():
    line = "  同じ版: " + "あ" * 200 + "、停止の候補になった週: 1"
    detail = _detail(past_verdict_lines=[PAST[0], line])
    assert approval_blocks(7, detail)[0] is True


def test_overlap_lines_are_shown_without_blocking():
    detail = _detail(overlap_lines=["戦略の重なり (参考)", "  other: 45%"])
    assert "other: 45%" in _plain(render_approval(RECORD, detail))
    assert approval_blocks(7, detail) == (False, False)


@pytest.mark.parametrize("lines", [None, ["  " + "あ" * 190] * 40])
def test_broken_or_long_overlap_lines_do_not_block(lines):
    assert approval_blocks(7, _detail(overlap_lines=lines)) == (False, False)
