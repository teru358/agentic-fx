"""改善 mission の prompt の目的節と禁止・必須の固定文字列 (AC-16)、床の
snapshot (AC-17)、配備済みの仮説族の一覧。"""
from __future__ import annotations

from pathlib import Path

import pytest

from agentic_fx.config import load_settings
from agentic_fx.loops.improve_context import (
    build_improve_context, deployed_families, render_family_attempts)
from agentic_fx.loops.improve_loop import ImproveLoop
from agentic_fx.loops.improve_rpc_ledger import ImproveRpcLedger
from agentic_fx.plugin.loader import IndicatorRef, PluginMeta
from agentic_fx.store.db import connect, init_db


_EXAMPLE = load_settings(
    Path(__file__).resolve().parents[2] / "config" / "settings.yaml.example")

OBJECTIVE_SENTENCES = (
    "配備済みと異なる市場仮説を、根拠と再現手順が明確な候補として 1 本ずつ増やす。",
    "候補の優先順位は仮説の違いと検証可能性で決め、"
    "収益指標は提出可否の床としてのみ用いる。",
    "既存仮説の調整は新規名を作らず、同名の更新として扱う。",
)

FORBIDDEN = (
    "全体収益", "PF 最大化", "標本不足", "標本 (取引数)", "評価可能",
    "30 trades", "holdout", "holdout_not_evaluable",
    "必ず実質的な変更を含めること", "試したパラメータと得られた pf",
    "avg_r を具体的に", "明確にパラメータを変え",
    "パラメータ・フィルタ・エントリ条件を",
    "変えて `run_backtest` をやり直し", "試したパラメータ群",
    "`unprofitable`", "unprofitable", "insufficient_trades",
    "無い指標は自前計算せず",
    "自前計算しないでください", "2 銘柄関係の指標は作れない", "不足指標",
    "直近の成績レポート", "集計期間: 直近", "ペア別成績", "時間帯別分布",
)

REQUIRED = (
    "`by_direction` は合計の成績の内訳で、候補の仮説を見直すための診断です。",
    "`evaluable` が false の向きは取引が足りず、良し悪しを言えません。",
    "勝率が低いだけで、その向きが悪いとは限りません。",
    "コードと `directions` の両方をその向きだけにし、`run_backtest` をやり直してください。",
    "内訳の数字も成績値なので、note・申し送り・選んだ理由に書かないでください。",
    "同じ条件や数値だけを変えた候補は出し直さないでください。",
    "not_submitted",
    "`selected.idea` と `discoveries` にも成績値を書かないでください。",
    "`observation:family_redirect:<name>` は、配備済みの `<name>` と同じ仮説族です。`<name>` の更新として出すことも選べます。`approval_pending (警告: …)` は承認待ちで、警告は人間が承認画面で確認します。警告の `duplicate_logic` は既存と論理が一致、`duplicate_metrics` は過去の候補と成績が一致、`family_match:<name>` は配備済みの `<name>` と同じ仮説族、`indicator_duplicate` は配備済みまたは承認待ちの指標と出力が一致、`comparison_unavailable` は比較の一部ができなかったことを示します。",
    "**strategy は、同じ定義の indicator が配備済みなら `indicators:` で宣言して使ってください**",
    "**配備済みに無い計算は、strategy の中に書いてかまいません。** そのまま backtest と self-test を受けます。複数の strategy で使い回す価値がある計算は、この mission の候補を `kind: indicator` の plugin にして新設できます (self-test のみで提出。`run_backtest` は strategy 専用。strategy と同時には提出できず、承認・配備の後の mission で `indicators:` に書けます)。配備済みに同じ定義があれば別名で作らず再利用してください。",
    "**2 銘柄の関係 (リターンの差・相関など) は、この通過 indicator の値と主系列から strategy の中で計算できます。**",
    "参照の足は strategy の `timeframe` と同じにし、`max_age` は最短の `1m` にします。",
    "計算に使う範囲に空が 1 つでもあれば、その判断は見送ります。",
    "空を前の値で埋めないでください (`pct_change(fill_method=None)`)。",
    "`max_bars` は計算に使う本数を覆う値にします (n 本分のリターンには n+1 本)。参照する indicator の `max_bars` を超える値は拒否されます。",
    "未配備の indicator は、それ自体を `kind: indicator` の候補として作る選択肢です (規律 7)。",
    "方針は規律の範囲で、仮説と候補の種類 (indicator / strategy) の選択を導きます。規律と矛盾する方針は規律が優先します。",
    "`artifact.kind` は `indicator` か `strategy`。indicator 候補は `outputs` を `config.yaml` に宣言し、self-test で warmup と出力列を確認します。",
)


