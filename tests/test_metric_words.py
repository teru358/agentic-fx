"""成績行の追加 3 項目 (勝率・max DD・kill switch 回数) の語と桁、afx-ops の写しとの一致。"""
from __future__ import annotations

import ast
from pathlib import Path

from agentic_fx import metric_words as words
from agentic_fx.commands import Commands

AFX_OPS = Path(__file__).resolve().parents[1] / "afx-ops" / "afx_ops" / "metric_words.py"
_NAMES = ("WIN_RATE_LABEL", "MAX_DD_LABEL", "KILL_SWITCH_LABEL", "KILL_SWITCH_UNIT",
          "PERCENT_FORMAT", "MONTH_DAYS", "ESTIMATE_MIN_DAYS", "ESTIMATE_NOTE",
          "TIMEFRAME_MINUTES")

FULL = {"pf": 1.002, "trades": 864, "avg_r": 0.004158, "max_drawdown": 0.263,
        "win_rate": 0.429, "kill_switch_latches": 55}


def _afx_ops_literals() -> dict:
    found = {}
    for node in ast.parse(AFX_OPS.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id in _NAMES:
            found[node.targets[0].id] = ast.literal_eval(node.value)
    return found


def test_afx_ops_words_match_the_daemon_words():
    found = _afx_ops_literals()
    assert set(found) == set(_NAMES)
    for name in _NAMES:
        assert found[name] == getattr(words, name), name


def test_items_are_percent_one_decimal_and_integer_count():
    assert words.metric_items(FULL) == ["勝率 42.9%", "max DD 26.3%", "kill switch 55回"]


def test_missing_or_malformed_keys_are_omitted_without_error():
    assert words.metric_items({"pf": 1.0}) == []
    assert words.metric_items(None) == []
    assert words.metric_items({"win_rate": "x", "max_drawdown": float("nan"),
                               "kill_switch_latches": True}) == []
    assert words.metric_items({"kill_switch_latches": 0}) == ["kill switch 0回"]


def test_cli_line_carries_the_items_for_a_full_and_an_old_payload():
    full = Commands._metrics_lines("in_sample", FULL)
    assert full == ["in_sample: pf=1.002 trades=864 avg_r=0.004158 max_drawdown=0.263 "
                    "勝率 42.9% max DD 26.3% kill switch 55回"]
    old = Commands._metrics_lines("holdout", {"pf": 1.0, "trades": 3, "avg_r": 0.1,
                                              "max_drawdown": 0.5})
    assert old == ["holdout: pf=1.0 trades=3 avg_r=0.1 max_drawdown=0.5 max DD 50.0%"]
    per_pair = Commands._metrics_lines("holdout", {"USDJPY": FULL})
    assert per_pair[0].endswith("勝率 42.9% max DD 26.3% kill switch 55回")


def test_afx_ops_floor_condition_kinds_match_the_gate():
    from agentic_fx.plugin.strategy_gate import FLOOR_CONDITION_KINDS

    path = AFX_OPS.with_name("gate") / "improve_render.py"
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name) \
                and node.targets[0].id == "CONDITION_LABELS":
            assert tuple(ast.literal_eval(node.value)) == FLOOR_CONDITION_KINDS
            return
    raise AssertionError("CONDITION_LABELS not found")


def test_dd_trips_are_shown_as_record_only_and_old_latches_still_read():
    from agentic_fx.metric_words import metric_items
    assert "DD 作動 3回 (記録のみ)" in metric_items({"dd_trips": 3, "replay_rules": 2})
    assert "kill switch 2回" in metric_items({"kill_switch_latches": 2})
    assert metric_items({"win_rate": 0.5}) == ["勝率 50.0%"]
    assert metric_items({"dd_trips": True}) == []


def test_spread_coverage_words_match_in_both_packages():
    import importlib.util
    spec = importlib.util.spec_from_file_location('ops_metric_words', AFX_OPS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    metrics = {'spread_fallback_bars': 2, 'spread_configured_bars': 3,
               'spread_observed_bars': 4, 'spread_fallback_runs': 1, 'spread_configured_pips': 1.0,
               'spread_fallback_first_at': '2026-01-01T00:00:00+00:00',
               'spread_fallback_last_at': '2026-01-01T00:01:00+00:00'}
    expected = ['spread 足4/設定3/代用2本 設定値1pips 代用1区間 2026-01-01〜2026-01-01(UTC)']
    assert words.metric_items(metrics) == expected
    assert module.metric_items(metrics) == expected
    assert words.spread_short(metrics) == 'spread代用2本'


def test_the_configured_spread_is_left_out_when_the_pair_has_none():
    text = words.spread_item({"spread_fallback_bars": 0, "spread_configured_pips": None})
    assert "設定値" not in text
