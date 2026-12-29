"""上乗せの文が、daemon 側の承認の各面に出る。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentic_fx.commands import Commands
from agentic_fx.ops import (approval_warnings, client, excess_view, mcp_confirm,
                            mcp_server, supervise_view)
from tests.excess_support import stored

from ._change_fixtures import approval_payload, insert_approval
from .conftest import OPERATOR
from .test_mcp_confirm import NAME, STRATEGY, _strategy

LEGACY = json.loads((Path(__file__).resolve().parents[1] / "fixtures"
                     / "approval_payloads_legacy.json").read_text(encoding="utf-8"))
NEGATIVE = stored(value=-0.02, interval=[-0.09, 0.05], declared=None,
                  direction_proposals={"long": 1300, "short": 0},
                  findings=[{"reason": "direction_missing", "direction": "short"}])


def _detail(env, payload):
    approval_id = insert_approval(env, payload)
    return approval_id, json.loads(json.dumps(
        env.service().approval_detail(OPERATOR, approval_id), allow_nan=False))


def _shell(env, approval_id):
    return Commands(conn=env.conn, state_store=None, broker=None, trade_loop=None,
                    activity=None, log_dir=Path("."), clock=None)._approval_detail(approval_id)


@pytest.mark.parametrize("excess", [stored(), NEGATIVE])
def test_every_daemon_surface_shows_the_same_lines(ops_env, excess):
    payload = approval_payload(excess=excess)
    expected, warned = excess_view.lines(payload), excess_view.warnings(payload)
    approval_id, detail = _detail(ops_env, payload)
    assert detail["excess"] == excess
    assert detail["excess_lines"] == expected
    assert [w["text"] for w in detail["warnings"]] == warned
    terminal = client.format_approval_detail(detail)
    shell = _shell(ops_env, approval_id)
    # 端末の整形と DTO の伏せ字は句点を半角にする (ほかの欄の固定文と同じ)。数値は崩れない
    halfwidth = [line.replace("。", ".") for line in expected]
    for text, shown in ((terminal, halfwidth), (shell, expected)):
        for line in shown + warned:
            assert text.count(line) == 1, line
    view = mcp_server.approval_view(detail)
    assert view["excess_lines"] == halfwidth
    assert view["excess"]["value"] == excess["value"]
    assert view["excess"]["reason"] == excess["reason"]
    assert "excess_lines" not in view.get("untrusted_text", {})


@pytest.mark.parametrize("key", sorted(LEGACY))
def test_old_payloads_read_as_not_measured(ops_env, key):
    payload = LEGACY[key]
    expected = [excess_view.NOT_MEASURED_LINE] if payload.get("kind") == "strategy" else []
    approval_id, detail = _detail(ops_env, payload)
    assert detail["excess_lines"] == expected
    assert detail["excess"] is None
    assert not any(w["code"] == "excess" for w in detail["warnings"])
    for text in (client.format_approval_detail(detail), _shell(ops_env, approval_id)):
        assert ("上乗せ: 未計測" in text) == bool(expected)
        assert "上乗せ +0.00" not in text


@pytest.mark.parametrize("broken", [
    "x", [1], {"rules": 1, "value": "0"}, {"rules": 1, "value": float("nan")}])
def test_a_broken_record_does_not_drop_the_detail(ops_env, broken):
    approval_id, detail = _detail(ops_env, approval_payload(excess=broken))
    assert detail["excess_lines"] == [excess_view.UNREADABLE_LINE]
    assert detail["warnings"][0]["code"] == approval_warnings.UNREADABLE
    assert excess_view.UNREADABLE_LINE in client.format_approval_detail(detail)
    shell = _shell(ops_env, approval_id)
    assert excess_view.UNREADABLE_LINE in shell
    assert approval_warnings.UNREADABLE_TEXT in shell


WORST = stored(
    value=-0.02, interval=[-0.09, 0.05], declared=["long"], scored=123_456,
    findings=[{"reason": "direction_undeclared", "direction": "short"}],
    by_direction={side: {"proposals": 100_000, "scored": 61_728, "mean_r": -0.10,
                         "baseline_r": 0.03, "value": -0.13} for side in ("long", "short")},
    direction_proposals={"long": 100_000, "short": 100_000},
    tried_versions={"USDJPY": 100_000, "EURUSD": 100_000})


@pytest.mark.parametrize("excess", [stored(), WORST])
def test_the_confirm_screen_shows_the_lines_and_still_offers_approval(ops_env, excess):
    detail = _strategy(
        ops_env, old=STRATEGY, new=STRATEGY.replace("oversold: 30", "oversold: 25"),
        excess=excess, floor_warning="unprofitable",
        floor_detail="in_sample: USDJPY: pf=0.5 | holdout: USDJPY: pf=0.4")
    question = mcp_confirm.build_question(3, detail, wide=False)
    text = "".join(question.screens)
    for line in detail["excess_lines"]:
        assert line[:20] in text, line
    assert mcp_confirm.APPROVE in question.choices, text


@pytest.mark.parametrize("lines", ["x", [1], None])
def test_the_confirm_screen_blocks_approval_on_unreadable_lines(ops_env, lines):
    detail = _strategy(ops_env, old=STRATEGY, new=STRATEGY, excess=stored())
    detail["excess_lines"] = lines
    assert mcp_confirm.APPROVE not in mcp_confirm.build_question(3, detail, wide=False).choices


def test_the_strategy_monitor_lists_the_reevaluation_warnings(ops_env):
    payload = approval_payload(candidate_origin="reevaluation", excess=NEGATIVE,
                               floor_warning="unprofitable")
    insert_approval(ops_env, payload)
    shown = supervise_view._reevaluation(ops_env.conn, NAME, "c" * 64)
    assert shown["warnings"] == ["unprofitable", *excess_view.warnings(payload)]