def _settings(*, min_pf=1.0, positive_avg_r=True, holdout_evaluable=False):
    gate = _EXAMPLE.improve.gate.model_copy(update={
        "min_pf": min_pf, "require_positive_avg_r": positive_avg_r,
        "require_holdout_evaluable": holdout_evaluable})
    return _EXAMPLE.model_copy(update={
        "improve": _EXAMPLE.improve.model_copy(update={"gate": gate})})


class _Ctx:
    def __init__(self, tmp_path):
        self.staging_dir = tmp_path / "staging"
        self.source_snapshot_dir = tmp_path / "source"
        self.inventory_view = {"plugins": [], "pin_broken_strategies": []}
        self.baseline_gate_mode = "off"


def _render(tmp_path, settings, *, inventory_metas=None, mode="off"):
    conn = connect(tmp_path / "p.db")
    init_db(conn)
    ctx_data = build_improve_context(
        conn, settings=settings, root=tmp_path,
        allowed_backlog_ids=None,
        inventory_view={"plugins": [], "pin_broken_strategies": []},
        inventory_metas=inventory_metas)
    conn.close()
    loop = ImproveLoop.__new__(ImproveLoop)
    loop._settings = settings
    ctx = _Ctx(tmp_path)
    ctx.baseline_gate_mode = mode
    return loop._render_improve_mission_prompt(ctx_data, ctx=ctx)


_SETTINGS_CASES = {
    "example": _settings(),
    "strict": _settings(holdout_evaluable=True),
    "no_avg_r": _settings(positive_avg_r=False),
    "relaxed": _settings(min_pf=0.0, positive_avg_r=False),
}


@pytest.mark.parametrize("case", sorted(_SETTINGS_CASES))
def test_ac16_prompt_contains_none_of_the_forbidden_strings(tmp_path, case):
    rendered = _render(tmp_path, _SETTINGS_CASES[case])
    for text in FORBIDDEN:
        assert text not in rendered, text


@pytest.mark.parametrize("case", sorted(_SETTINGS_CASES))
def test_ac16_prompt_contains_every_required_string(tmp_path, case):
    rendered = _render(tmp_path, _SETTINGS_CASES[case])
    for sentence in OBJECTIVE_SENTENCES:
        assert sentence in rendered, sentence
    for text in REQUIRED:
        assert text in rendered, text


def test_ac16_objective_section_comes_before_the_report_sections(tmp_path):
    rendered = _render(tmp_path, _settings())
    objective = rendered.index("## 目的")
    assert objective < rendered.index("## 改善履歴")
    for sentence in OBJECTIVE_SENTENCES:
        assert rendered.index(sentence) > objective


def test_ac31_user_policy_precedes_discipline_and_policy_body():
    template = (Path(__file__).resolve().parents[2] / "src" / "agentic_fx"
                / "loops" / "prompts" / "improve_mission.md").read_text()
    priority = ("方針は規律の範囲で、仮説と候補の種類 (indicator / strategy) の選択を導きます。"
                "規律と矛盾する方針は規律が優先します。")
    assert template.index("## ユーザー方針") < template.index("## 規律")
    assert template.index(priority) < template.index("{user_policy_tail}")


def test_plugin_prompt_explains_forbidden_attribute_names():
    template = (Path(__file__).resolve().parents[2] / "src" / "agentic_fx"
                / "loops" / "prompts" / "improve_mission.md").read_text()
    assert "属性参照 (`df.open` など) にも及びます" in template
    assert '`df["open"]` のように添字で読んでください' in template


def test_ac16_floor_sentence_has_the_value_and_no_holdout_condition(tmp_path):
    rendered = _render(tmp_path, _settings(holdout_evaluable=True))
    assert "`pf >= 1.0`" in rendered
    assert "`avg_r > 0`" in rendered
    assert "提出しないでください" in rendered
    relaxed = _render(tmp_path, _settings(min_pf=0.0, positive_avg_r=False))
    assert "`pf >= 0.0`" in relaxed and "`avg_r > 0`" not in relaxed


def test_ac16_discoveries_description_names_idea_and_fact_only(tmp_path):
    rendered = _render(tmp_path, _settings())
    assert '"kind": "idea"' in rendered
    assert '"kind": "task"' not in rendered
    assert "仮説の記述として書き" in rendered


def test_ac16_no_unexpanded_placeholder_remains(tmp_path):
    rendered = _render(tmp_path, _settings())
    for token in ("{deployed_families}", "{profitability_floor_rule}",
                  "{improvement_history_table}"):
        assert token not in rendered


# --- 配備済みの仮説族の一覧 ----------------------------------------------------

