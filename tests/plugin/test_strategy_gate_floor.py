"""[profitability-floor] T1 Step 1-1 (2026-09-12): `_check_profitability_
floor` の判定規則 pin (設計書 §3「判定規則 (逐語)」)。

SETTINGS (`config/settings.yaml.example` 既定) は
`min_pf=1.0` / `require_positive_avg_r=True` / `require_holdout_evaluable=False`
(T3 で追加済み)。個別ケースは `SETTINGS.model_copy(update=...)` で閾値を
上書きする。
"""
from __future__ import annotations

import pytest

from agentic_fx.plugin.strategy_gate import (
    _check_profitability_floor,
    AGENT_BLOCKED_NOTICE,
    FLOOR_CONDITION_KINDS,
    floor_fail_items,
    floor_settings_kv,
    trades_per_eval_bar,
)

from tests.plugin.conftest import SETTINGS


def _m(trades, pf, avg_r, *, evaluable=True):
    return {"trades": trades, "pf": pf, "avg_r": avg_r, "evaluable": evaluable}


def _m2(trades, pf, avg_r, *, max_drawdown=0.1, eval_bars=100,
        evaluable=True):
    return {"trades": trades, "pf": pf, "avg_r": avg_r,
            "max_drawdown": max_drawdown, "eval_bars": eval_bars,
            "evaluable": evaluable}


# ---- F1: in_sample 段の境界 --------------------------------------------

def test_f1_pf_below_min_pf_fails():
    label, detail = _check_profitability_floor(
        {"USDJPY": _m(50, 0.99, 0.1)}, settings=SETTINGS, scope="in_sample")
    assert label == "unprofitable"
    assert "USDJPY" in detail


def test_f1_pf_equal_to_min_pf_passes():
    """`pf == min_pf` は PASS (`<` であって `<=` ではない)。"""
    label, detail = _check_profitability_floor(
        {"USDJPY": _m(50, 1.0, 0.1)}, settings=SETTINGS, scope="in_sample")
    assert label == ""
    assert detail == ""


def test_f1_pf_none_passes_gross_loss_zero():
    """`pf is None` (gross_loss==0) は PASS。素で `pf < min_pf` を書くと
    `TypeError` になる境界。"""
    label, _ = _check_profitability_floor(
        {"USDJPY": _m(50, None, 0.1)}, settings=SETTINGS, scope="in_sample")
    assert label == ""


def test_f1_avg_r_zero_fails_when_required():
    """`avg_r == 0.0` は FAIL (`<=`)。"""
    label, detail = _check_profitability_floor(
        {"USDJPY": _m(50, 1.5, 0.0)}, settings=SETTINGS, scope="in_sample")
    assert label == "unprofitable"
    assert "avg_r" in detail


def test_f1_4_trades_positive_pf_none_avg_r_positive_passes():
    """F1-4: `trades>0, pf=None, avg_r>0` は PASS。"""
    label, _ = _check_profitability_floor(
        {"USDJPY": _m(50, None, 0.05)}, settings=SETTINGS, scope="in_sample")
    assert label == ""


def test_f1_avg_r_not_required_when_require_positive_avg_r_false():
    settings = SETTINGS.model_copy(deep=True)
    settings.improve.gate.require_positive_avg_r = False
    label, _ = _check_profitability_floor(
        {"USDJPY": _m(50, 1.5, -0.2)}, settings=settings, scope="in_sample")
    assert label == ""


def test_f1_zero_trades_pair_is_skipped():
    label, _ = _check_profitability_floor(
        {"USDJPY": _m(0, None, None)}, settings=SETTINGS, scope="in_sample")
    assert label == ""


def test_l5_zero_trades_pair_is_skipped_even_with_nondegenerate_metrics():
    """L5 (2026-09-13、ローカル 1 周目 qwen 指摘): 上の
    `test_f1_zero_trades_pair_is_skipped` は `pf=None, avg_r=None` の
    退化 fixture のため、② (`trades==0` skip) を削除する変異でも ④ の
    `pf is not None`/`avg_r is not None` ガードに吸収されてすり抜けて
    しまう (G1/F2-4 と同型の欠陥)。`trades=0` でも `pf`/`avg_r` に
    具体的な (本来 FAIL する) 値を持つ fixture に差し替え、② の
    skip が確実に効いていることを確認する。"""
    label, _ = _check_profitability_floor(
        {"USDJPY": _m(0, 0.5, -0.1)}, settings=SETTINGS, scope="in_sample")
    assert label == ""


