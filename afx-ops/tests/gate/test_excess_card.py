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
