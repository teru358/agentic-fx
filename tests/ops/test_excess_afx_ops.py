"""本物の承認の詳細を、Discord のカードと web の頁に通す (長さの上限の確認)。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentic_fx.ops import mcp_confirm
from agentic_fx.ops import excess_view
from tests.excess_support import stored

from .conftest import OPERATOR
from .test_reevaluation_decision_lane import fx  # noqa: F401 - fixture
from .test_mcp_confirm import _detail as _detail_of, _question
from .test_reevaluation_display import _with_comparison

AFX_OPS = str(Path(__file__).resolve().parents[2] / "afx-ops")
# 行と警告がいちばん多くなる形
WORST = stored(
    value=-0.02, interval=[-0.09, 0.05], declared=["long"], scored=123_456,
    findings=[{"reason": "direction_undeclared", "direction": "short"}],
    by_direction={side: {"proposals": 100_000, "scored": 61_728, "mean_r": -0.10,
                         "baseline_r": 0.03, "value": -0.13} for side in ("long", "short")},
    direction_proposals={"long": 100_000, "short": 100_000},
    tried_versions={"USDJPY": 100_000, "EURUSD": 100_000})


def _detail(fx, ops_env, excess):
    _with_comparison(fx, ops_env, excess=excess, floor_warning="unprofitable",
                     floor_detail="in_sample: USDJPY: pf=0.5 | holdout: USDJPY: pf=0.4")
    return json.loads(json.dumps(
        ops_env.service().approval_detail(OPERATOR, fx.approval_id)))


@pytest.mark.parametrize("excess", [stored(), WORST])
def test_a_two_pair_reevaluation_card_keeps_its_buttons(fx, ops_env, monkeypatch, excess):
    monkeypatch.syspath_prepend(AFX_OPS)
    from afx_ops.gate import render

    detail = _detail(fx, ops_env, excess)
    assert render.approval_blocks(fx.approval_id, detail) == (False, False)
    card, _incomplete = render._approval_card(fx.approval_id, detail)
    assert len(card) <= render.BODY_CHARS
    plain = card.replace("\\", "")
    for line in detail["excess_lines"]:
        assert line in plain, line
    for warning in detail["warnings"]:
        assert warning["text"] in plain, warning


def test_the_web_page_is_not_clipped(fx, ops_env, monkeypatch):
    monkeypatch.syspath_prepend(AFX_OPS)
    from afx_ops.web.render import render_approval_view

    detail = _detail(fx, ops_env, WORST)
    view = render_approval_view(detail)
    assert not view.clipped
    page = view.page.decode("utf-8")
    for line in detail["excess_lines"]:
        assert line in page, line


def test_the_confirm_screen_holds_the_longest_reevaluation(fx, ops_env):
    """spread の代用と床の警告が重なる比較に、上乗せの行と警告が全部載っても承認を選べる。"""
    metrics = {"trades": 123456, "pf": 1.2345, "avg_r": 0.1234, "max_drawdown": 0.0123,
               "win_rate": 0.4567, "kill_switch_latches": 55,
               "spread_fallback_bars": 123456, "spread_configured_bars": 123456,
               "spread_observed_bars": 123456, "spread_fallback_runs": 1234,
               "spread_configured_pips": 123.456,
               "spread_fallback_first_at": "2025-01-01T00:00:00+00:00",
               "spread_fallback_last_at": "2026-12-28T00:00:00+00:00"}
    results = {"USDJPY": metrics, "EURUSD": metrics}
    _with_comparison(fx, ops_env, in_sample=results, holdout=results, excess=WORST,
                     floor_warning="unprofitable",
                     floor_detail="in_sample: USDJPY: pf=0.5 | holdout: USDJPY: pf=0.4")
    detail = _detail_of(ops_env, fx.approval_id)
    question = _question(detail)
    text = "".join(question.screens)
    assert mcp_confirm.APPROVE in question.choices, text
    for line in detail["excess_lines"]:
        assert line.replace("。", ".") in text, line


def test_the_unreadable_text_is_the_same_on_both_sides(monkeypatch):
    monkeypatch.syspath_prepend(AFX_OPS)
    from afx_ops import warning_text

    assert warning_text.EXCESS_UNREADABLE == excess_view.UNREADABLE_LINE


def test_a_broken_record_removes_approval_from_the_card(fx, ops_env, monkeypatch):
    monkeypatch.syspath_prepend(AFX_OPS)
    from afx_ops.gate import render

    detail = _detail(fx, ops_env, "broken")
    assert render.approval_blocks(fx.approval_id, detail)[0] is True