def test_l1_strict_holdout_guard_does_not_apply_to_in_sample_scope():
    """L1 (2026-09-13、ローカル 1 周目 ornith+qwen 独立到達 dup):
    `require_holdout_evaluable=True` でも in_sample scope では
    `evaluable=False` の pair を落とさない (① の strict 判定は
    holdout 限定、`scope == "holdout"` ガードそのものが効いているかを
    直接確認する — 既存テストはこの変異 (① の `scope=="holdout"` を
    外す/常時適用する) を 1 本も検出できなかった)。pf/avg_r が本来 FAIL
    する値でも、in_sample scope では ① を経由せず②③④ の通常経路のみで
    判定されることを固定する。"""
    settings = SETTINGS.model_copy(deep=True)
    settings.improve.gate.require_holdout_evaluable = True
    # evaluable=False だが pf/avg_r は合格値 — ① が in_sample にも
    # 適用される変異なら、evaluable=False だけで FAIL してしまう。
    label, _ = _check_profitability_floor(
        {"USDJPY": _m(50, 1.5, 0.1, evaluable=False)},
        settings=settings, scope="in_sample")
    assert label == ""


def test_f1_max_drawdown_and_kill_switch_latches_not_in_metrics_dict_still_passes():
    """判定式には `max_drawdown`/`kill_switch_latches` を一切見ない —
    metrics dict に含まれていなくても判定は動く (F10 系と対)。"""
    label, _ = _check_profitability_floor(
        {"USDJPY": {"trades": 50, "pf": 1.5, "avg_r": 0.1, "evaluable": True}},
        settings=SETTINGS, scope="in_sample")
    assert label == ""


# ---- F2: holdout 段 -----------------------------------------------------

def test_f2_4_holdout_not_evaluable_passes_by_default():
    """既定 `require_holdout_evaluable=False`: 標本不足は「悪いとは
    言わない」(R8) — evaluable=False でも通す。

    段0 是正 (2026-09-13、指揮者独立変異 G1): 元の fixture は
    `pf=None, avg_r=None` だったため、③ (R8 免除) を削除する変異でも
    ④ の `pf is not None`/`avg_r is not None` ガードに吸収されて
    すり抜けてしまい (M3 で実測: SURVIVED — designated pin が空振り)、
    R8 免除そのものを検証していなかった (F1-3 の pf/avg_r=None PASS と
    実質重複)。承認 #10 の holdout 実測形状
    (`trades=7, pf=0.5, avg_r=-0.1, evaluable=False`) に差し替える —
    この値は ④ の判定に通せば本来 FAIL する組み合わせであり、③ が
    なければ確実に `unprofitable` に反転する (メモリ
    `test-fixtures-from-real-transcripts`: 手書きの偽形状は緑のまま
    本番全滅)。"""
    label, _ = _check_profitability_floor(
        {"USDJPY": _m(7, 0.5, -0.1, evaluable=False)},
        settings=SETTINGS, scope="holdout")
    assert label == ""


def test_f2_5a_strict_holdout_evaluable_fails_with_nonzero_trades():
    settings = SETTINGS.model_copy(deep=True)
    settings.improve.gate.require_holdout_evaluable = True
    label, detail = _check_profitability_floor(
        {"USDJPY": _m(7, None, None, evaluable=False)},
        settings=settings, scope="holdout")
    assert label == "unprofitable"
    assert "holdout_not_evaluable" in detail


def test_f2_5b_strict_holdout_evaluable_fails_even_with_zero_trades():
    """codex I9 の契約: ① (strict holdout 判定) は zero-trade shortcut
    (②) より前 — trades==0 でも FAIL する。この判定を②の後に置く変異は
    段0 変異で殺す対象 (下記 mutation テストで確認)。"""
    settings = SETTINGS.model_copy(deep=True)
    settings.improve.gate.require_holdout_evaluable = True
    label, detail = _check_profitability_floor(
        {"USDJPY": _m(0, None, None, evaluable=False)},
        settings=settings, scope="holdout")
    assert label == "unprofitable"
    assert "holdout_not_evaluable" in detail


def test_f2_7_label_is_identical_string_across_scopes():
    label_in_sample, _ = _check_profitability_floor(
        {"USDJPY": _m(50, 0.5, 0.1)}, settings=SETTINGS, scope="in_sample")
    label_holdout, _ = _check_profitability_floor(
        {"USDJPY": _m(50, 0.5, 0.1)}, settings=SETTINGS, scope="holdout")
    assert label_in_sample == label_holdout == "unprofitable"


