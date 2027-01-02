"""検証の時間足・取引の頻度が人の面に出ること。比較の行には出さない。"""
from __future__ import annotations

import json

import pytest

from agentic_fx.commands import Commands
from agentic_fx.ops import client, mcp_confirm, mcp_server, reevaluation_view

from ._change_fixtures import approval_payload, insert_approval, make_human
from .conftest import OPERATOR
from .test_mcp_confirm import _detail, _offers, _question, _text
from .test_reevaluation_decision_lane import fx  # noqa: F401 - fixture
from .test_reevaluation_display import _with_comparison

HEAD = "1h 足で判断 (再生は 5m 足)"
RATE = "月に約 3.0 回 (約 12.0 か月で 36 回)"
BIAS = "取引のあった月 9/12・最多の月 11 回"


def _result(**changes) -> dict:
    """保存側が書く成績の形 (spread の代用と足の内訳を持つ)。"""
    return {"pf": 1.0165433487012487, "trades": 36, "avg_r": 0.004158339058596295,
            "win_rate": 0.42857142857142855, "max_drawdown": 0.26338317040751,
            "dd_trips": 2, "replay_rules": 7, "eval_bars": 6257, "eval_days": 365,
            "month_blocks": 12, "month_blocks_active": 9, "month_blocks_peak": 11,
            "spread_fallback_bars": 5234, "spread_configured_bars": 72001,
            "spread_observed_bars": 22113, "spread_fallback_runs": 318,
            "spread_configured_pips": 1.5,
            "spread_fallback_first_at": "2025-01-03T12:00:00+00:00",
            "spread_fallback_last_at": "2026-01-03T21:59:00+00:00", **changes}


def _strategy(env, **payload) -> int:
    digest = make_human(env.plugins_root, "sma_cross")
    return insert_approval(env, approval_payload(
        "sma_cross", digest=digest, origin="human",
        **{"base_interval": "5m", "in_sample": {"USDJPY": _result(), "EURUSD": _result()},
           "holdout": {"USDJPY": _result()}, **payload}))


def _comparison() -> dict:
    entry = {"verdict": "improved", "candidate": _result(), "deployed": _result()}
    stage = {"USDJPY": entry, "EURUSD": entry}
    return {"base_content_hash": "d" * 64,
            "comparison": {"verdict": "improved",
                           "stages": {"in_sample": stage, "holdout": stage}}}


def test_the_detail_carries_only_known_timeframe_names(ops_env):
    detail = ops_env.service().approval_detail(OPERATOR, _strategy(ops_env))
    assert (detail["eval_timeframe"], detail["base_interval"]) == ("1h", "5m")
    for bad in ("2h", "1h\n承認", 60, None, ["1h"], {"1h": 1}):
        other = ops_env.service().approval_detail(
            OPERATOR, _strategy(ops_env, eval_timeframe=bad, base_interval=bad))
        assert "eval_timeframe" not in other and "base_interval" not in other, bad


def test_the_change_summary_passes_only_non_negative_integers(ops_env):
    bad = _result(eval_days=True, month_blocks=-1, month_blocks_active=1.5,
                  month_blocks_peak="11", eval_bars={"x": 1})
    detail = ops_env.service().approval_detail(OPERATOR, _strategy(
        ops_env, in_sample={"USDJPY": _result(), "EURUSD": bad}))
    rows = {row["pair"]: row for row in detail["change"]["performance"]["in_sample"]}
    keys = ("eval_days", "month_blocks", "month_blocks_active", "month_blocks_peak", "eval_bars")
    assert [rows["USDJPY"][key] for key in keys] == [365, 12, 9, 11, 6257]
    assert not set(keys) & set(rows["EURUSD"])


def test_the_terminal_shows_the_timeframe_once_and_not_on_comparison_lines(ops_env):
    approval_id = _strategy(ops_env, baseline=_comparison())
    text = client.format_approval_detail(
        json.loads(json.dumps(ops_env.service().approval_detail(OPERATOR, approval_id))))
    lines = text.split("\n")
    assert lines.count(f"成績: {HEAD}") == 1
    own = [line for line in lines if line.startswith(("in_sample ", "holdout ")) and "pf=" in line
           and "候補" not in line and "配備中の版" not in line]
    assert len(own) == 3 and all(RATE in line and BIAS in line for line in own), text
    compared = [line for line in lines if "候補:" in line or "配備中の版:" in line]
    assert compared and not any("回 (約" in line or "の月" in line for line in compared)


