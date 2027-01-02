"""検証の時間足・取引の頻度が承認カードと web の承認の頁に出ること。"""
from __future__ import annotations

from afx_ops import reevaluation_text
from afx_ops.gate.render import (BODY_CHARS, PARAM_ROWS, PERFORMANCE_ROWS, approval_blocks,
                                 escape_discord, render_approval)
from afx_ops.web.render import _performance_section
from tests.gate.test_render_reconcile import _change, _record

HEAD = "1h 足で判断 (再生は 5m 足)"
RATE = "月に約 3.0 回 (約 12.0 か月で 36 回)"
BIAS = "取引のあった月 9/12・最多の月 11 回"


def _row(pair, **changes):
    return {"pair": pair, "trades": 36, "pf": 1.25, "avg_r": 0.05, "win_rate": 0.429,
            "max_drawdown": 0.263, "dd_trips": 2, "eval_days": 365, "eval_bars": 6257,
            "month_blocks": 12, "month_blocks_active": 9, "month_blocks_peak": 11,
            "spread_fallback_bars": 5234, "spread_configured_bars": 72001,
            "spread_observed_bars": 22113, "spread_fallback_runs": 318,
            "spread_configured_pips": 1.5,
            "spread_fallback_first_at": "2025-01-03T12:00:00+00:00",
            "spread_fallback_last_at": "2026-01-03T21:59:00+00:00", **changes}


def _detail(**changes):
    rows = [_row("USDJPY"), _row("EURUSD")]
    return {"kind": "plugin", "status": "pending", "eval_timeframe": "1h", "base_interval": "5m",
            "change": _change(performance={"in_sample": rows, "holdout": rows}), **changes}


def test_the_card_shows_the_heading_once_and_the_items_per_pair():
    detail = _detail()
    body = render_approval(_record(), detail)
    assert f"成績 (in-sample) {HEAD}:\n" in body and body.count(HEAD) == 1
    assert body.count(RATE) == 2 and body.count(BIAS) == 2


def test_the_crowded_card_keeps_every_item_and_the_approve_button():
    """成績の行と設定の差を上限の件数まで並べ、spread の内訳・警告・長い申告を重ねる。"""
    rows = [_row(pair) for pair in ("USDJPY", "EURUSD", "GBPUSD", "AUDUSD")]
    assert len(rows) == PERFORMANCE_ROWS
    detail = _detail(warnings=[{"code": "floor_failed", "text": "警告: " + "あ" * 150}])
    detail["change"]["performance"] = {"in_sample": rows, "holdout": rows}
    detail["change"]["params"]["items"] = [
        {"key": f"params.value_{n}", "old": "14", "new": "10"} for n in range(PARAM_ROWS)]
    detail["change"]["summary"] = "申告" * 500
    assert approval_blocks(7, detail) == (False, False)
    body = render_approval(_record(), detail)
    assert len(body) <= BODY_CHARS
    assert body.count(RATE) == len(rows) and body.count(BIAS) == len(rows)
    assert all(escape_discord(item["key"]) in body
               for item in detail["change"]["params"]["items"])


def test_an_old_daemon_or_payload_is_silently_omitted():
    old = {"pair": "USDJPY", "trades": 36, "pf": 1.25, "avg_r": 0.05}
    detail = {"kind": "plugin", "status": "pending",
              "change": _change(performance={"in_sample": [old], "holdout": []})}
    body = render_approval(_record(), detail)
    assert "成績 (in-sample):\nUSDJPY / trades 36 / PF 1.25 / avg R 0.05\n" in body + "\n"
    assert "回 (約" not in body and "足で判断" not in body


def test_the_web_result_section_shows_both_scopes():
    detail = _detail()
    page = _performance_section(detail["change"], detail)
    assert page.count(f"<p>{HEAD}</p>") == 1
    assert page.count(RATE) == 4 and page.count(BIAS) == 4
    old = _performance_section(detail["change"])
    assert "足で判断" not in old and old.count(RATE) == 4


def _reevaluation(metrics, previous):
    rows = [{"pair": pair, "scope": scope,
             "previous": {"metrics": previous, "source": "run", "run_id": 123456},
             "current": metrics}
            for pair in ("USDJPY", "EURUSD") for scope in ("in_sample", "holdout")]
    return _detail(candidate_origin="reevaluation", reevaluation={
        "name": "sma_cross", "reevaluates_approval_id": 3, "rows": rows, "eval_timeframe": "1h",
        "previous_at": "2026-01-01T00:00:00+00:00", "eval_now": "2027-01-01T00:00:00+00:00",
        "rules_differ": True, "period": "differs"})


def test_the_crowded_reevaluation_card_keeps_every_row_and_the_buttons():
    metrics = {key: value for key, value in _row("USDJPY").items() if key != "pair"}
    previous = {"trades": 36, "pf": 1.1, "avg_r": 0.01, "max_drawdown": 0.2,
                "eval_bars": 6257, "spread_fallback_bars": 5234}
    detail = _reevaluation(metrics, previous)
    described = reevaluation_text.describe(detail, lambda value: value)
    assert all(BIAS in text and f"{RATE} (足の数から概算)" in text for _, text in described.rows)
    assert approval_blocks(7, detail) == (False, False)
    body = render_approval(_record(), detail)
    assert f"前回 → 今回 ({HEAD}):" in body
    assert body.count(escape_discord(RATE)) == 8 and body.count(escape_discord(BIAS)) == 4