# ---- F3: 複数 pair -------------------------------------------------------

def test_f3_1_one_failing_pair_fails_whole_candidate():
    label, detail = _check_profitability_floor(
        {"USDJPY": _m(50, 1.5, 0.1), "EURUSD": _m(50, 0.5, 0.1)},
        settings=SETTINGS, scope="in_sample")
    assert label == "unprofitable"
    assert "EURUSD" in detail
    assert "USDJPY" not in detail


def test_f3_2_all_pairs_passing_passes():
    label, _ = _check_profitability_floor(
        {"USDJPY": _m(50, 1.5, 0.1), "EURUSD": _m(50, 1.2, 0.2)},
        settings=SETTINGS, scope="in_sample")
    assert label == ""


def test_drawdown_boundary_and_disable_are_independent_from_profitability():
    at_limit = _m2(50, 1.5, 0.1, max_drawdown=0.20, eval_bars=200)
    over_limit = _m2(50, 1.5, 0.1, max_drawdown=0.2000001, eval_bars=200)
    assert _check_profitability_floor({"USDJPY": at_limit}, settings=SETTINGS,
                                      scope="in_sample")[0] == ""
    assert _check_profitability_floor({"USDJPY": over_limit}, settings=SETTINGS,
                                      scope="in_sample")[0] == "unprofitable"
    settings = SETTINGS.model_copy(deep=True)
    settings.improve.gate.max_drawdown = None
    assert _check_profitability_floor(
        {"USDJPY": _m2(50, 1.5, 0.1, max_drawdown=0.99, eval_bars=200)},
        settings=settings, scope="in_sample")[0] == ""


def test_frequency_boundary_invalid_measurements_and_holdout_are_skipped():
    assert _check_profitability_floor(
        {"USDJPY": _m2(25, 1.5, 0.1, eval_bars=100)}, settings=SETTINGS,
        scope="in_sample")[0] == ""
    assert _check_profitability_floor(
        {"USDJPY": _m2(26, 1.5, 0.1, eval_bars=100)}, settings=SETTINGS,
        scope="in_sample")[0] == "unprofitable"
    for value in (True, "100", float("nan"), float("inf"), None):
        assert _check_profitability_floor(
            {"USDJPY": _m2(99, 1.5, 0.1, max_drawdown=value,
                              eval_bars=value)}, settings=SETTINGS,
            scope="in_sample")[0] == ""
    for trades in (True, "99", 99.0, -1, None):
        assert _check_profitability_floor(
            {"USDJPY": _m2(trades, 1.5, 0.1, eval_bars=100)},
            settings=SETTINGS, scope="in_sample")[0] == ""
    assert _check_profitability_floor(
        {"USDJPY": _m2(99, 1.5, 0.1, max_drawdown=0.99, eval_bars=1)},
        settings=SETTINGS, scope="holdout")[0] == ""


def test_pf_and_drawdown_both_return_kind_but_agent_detail_hides_new_kind():
    metrics = {"USDJPY": _m2(50, 0.5, -0.1, max_drawdown=0.99, eval_bars=1)}
    items = floor_fail_items(metrics, settings=SETTINGS, scope="in_sample")
    assert [item.kind for item in items] == ["pf", "drawdown_too_deep", "too_frequent"]
    label, detail = _check_profitability_floor(
        metrics, settings=SETTINGS, scope="in_sample", audience="agent")
    assert label == "unprofitable"
    assert "pf=" in detail
    assert "drawdown_too_deep" not in detail
    label, detail = _check_profitability_floor(
        {"USDJPY": _m2(50, 1.5, 0.1, max_drawdown=0.99)},
        settings=SETTINGS, scope="in_sample", audience="agent")
    assert label == "unprofitable" and detail == AGENT_BLOCKED_NOTICE


# ---- F 番号 gap 充足 (2026-09-13、コーディネータ指示): F1-2/F1-5/F1-7 --

def test_f1_2_pf_just_below_min_pf_fails_with_exact_label():
    label, _ = _check_profitability_floor(
        {"USDJPY": _m(50, 1.0 - 1e-9, 0.1)}, settings=SETTINGS,
        scope="in_sample")
    assert label == "unprofitable"  # 固定文言、完全一致