def _meta(name, kind, *, timeframe="1h", pairs=("USDJPY",), indicators=()):
    return PluginMeta(
        name=name, kind=kind, path=Path("."), params={"secret_param": 7},
        timeframe=timeframe, pairs=tuple(pairs), max_bars=100,
        content_hash="c" * 64, artifact_hash="a" * 64,
        indicators=tuple(IndicatorRef(alias=p, plugin=p, params={}, pin=None)
                         for p in indicators),
        outputs=("v",) if kind == "indicator" else None)


def test_deployed_families_list_names_and_composition_only(tmp_path):
    metas = [
        _meta("rsi_boll", "strategy", indicators=("rsi", "bollinger")),
        _meta("rsi", "indicator", pairs=()),
        _meta("bollinger", "indicator", pairs=()),
        _meta("bare", "strategy"),
    ]
    rendered = _render(tmp_path, _settings(), inventory_metas=metas)
    assert "## 仮説族の試行状況" in rendered
    assert "## 配備済みの仮説族" not in rendered
    section = rendered.split("## 仮説族の試行状況")[1].split("## 現行構成")[0] \
        if rendered.index("## 仮説族の試行状況") < rendered.index("## 現行構成") \
        else rendered.split("## 仮説族の試行状況")[1]
    assert ("| strategy:bollinger,rsi@1h@USDJPY | 0 | - | - | "
            "yes (rsi_boll) |") in section
    assert "| indicator:rsi@1h | 0 | - | - | yes (rsi) |" in section
    assert "- bare (strategy): timeframe=1h, pairs=USDJPY, " \
        "indicators=[(なし)]" in section
    assert "同名の更新" in rendered
    # 成績・パラメータ値・hash は載らない
    assert "secret_param" not in section


def test_deployed_families_empty_is_explicit():
    empty = {"rows": [], "unkeyed_deployed": [], "entries_omitted": 0,
             "invalid_name_count": 0}
    assert deployed_families([]) == []
    assert render_family_attempts(empty) == "(なし)"


# --- AC-17 -----------------------------------------------------------------

def test_ac17_approval_payload_floor_snapshot_carries_the_new_values(
        loop_min, conn, monkeypatch):
    gate = loop_min._settings.improve.gate
    monkeypatch.setattr(gate, "min_pf", 1.0)
    monkeypatch.setattr(gate, "require_positive_avg_r", True)
    monkeypatch.setattr(gate, "require_holdout_evaluable", True)
    ledger = ImproveRpcLedger(rpc_timeout_sec_by_kind={})
    ledger.freeze()

    payload = loop_min._build_approval_payload(
        conn, name="x", kind="indicator", content_hash="c",
        artifact_hash="a", ctx_ledger=ledger, mission_id=1,
        backlog_id=1, candidate_origin="staging", candidate_path="p",
        gate_metrics={}, output={}, now=loop_min._clock.now(), base={"kind": "none"})

    assert payload["profitability_floor"] == {
        "min_pf": 1.0, "require_positive_avg_r": True,
        "require_holdout_evaluable": True,
        "max_drawdown": 0.20, "max_trades_per_eval_bar": 0.25}


_SAME_NAME_SENTENCE = "同名で更新する候補は、配備中の版を上回ることが採用の条件である。"


@pytest.mark.parametrize("mode", ["off", "shadow", "enforce"])
def test_prompt_never_carries_the_same_name_sentence(tmp_path, mode):
    assert _SAME_NAME_SENTENCE not in _render(tmp_path, _settings(), mode=mode)


@pytest.mark.parametrize("mode", ["off", "shadow", "enforce"])
def test_prompt_has_no_forbidden_comparison_words(tmp_path, mode):
    rendered = _render(tmp_path, _settings(), mode=mode)
    for word in ("baseline", "not_improved", "same_name_contract_changed",
                 "holdout"):
        assert word not in rendered.lower(), word


@pytest.mark.parametrize("mode", ["shadow", "enforce"])
def test_comparison_mode_prompt_is_byte_identical_to_off(tmp_path, mode):
    assert _render(tmp_path, _settings(), mode=mode) \
        == _render(tmp_path, _settings(), mode="off")


def _prompt_indicators_block(rendered):
    import re
    import textwrap
    import yaml
    m = re.search(r"```yaml\n(\s*indicators:\n.*?)```", rendered, re.S)
    assert m, "indicators example block missing"
    return yaml.safe_load(textwrap.dedent(m.group(1)))