def test_an_old_payload_is_estimated_or_silently_omitted(ops_env):
    old = {"pf": 1.0, "trades": 36, "avg_r": 0.1, "max_drawdown": 0.1, "eval_bars": 6257}
    assert Commands._metrics_lines("in_sample", old, "1h")[0].endswith(
        f"{RATE} (足の数から概算)")
    assert "回 (約" not in Commands._metrics_lines("in_sample", old)[0]
    bare = {key: old[key] for key in ("pf", "trades", "avg_r", "max_drawdown")}
    assert Commands._metrics_lines("in_sample", bare, "1h") == [
        "in_sample: pf=1.0 trades=36 avg_r=0.1 max_drawdown=0.1 max DD 10.0%"]
    assert Commands._timeframe_lines({}) == []


def test_mcp_approval_material_keeps_the_timeframes_as_machine_records(ops_env):
    detail = ops_env.service().approval_detail(OPERATOR, _strategy(ops_env))
    shown = mcp_server.approval_view(json.loads(json.dumps(detail)))
    assert (shown["eval_timeframe"], shown["base_interval"]) == ("1h", "5m")
    assert shown["in_sample"]["USDJPY"]["eval_days"] == 365


def test_the_crowded_confirm_screen_shows_every_item_and_offers_approval(ops_env):
    """2 銘柄 (扱える全銘柄) に spread の内訳・比較・警告・長い申告を重ねる。"""
    findings = [{"name": f"partner_{n:02d}", "kind": "duplicate"} for n in range(5)]
    detail = _detail(ops_env, _strategy(
        ops_env, baseline=_comparison(), rejudge_findings=findings,
        agent_claims={"summary": "あ" * 1500, "selection_rationale": "い" * 1500}))
    for narrow in (False, True):
        question = _question(detail, wide=not narrow)
        text = "".join(screen.split(" ", 1)[1] for screen in question.screens)
        assert _offers(question), text
        assert len(question.screens) <= mcp_confirm.MAX_MATERIAL_SCREENS + 1
        assert text.count(HEAD) == 1
        assert text.count(RATE) == 2 and text.count(BIAS) == 2


def test_the_crowded_reevaluation_screen_offers_approval(fx, ops_env):
    """比較の行には頻度を足さない (画面の数の上限)。今回の頻度は成績の行で読める。"""
    both = {"USDJPY": _result(), "EURUSD": _result()}
    old = {"trades": 36, "pf": 1.1, "avg_r": 0.01, "max_drawdown": 0.2, "eval_bars": 6257,
           "spread_fallback_bars": 5234}
    before = {pair: {"metrics": old, "source": "run", "run_id": 123456}
              for pair in ("USDJPY", "EURUSD")}
    _with_comparison(
        fx, ops_env, eval_timeframe="1h", base_interval="5m", in_sample=both, holdout=both,
        previous={"approval_id": fx.basis, "in_sample": before, "holdout": before},
        rejudge_findings=[{"name": f"partner_{n:02d}", "kind": "duplicate"} for n in range(3)],
        agent_claims={"summary": "あ" * 1500, "selection_rationale": "い" * 1500})
    detail = _detail(ops_env, fx.approval_id)
    assert detail["reevaluation"]["eval_timeframe"] == "1h"
    question = _question(detail)
    text = "".join(screen.split(" ", 1)[1].removeprefix("(続き) ") for screen in question.screens)
    assert _offers(question), text
    assert len(question.screens) <= mcp_confirm.MAX_MATERIAL_SCREENS + 1
    assert all(f"{pair} {scope}: 前回" in text for pair in ("USDJPY", "EURUSD")
               for scope in ("in_sample", "holdout"))
    assert text.count(HEAD) == 1
    assert text.count(RATE) == 2 and text.count(BIAS) == 2, text
    # 端末の表示は比較の行にも出す
    lines = reevaluation_view.lines(detail["reevaluation"], lambda value: value)
    assert sum(line.count(RATE) for line in lines) == 8
    assert sum(line.count("(足の数から概算)") for line in lines) == 4