def test_f1_5_pf_pass_but_avg_r_fail_independent_gates():
    """F1-5: `pf==1.5` (合格) かつ `avg_r==-0.01` (不合格) → 2 門は独立
    なので FAIL。変異: avg_r 検査を落とす → killer (下記逆変異で確認)。"""
    label, detail = _check_profitability_floor(
        {"USDJPY": _m(50, 1.5, -0.01)}, settings=SETTINGS, scope="in_sample")
    assert label == "unprofitable"
    assert "avg_r" in detail


def test_f1_7_min_pf_zero_lets_low_pf_pass():
    settings = SETTINGS.model_copy(deep=True)
    settings.improve.gate.min_pf = 0.0
    label, _ = _check_profitability_floor(
        {"USDJPY": _m(50, 0.5, 0.1)}, settings=settings, scope="in_sample")
    assert label == ""


# ---- F2-1/F2-2/F2-3/F2-6 ------------------------------------------------

def test_f2_2_holdout_pf_equal_min_pf_passes_and_below_fails():
    label_pass, _ = _check_profitability_floor(
        {"USDJPY": _m(50, 1.0, 0.1, evaluable=True)}, settings=SETTINGS,
        scope="holdout")
    label_fail, _ = _check_profitability_floor(
        {"USDJPY": _m(50, 1.0 - 1e-9, 0.1, evaluable=True)},
        settings=SETTINGS, scope="holdout")
    assert label_pass == ""
    assert label_fail == "unprofitable"


def test_f2_3_holdout_evaluable_true_pf_pass_avg_r_fail():
    label, detail = _check_profitability_floor(
        {"USDJPY": _m(50, 1.2, -0.01, evaluable=True)}, settings=SETTINGS,
        scope="holdout")
    assert label == "unprofitable"
    assert "avg_r" in detail


# ---- [profitability-floor-fix] G1: 適用閾値 3 値の共有 helper -----------
# `floor_settings_kv` は switch.py の人間回廊 (`_run_full_gate`) が
# `activity`/例外文言に書く key=value 形式 (`min_pf=`/
# `require_positive_avg_r=`/`require_holdout_evaluable=`、既存 pin
# F6-11a が厳密一致で読む) と、改善ループの `gate_failed` activity 行
# (G1) の**唯一の**組み立て場所 — 二重実装しない。

def test_floor_settings_kv_matches_snapshot_order_and_format():
    kv = floor_settings_kv(SETTINGS.improve.gate)
    assert kv == (
        f"min_pf={SETTINGS.improve.gate.min_pf} "
        f"require_positive_avg_r={SETTINGS.improve.gate.require_positive_avg_r} "
        f"require_holdout_evaluable="
        f"{SETTINGS.improve.gate.require_holdout_evaluable} "
        f"max_drawdown={SETTINGS.improve.gate.max_drawdown} "
        f"max_trades_per_eval_bar={SETTINGS.improve.gate.max_trades_per_eval_bar}")


# ---- [profitability-floor-fix] G2: 落ちた pair を構造化して取り出す -----
# `floor_fail_items` は `_check_profitability_floor` の文字列組み立てと
# 同じ判定条件を再利用する内部 helper (二重実装しない)。改善ループの
# レポート本文 (G2) が「落ちた pair」のリストをここから取る。

def test_floor_fail_items_returns_failing_pairs_only():
    items = floor_fail_items(
        {"USDJPY": _m(50, 0.5, 0.1), "EURUSD": _m(50, 1.5, 0.1)},
        settings=SETTINGS, scope="in_sample")
    assert [item.pair for item in items] == ["USDJPY"]


def test_floor_fail_items_agrees_with_check_profitability_floor_string():
    per_pair = {"USDJPY": _m(50, 0.5, 0.1), "EURUSD": _m(50, 1.5, -1.0)}
    label, detail = _check_profitability_floor(
        per_pair, settings=SETTINGS, scope="in_sample")
    items = floor_fail_items(per_pair, settings=SETTINGS, scope="in_sample")
    assert label == "unprofitable"
    for item in items:
        assert item.pair in detail
        assert item.message in detail