def test_prompt_indicators_example_parses_through_the_loader(tmp_path):
    import yaml
    from agentic_fx.plugin import loader
    rendered = _render(tmp_path, _settings())
    block = _prompt_indicators_block(rendered)
    assert any(r.get("plugin") == "ema" for r in block["indicators"].values())
    d = tmp_path / "cand"
    d.mkdir()
    (d / "plugin.py").write_text(
        "def evaluate(df, indicators, signals, params):\n"
        "    return {'action': 'hold', 'rationale': 'x'}\n")
    (d / "test_plugin.py").write_text("def test_x():\n    pass\n")
    cfg = {"kind": "strategy", "timeframe": "1h", "pairs": ["USDJPY"],
           "exit_mode": "levels", "max_bars": 200, **block}
    (d / "config.yaml").write_text(yaml.safe_dump(cfg))
    meta, reason = loader.discover_one_with_reason(d, "cand")
    assert reason is None, reason
    refs = {r.alias: r for r in meta.indicators}
    assert all(r.symbol != "self" and r.timeframe == "1h" for r in refs.values())


def test_prompt_cross_symbol_example_resolves_with_the_shortest_max_age(tmp_path):
    import re
    import textwrap
    import yaml
    from agentic_fx.plugin import loader
    rendered = _render(tmp_path, _settings())
    blocks = re.findall(r"```yaml\n(\s*indicators:\n.*?)```", rendered, re.S)
    text = textwrap.dedent(next(b for b in blocks if "max_age" in b))
    for placeholder, value in (("<通過 indicator の名前>", "px"),
                               ("<reference_symbols の 1 つ>", "JP225"),
                               ("<strategy と同じ足>", "1h")):
        text = text.replace(placeholder, value)
    d = tmp_path / "cand"
    d.mkdir()
    (d / "plugin.py").write_text(
        "def evaluate(df, indicators, signals, params):\n"
        "    return {'action': 'hold', 'rationale': 'x'}\n")
    (d / "test_plugin.py").write_text("def test_x():\n    pass\n")
    cfg = {"kind": "strategy", "timeframe": "1h", "pairs": ["USDJPY"],
           "exit_mode": "levels", "max_bars": 200, **yaml.safe_load(text)}
    (d / "config.yaml").write_text(yaml.safe_dump(cfg))
    meta, reason = loader.discover_one_with_reason(d, "cand")
    assert reason is None, reason
    (ref,) = meta.indicators
    assert (ref.timeframe, ref.max_age) == ("1h", "1m")


def test_prompt_names_no_specific_raw_series_plugin(tmp_path):
    rendered = _render(tmp_path, _settings())
    assert "plugin: ohlcv" not in rendered
    assert "通過 indicator を `symbol:` 付きで宣言する" in rendered
    assert "2 本を同時に受け取る indicator の契約は未対応" in rendered


def test_prompt_lock_sentence_runs_backtest_before_self_test(tmp_path):
    rendered = _render(tmp_path, _settings())
    i = rendered.index("ロック後に `run_backtest`、続けて `run_plugin_tests`")
    assert i > rendered.index("lock_staging_deps(name=")


def test_prompt_lists_every_analyze_corr_kind_with_exact_keys(tmp_path):
    from agentic_fx.backtest.analysis import _REQUEST_SCHEMA
    rendered = _render(tmp_path, _settings())
    for kind, keys in _REQUEST_SCHEMA.items():
        line = next(ln for ln in rendered.splitlines()
                    if f'"kind": "{kind}"' in ln)
        for k in keys:
            assert f'"{k}"' in line


_SKIP_REASONS_BLOCK = """\
   `skipped_bars_by_reason` の意味:
   - `missing`: 参照 symbol が読み取れない、または判断時刻までに閉じた参照足を選べない場合です。
   - `age_exceeded`: 選んだ参照足が `max_age` より古い場合です。原因の例は参照市場の休場・早期クローズ・欠損です。
   - `indicator_unavailable`: worker が `indicator_unavailable` または `reference_unavailable` を返した場合です。原因の例は履歴先頭の warmup です。strategy の呼出し後の失敗も含みます。
   - `reference_window_exceeded_at_runtime`: 参照の窓が実行時の上限を超えた場合です。

   除外された判断からは取引の提案を採用しません。0 取引や取引が少ないときは、除外・提案が出ていない・発注の前提を満たさない・未決済を区別して調べてください。
"""


def test_backtest_skip_reasons_are_explained(tmp_path):
    import re
    from agentic_fx.plugin.reference_frames import (
        FETCH_STATE_REASONS, REFERENCE_REASONS, RUNTIME_WINDOW_REASON)

    rendered = _render(tmp_path, _settings())
    head = "   `skipped_bars_by_reason` の意味:\n"
    assert rendered.count(head) == 1
    block = head + rendered.split(head, 1)[1].split("\n5.", 1)[0] + "\n"
    assert block == _SKIP_REASONS_BLOCK
    reasons = set(re.findall(r"^   - `([a-z_]+)`:", block, re.M))
    assert reasons == (set(REFERENCE_REASONS) - set(FETCH_STATE_REASONS)) | {RUNTIME_WINDOW_REASON}