def test_non_int_trades_skip_only_frequency_and_still_judge_pf_dd():
    for trades in (False, 0.0):
        failing_dd = {"USDJPY": _m2(trades, 1.5, 0.1, max_drawdown=0.99,
                                    eval_bars=100)}
        items = floor_fail_items(failing_dd, settings=SETTINGS,
                                  scope="in_sample")
        assert [i.kind for i in items] == ["drawdown_too_deep"]
        failing_pf = {"USDJPY": _m2(trades, 0.5, -0.1, eval_bars=100)}
        items = floor_fail_items(failing_pf, settings=SETTINGS,
                                  scope="in_sample")
        assert [i.kind for i in items] == ["pf"]
        assert _check_profitability_floor(
            failing_dd, settings=SETTINGS, scope="in_sample")[0] \
            == "unprofitable"
    assert floor_fail_items(
        {"USDJPY": _m2(0, 0.5, -0.1, max_drawdown=0.99, eval_bars=100)},
        settings=SETTINGS, scope="in_sample") == []


def test_agent_detail_is_the_fixed_notice_when_only_new_conditions_fail():
    label, detail = _check_profitability_floor(
        {"USDJPY": _m2(50, 1.5, 0.1, max_drawdown=0.99)},
        settings=SETTINGS, scope="in_sample", audience="agent")
    assert (label, detail) == ("unprofitable", AGENT_BLOCKED_NOTICE)


def test_agent_detail_for_pf_failure_ends_with_the_fixed_notice():
    _, detail = _check_profitability_floor(
        {"USDJPY": _m2(50, 0.5, -0.1, max_drawdown=0.99)},
        settings=SETTINGS, scope="in_sample", audience="agent")
    assert detail.startswith("in_sample: USDJPY: pf=0.5")
    assert detail.endswith(" — " + AGENT_BLOCKED_NOTICE)
    assert "drawdown_too_deep" not in detail


def test_human_detail_has_one_entry_per_pair_listing_every_kind():
    metrics = {"USDJPY": _m2(50, 0.5, -0.1, max_drawdown=0.99, eval_bars=1),
               "EURUSD": _m2(50, 1.5, 0.1, max_drawdown=0.99)}
    _, detail = _check_profitability_floor(
        metrics, settings=SETTINGS, scope="in_sample")
    assert detail.count("USDJPY:") == 1 and detail.count("EURUSD:") == 1
    first = detail.split(", EURUSD:")[0]
    assert "pf=" in first and "drawdown_too_deep" in first and "too_frequent" in first


def test_trades_per_eval_bar_is_the_single_validity_rule():
    assert trades_per_eval_bar(25, 100) == 0.25
    assert trades_per_eval_bar(0, 1) == 0.0
    assert trades_per_eval_bar(5, 2.5) == 2.0
    for trades, bars in ((True, 100), ("5", 100), (5.0, 100), (-1, 100),
                         (5, 0), (5, 0.5), (5, True), (5, "10"), (5, None),
                         (5, float("nan")), (5, float("inf"))):
        assert trades_per_eval_bar(trades, bars) is None


def test_condition_kinds_are_the_gate_kinds():
    metrics = {"USDJPY": _m2(99, 1.5, 0.1, max_drawdown=0.99, eval_bars=100)}
    kinds = tuple(i.kind for i in floor_fail_items(
        metrics, settings=SETTINGS, scope="in_sample"))
    assert kinds == FLOOR_CONDITION_KINDS


# ---- 平均 R が数でない・有限でない -------------------------------------

@pytest.mark.parametrize("avg_r", [
    None, float("nan"), float("inf"), float("-inf"), "0.5", True])
def test_avg_r_that_is_not_a_finite_number_fails(avg_r):
    items = floor_fail_items(
        {"USDJPY": _m(50, 1.5, avg_r)}, settings=SETTINGS, scope="in_sample")
    assert [item.kind for item in items] == ["avg_r"]


def test_unusable_avg_r_passes_when_the_avg_r_floor_is_off():
    settings = SETTINGS.model_copy(deep=True)
    settings.improve.gate.require_positive_avg_r = False
    assert floor_fail_items(
        {"USDJPY": _m(50, 1.5, float("nan"))}, settings=settings,
        scope="in_sample") == []


@pytest.mark.parametrize("require, trades, expected", [
    (False, 0, []), (False, 29, []), (False, 30, ["avg_r"]),
    (True, 0, ["holdout_not_evaluable"]), (True, 29, ["holdout_not_evaluable"]),
    (True, 30, ["avg_r"]),
])
def test_holdout_exemptions_are_unchanged_for_unusable_avg_r(
        require, trades, expected):
    settings = SETTINGS.model_copy(deep=True)
    settings.improve.gate.require_holdout_evaluable = require
    items = floor_fail_items(
        {"USDJPY": _m(trades, None, None, evaluable=trades >= 30)},
        settings=settings, scope="holdout")
    assert [item.kind for item in items] == expected
