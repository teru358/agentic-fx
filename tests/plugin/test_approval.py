"""approval.py (submit_plugin / bless) のテスト (プラン 7 Task 6)。

fake pytest_runner/sandbox_run/run_in_sample_fn を注入する経路は実サブ
プロセスを一切起動しない。実サブプロセスは統合テスト 2 本のみ
(①既定 pytest_runner の実サブプロセス実行 ②strategy 経路の実
PluginSession + 実 holdout.run_in_sample — 実行時間の実測記録が目的)。
CLI 配線テストは entry.main([...]) 経由で `agentic_fx.plugin.approval.
submit_plugin`/`bless` が実際に呼ばれることを検証する (「単体が緑でも
誰からも呼ばれない」を防ぐ — service.run_service も併せて patch し、
配線漏れがあってもテストが service 起動でハングしないようにする)。
"""
from __future__ import annotations

import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agentic_fx.backtest.holdout import holdout_boundary
from agentic_fx.config import load_settings
from agentic_fx import entry
from agentic_fx.entry import main
from agentic_fx.plugin import approval
from agentic_fx.plugin import loader as plugin_loader
from agentic_fx.plugin.gate_pytest import GateResult
from agentic_fx.plugin.loader import PluginMeta, content_hash as real_content_hash
from agentic_fx.plugin.resolve import ResolvedIndicatorSet
from agentic_fx.store import approvals as approvals_store
from agentic_fx.store import ohlcv as ohlcv_store
from agentic_fx.store.db import connect, init_db

_REPO_ROOT = Path(__file__).resolve().parents[2]
_EXAMPLE = _REPO_ROOT / "config" / "settings.yaml.example"
_SMA_CROSS_DIR = _REPO_ROOT / "docs" / "examples" / "plugins" / "sma_cross"

NOW = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)

# [indicator-consumption-wiring] T3 Step 3-1: `_validate_strategy` の
# `resolved` はキーワード必須になった。本ファイルの strategy 直接呼び出し
# はいずれも依存 0 本の strategy を使うため空集合で十分。
_EMPTY = ResolvedIndicatorSet.empty(Path("/nonexistent/plugins"))

INDICATOR_PY = """
def compute(df, params):
    return {"v": 1.0}
"""

STRATEGY_PY = """
def evaluate(df, indicators, signals, params):
    return {"action": "hold", "rationale": "noop"}
"""

SIGNAL_PY = """
def detect(df, params):
    return []
"""

TEST_PY_OK = """
def test_placeholder():
    pass
"""

TEST_PY_IMPORT_OS = """
import os


def test_placeholder():
    pass
"""


@pytest.fixture(scope="module")
def settings():
    base = load_settings(_EXAMPLE)
    return base.model_copy(update={
        "backtest": base.backtest.model_copy(update={"eval_source": "dukascopy"})})


# [indicator-consumption-wiring] T4a Step 4-1a: プランのテスト片は
# `settings` フィクスチャを取らず module-level 定数 `SETTINGS` を直接
# 使う形で書かれている (T3 report の逸脱と同じ機械的対応)。
SETTINGS = load_settings(_EXAMPLE)


def _conn(tmp_path: Path) -> sqlite3.Connection:
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


def _write_plugin(base: Path, name: str, *, kind: str, plugin_py: str,
                  config_yaml: str, test_py: str = TEST_PY_OK) -> Path:
    d = base / name
    d.mkdir()
    (d / "plugin.py").write_text(plugin_py)
    (d / "config.yaml").write_text(config_yaml)
    (d / "test_plugin.py").write_text(test_py)
    return d


def _indicator_meta(d: Path, name: str = "ind") -> PluginMeta:
    return PluginMeta(name=name, kind="indicator", path=d, params={},
                      timeframe=None, pairs=(), max_bars=200,
                      content_hash=real_content_hash(d))


def _strategy_meta(d: Path, *, name: str = "strat",
                   pairs: tuple[str, ...] = ("USDJPY",),
                   timeframe: str = "1h") -> PluginMeta:
    return PluginMeta(name=name, kind="strategy", path=d, params={},
                      timeframe=timeframe, pairs=pairs, max_bars=200,
                      content_hash=real_content_hash(d))


def _signal_meta(d: Path, *, name: str = "sig") -> PluginMeta:
    return PluginMeta(name=name, kind="signal", path=d, params={},
                      timeframe="1h", pairs=("USDJPY",), max_bars=200,
                      content_hash=real_content_hash(d))


def _ok_pytest_runner(_path: Path) -> GateResult:
    return GateResult(passed=True, returncode=0,
                      stdout_tail="1 passed in 0.01s", duration_sec=0.01)


def _fail_pytest_runner(_path: Path) -> GateResult:
    return GateResult(passed=False, returncode=1,
                      stdout_tail="1 failed in 0.01s", duration_sec=0.01)


def _count_rows(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0]


# --- 最終レビュー F1 (Fable/codex 両方一致, Important): max_bars_limit ----


def test_submit_rejects_max_bars_over_limit_and_creates_no_row(tmp_path, settings):
    """`max_bars: 500000` のような plugin は、承認バックテストの毎バケッ
    トで全履歴読みを起こしうる (producer は資金保護処理より前に走るため
    tick 遅延の実害がある)。市場ツール (get_indicators) だけが照合してい
    た上限を、承認ゲート冒頭でも fail closed で照合する — 超過なら
    check_source/pytest に進む前に ValueError で行 0 件のまま終える。"""
    d = _write_plugin(tmp_path, "ind_huge", kind="indicator",
                      plugin_py=INDICATOR_PY, config_yaml="kind: indicator\n")
    meta = PluginMeta(name="ind_huge", kind="indicator", path=d, params={},
                      timeframe=None, pairs=(), max_bars=500_000,
                      content_hash=real_content_hash(d))
    conn = _conn(tmp_path)

    with pytest.raises(ValueError, match="max_bars_limit"):
        approval.submit_plugin(conn, meta, settings=settings, now=NOW,
                               pytest_runner=_ok_pytest_runner)
    assert _count_rows(conn) == 0


def test_submit_accepts_max_bars_at_limit_boundary(tmp_path, settings):
    """`max_bars == settings.plugin.max_bars_limit` は許容される境界
    (`>` 判定であって `>=` ではない)。"""
    d = _write_plugin(tmp_path, "ind_at_limit", kind="indicator",
                      plugin_py=INDICATOR_PY, config_yaml="kind: indicator\n")
    meta = PluginMeta(name="ind_at_limit", kind="indicator", path=d, params={},
                      timeframe=None, pairs=(),
                      max_bars=settings.plugin.max_bars_limit,
                      content_hash=real_content_hash(d))
    conn = _conn(tmp_path)

    approval_id = approval.submit_plugin(
        conn, meta, settings=settings, now=NOW, pytest_runner=_ok_pytest_runner)
    assert isinstance(approval_id, int)
    assert _count_rows(conn) == 1


# --- ① pytest 失敗で行ができない --------------------------------------

def test_pytest_failure_raises_value_error_and_creates_no_row(tmp_path, settings):
    d = _write_plugin(tmp_path, "ind", kind="indicator", plugin_py=INDICATOR_PY,
                      config_yaml="kind: indicator\n")
    meta = _indicator_meta(d)

    with pytest.raises(ValueError, match="failed pytest"):
        approval.submit_plugin(_conn(tmp_path), meta, settings=settings, now=NOW,
                               pytest_runner=_fail_pytest_runner)


def test_pytest_failure_creates_no_approval_row(tmp_path, settings):
    d = _write_plugin(tmp_path, "ind", kind="indicator", plugin_py=INDICATOR_PY,
                      config_yaml="kind: indicator\n")
    meta = _indicator_meta(d)
    conn = _conn(tmp_path)
    with pytest.raises(ValueError):
        approval.submit_plugin(conn, meta, settings=settings, now=NOW,
                               pytest_runner=_fail_pytest_runner)
    assert _count_rows(conn) == 0


# <!-- precheck 2026-08-22: T6-B1 --> fail closed: `GateResult.passed` を
# 読む (旧実装は `returncode` しか見ず、hash 不一致・timeout でも
# `returncode == 0` なら承認申請行を作っていた — fail open)。


def test_gate_hash_mismatch_creates_no_approval_row_even_when_returncode_zero(
        tmp_path, settings):
    """`run_gate_pytest` は候補 hash 不一致のとき `GateResult(passed=False,
    returncode=<pytest の実 returncode>)` を返す — テスト自体が緑なら
    returncode は 0。`submit_plugin` が `returncode` だけを見ていると
    この分岐を見落として承認申請行を作ってしまう (fail open) — 直接
    `passed=False, returncode=0` を注入して確認する (B1 主 pin)。"""
    d = _write_plugin(tmp_path, "ind", kind="indicator", plugin_py=INDICATOR_PY,
                      config_yaml="kind: indicator\n")
    meta = _indicator_meta(d)
    conn = _conn(tmp_path)

    def hash_mismatch_runner(_path: Path) -> GateResult:
        return GateResult(passed=False, returncode=0,
                          stdout_tail="1 passed in 0.01s\n[gate_pytest] "
                                      "candidate content changed during "
                                      "test run (hash mismatch) — rejecting",
                          duration_sec=0.01)

    with pytest.raises(ValueError, match="failed pytest"):
        approval.submit_plugin(conn, meta, settings=settings, now=NOW,
                               pytest_runner=hash_mismatch_runner)
    assert _count_rows(conn) == 0


def test_gate_hash_mismatch_fault_injection_via_default_runner_creates_no_row(
        tmp_path, settings, monkeypatch):
    """B1 副 killer (統合): 既定 pytest_runner (`run_gate_pytest`、実
    Landlock プロセス) を使い、`hashes_of` を fault injection して pytest
    実行の間に候補が改ざんされた状態を再現する (6-B′ の
    `test_run_gate_pytest_fails_when_hash_changes_between_before_and_after`
    と同じ手法)。`submit_plugin` を通したときに承認申請行が **0 件**の
    ままであること — `GateResult.passed` が本番経路 (`submit_plugin`)
    まで届いていることを検証する。"""
    from agentic_fx.core.landlock import is_available
    if not is_available():
        pytest.skip("Landlock not available on this kernel/architecture")

    d = _write_plugin(tmp_path, "ind_tamper", kind="indicator",
                      plugin_py=INDICATOR_PY, config_yaml="kind: indicator\n")
    meta = _indicator_meta(d, name="ind_tamper")
    conn = _conn(tmp_path)

    import agentic_fx.plugin.gate_pytest as gate_mod
    real_hashes_of = gate_mod.hashes_of
    call_count = {"n": 0}

    def tampering_hashes_of(plugin_dir):
        call_count["n"] += 1
        if call_count["n"] == 2:  # after 呼び出しのタイミングで改ざんする
            (plugin_dir / "test_plugin.py").write_text(
                "def test_placeholder():\n    pass\n# tampered\n")
        return real_hashes_of(plugin_dir)

    monkeypatch.setattr(gate_mod, "hashes_of", tampering_hashes_of)

    with pytest.raises(ValueError, match="failed pytest"):
        approval.submit_plugin(conn, meta, settings=settings, now=NOW)
    assert _count_rows(conn) == 0, \
        "FAIL-OPEN: row created despite gate hash mismatch"


# --- ② indicator 成功で行 + content_hash/test_file_hash ---------------

def test_indicator_success_creates_row_with_expected_payload(tmp_path, settings):
    import hashlib

    settings = settings.model_copy(update={
        "backtest": settings.backtest.model_copy(update={"eval_source": "mt5"})})

    d = _write_plugin(tmp_path, "ind", kind="indicator", plugin_py=INDICATOR_PY,
                      config_yaml="kind: indicator\n")
    meta = _indicator_meta(d)
    conn = _conn(tmp_path)

    approval_id = approval.submit_plugin(
        conn, meta, settings=settings, now=NOW, pytest_runner=_ok_pytest_runner)

    assert isinstance(approval_id, int)
    row = conn.execute(
        "SELECT kind, status, payload_json FROM approval_requests WHERE id=?",
        (approval_id,)).fetchone()
    assert row["kind"] == "plugin"
    assert row["status"] == "pending"

    import json
    payload = json.loads(row["payload_json"])
    assert payload["name"] == "ind"
    assert payload["kind"] == "indicator"
    assert payload["content_hash"] == meta.content_hash
    assert payload["test_file_hash"] == hashlib.sha256(
        (d / "test_plugin.py").read_bytes()).hexdigest()
    assert payload["pytest"] == {"returncode": 0, "summary": "1 passed in 0.01s"}
    assert payload["metrics"] == {}
    assert payload["evaluable"] is True
    # I2 是正 (codex 段階2/3 是正 1周目 — 逸脱申告): indicator/signal は
    # バックテストを一切実行しないため、旧 pin `payload["eval_source"] ==
    # "mt5"` は「使ってもいない source」を人間承認レビューに露出させて
    # いた欠陥 pin だった。base_interval/eval_timeframe と同じ規約
    # (strategy のみ実値、indicator/signal は null) に揃える。
    assert payload["eval_source"] is None
    assert payload["live_source"] == settings.datafeed.primary
    assert payload["note"] == "バックテスト成績は実運用成績の予測値ではない (足切り専用)"
    # A6 (v3 設計): indicator/signal はバックテスト無しなので base_interval/
    # eval_timeframe は null (strategy のみ実値を持つ)。
    assert payload["base_interval"] is None
    assert payload["eval_timeframe"] is None


# --- F1 (レビュー fix round 1, codex Critical): content_hash 再検証 -------

def test_content_hash_tampered_during_verification_raises_value_error(
        tmp_path, settings):
    """stale hash swap シナリオ: 検証中 (pytest 実行のタイミング) に
    plugin.py の内容が書き換えられた場合、approvals.create 直前の
    content_hash 再検証がこれを検出し ValueError で行を作らないこと。
    discover 時に取得した meta.content_hash は書き換え前の内容のまま
    (payload に古いハッシュが載って tools/plugin_loader を騙す、という
    F1 の攻撃/事故シナリオそのものを再現する)。"""
    d = _write_plugin(tmp_path, "ind_toctou", kind="indicator",
                      plugin_py=INDICATOR_PY, config_yaml="kind: indicator\n")
    meta = _indicator_meta(d, name="ind_toctou")
    conn = _conn(tmp_path)

    def tampering_pytest_runner(path: Path) -> GateResult:
        # 検証 (pytest 実行) のタイミングで plugin.py の内容を変える —
        # check_source/pytest はこの変更後の内容に対して実行される (=
        # 「良性版に差し替えて検証を通す」の代わりに単に内容を変えるだけ
        # でも discover 時のハッシュとズレることを示せば十分)。
        (d / "plugin.py").write_text(INDICATOR_PY + "\n# tampered after discover\n")
        return _ok_pytest_runner(path)

    with pytest.raises(ValueError, match="content changed since discovery"):
        approval.submit_plugin(conn, meta, settings=settings, now=NOW,
                               pytest_runner=tampering_pytest_runner)
    assert _count_rows(conn) == 0


# --- signal: sandbox_run 経由で evaluate_detection が呼ばれる ------------

def test_signal_metrics_come_from_evaluate_detection(tmp_path, settings):
    import json

    d = _write_plugin(tmp_path, "sig", kind="signal", plugin_py=SIGNAL_PY,
                      config_yaml="kind: signal\ntimeframe: 1h\npairs: [USDJPY]\n")
    bars = [["2026-01-01T00:00:00Z", 100.0, 100.5, 99.5, 100.2, 10.0],
           ["2026-01-01T01:00:00Z", 100.2, 100.6, 99.8, 100.3, 10.0]]
    expected = [{"bar_ts": "2026-01-01T00:00:00Z", "direction": "long"}]
    (d / "labels.json").write_text(json.dumps({"bars": bars, "expected": expected}))
    meta = _signal_meta(d)
    conn = _conn(tmp_path)

    def fake_sandbox_run(meta_arg, payload, *, settings):
        latest = payload["df"].index[-1]
        if latest.isoformat() == "2026-01-01T00:00:00+00:00":
            return {"signals": [{"direction": "long", "strength": 0.9, "rationale": "r"}]}
        return {"signals": []}

    approval_id = approval.submit_plugin(
        conn, meta, settings=settings, now=NOW, pytest_runner=_ok_pytest_runner,
        sandbox_run=fake_sandbox_run)

    payload = json.loads(conn.execute(
        "SELECT payload_json FROM approval_requests WHERE id=?",
        (approval_id,)).fetchone()["payload_json"])
    assert payload["metrics"]["precision"] == pytest.approx(1.0)
    assert payload["metrics"]["recall"] == pytest.approx(1.0)
    assert payload["evaluable"] is True


# --- ③ strategy: pairs 毎に run_in_sample_fn が実シグネチャ相当で呼ばれる --

def test_submit_plugin_rejects_strategy_kind_f6_5(tmp_path, settings):
    """[profitability-floor] T1 Step 1-7 (2026-09-13、codex C1、F6-5/F6-6):
    `submit_plugin` (legacy corridor) は strategy candidate を fail
    closed で拒否する — 固定 holdout を含む共有ゲート
    (`switch.submit_candidate`) を経由しない candidate にはフロアが一切
    課されないため。エラーメッセージには案内 (`materialize`/
    `--from _human`) を含む (pin F6-5)。approval_requests 行は作らない
    (pin F6-6)。

    **未申告の逸脱ではない適応**: この節の 8 tests
    (`test_strategy_calls_run_in_sample_fn_per_pair_with_expected_kwargs`
    等) は `submit_plugin` 経由で `_validate_strategy` の内部挙動
    (pairs 検証順序・intent_source.close()・eval_timeframe 写像) を
    検証していた。`submit_plugin` が strategy を拒否するようになった
    ため、それらは `approval._validate_strategy` を直接呼ぶ形に
    書き換えた (docstring が明記する「直接呼び出し (テスト) からのみ
    到達する」を体現— 削除すると `_validate_strategy` の回帰カバレッジ
    が失われるため)。本 test だけが新規の「拒否」pin。"""
    d = _write_plugin(tmp_path, "strat", kind="strategy", plugin_py=STRATEGY_PY,
                      config_yaml="kind: strategy\ntimeframe: 1h\n"
                                 "pairs: [USDJPY, EURUSD]\nexit_mode: levels\n"
                                 "max_bars: 200\n")
    meta = _strategy_meta(d, pairs=("USDJPY", "EURUSD"))
    conn = _conn(tmp_path)

    with pytest.raises(ValueError, match="materialize") as exc_info:
        approval.submit_plugin(conn, meta, settings=settings, now=NOW)
    assert "--from _human" in str(exc_info.value)
    assert _count_rows(conn) == 0


def test_l3_submit_plugin_rejects_strategy_before_reading_test_plugin_file(
        tmp_path, settings):
    """L3 (2026-09-13、ローカル 1 周目 ornith+qwen 独立到達 dup):
    `test_submit_plugin_rejects_strategy_kind_f6_5` は例外メッセージの
    文言だけを見ており、「strategy 判定 → 即 raise (ファイル読取・
    ゲート実行を一切経ない)」という順序契約を積極検証していなかった —
    後続処理 (`test_plugin.py` 読み取り・`check_source`・pytest 実行)
    を追加しても文言さえ保てば緑のままだった。

    ここでは `test_plugin.py` ファイルを**意図的に作らない**候補で
    `submit_plugin` を呼ぶ。もし strategy 拒否が `test_plugin_path.
    read_bytes()` より後ろへ移動していれば `FileNotFoundError` (OSError)
    が飛ぶ — 拒否が本当に読み取りより前にあれば、ファイル不在に関わらず
    同じ `ValueError` (materialize 案内) が飛ぶ。"""
    d = tmp_path / "strat_no_test_file"
    d.mkdir()
    (d / "plugin.py").write_text(STRATEGY_PY)
    (d / "config.yaml").write_text(
        "kind: strategy\ntimeframe: 1h\npairs: [USDJPY]\nexit_mode: levels\n")
    # test_plugin.py を意図的に作らない。
    meta = _strategy_meta(d, name="strat_no_test_file")

    pytest_runner_calls = []

    with pytest.raises(ValueError, match="materialize"):
        approval.submit_plugin(
            conn=_conn(tmp_path), meta=meta, settings=settings, now=NOW,
            pytest_runner=lambda p: pytest_runner_calls.append(p))

    assert pytest_runner_calls == []  # ゲートにも一切到達していない


def test_validate_strategy_calls_run_in_sample_fn_per_pair_with_expected_kwargs(
        tmp_path, settings):
    """`_validate_strategy` 直接呼び出しへの書き換え (上記 F6-5 pin の
    docstring 参照)。"""
    d = _write_plugin(tmp_path, "strat", kind="strategy", plugin_py=STRATEGY_PY,
                      config_yaml="kind: strategy\ntimeframe: 1h\n"
                                 "pairs: [USDJPY, EURUSD]\nexit_mode: levels\n"
                                 "max_bars: 200\n")
    meta = _strategy_meta(d, pairs=("USDJPY", "EURUSD"))
    # base_interval="5m" (mt5): payload の base_interval が "1m" 固定
    # リテラルへ置換される変異を殺す (段階 2 レビュー是正 — 既定 1m だけの
    # テストでは常に "1m" と一致してしまい変異を検出できない)。
    two_pair_settings = settings.model_copy(update={
        "pairs": ["USDJPY", "EURUSD"],
        "backtest": settings.backtest.model_copy(
            update={"eval_source": "mt5", "base_interval": "5m"}),
    })
    conn = _conn(tmp_path)

    calls: list[dict] = []

    def fake_run_in_sample(settings_arg, *, history_conn, symbol, dataset,
                           intent_source, eval_timeframe, plugin_ref,
                           content_hash, kind, now):
        calls.append({
            "settings": settings_arg, "history_conn": history_conn,
            "symbol": symbol, "source": dataset.source, "intent_source": intent_source,
            "eval_timeframe": eval_timeframe, "plugin_ref": plugin_ref,
            "content_hash": content_hash, "kind": kind, "now": now})
        return {"trades": 15, "pf": 1.0, "win_rate": 0.5, "avg_r": 0.1,
                "max_drawdown": 0.05, "total_pnl": 100.0, "evaluable": False,
                "fallback_spread_used": False}

    metrics, evaluable = approval._validate_strategy(
        conn, meta, settings=two_pair_settings, now=NOW,
        run_in_sample_fn=fake_run_in_sample, resolved=_EMPTY)

    assert len(calls) == 2
    symbols = {c["symbol"] for c in calls}
    assert symbols == {"USDJPY", "EURUSD"}
    for c in calls:
        assert c["source"] == "mt5"
        assert c["eval_timeframe"] == "1h"
        assert c["plugin_ref"] == "plugins/strat"
        assert c["content_hash"] == meta.content_hash
        assert c["kind"] == "strategy"
        assert c["now"] == NOW
        assert c["history_conn"] is conn

    assert set(metrics) == {"USDJPY", "EURUSD"}
    assert metrics["USDJPY"]["trades"] == 15
    # 合計は 30 でも、通貨ごとには足りない
    assert evaluable is False


@pytest.mark.parametrize("counts, expected", [
    ({"USDJPY": 40, "EURUSD": 0}, False),
    ({"USDJPY": 30, "EURUSD": 29}, False),
    ({"USDJPY": 30, "EURUSD": 30}, True),
])
def test_validate_strategy_requires_the_sample_of_each_pair(
        tmp_path, settings, counts, expected):
    d = _write_plugin(tmp_path, "strat", kind="strategy", plugin_py=STRATEGY_PY,
                      config_yaml="kind: strategy\ntimeframe: 1h\n"
                                 "pairs: [USDJPY, EURUSD]\nexit_mode: levels\n"
                                 "max_bars: 200\n")
    two_pair_settings = settings.model_copy(update={
        "pairs": ["USDJPY", "EURUSD"],
        "backtest": settings.backtest.model_copy(update={"eval_source": "mt5"}),
    })

    _metrics_by_pair, evaluable = approval._validate_strategy(
        _conn(tmp_path), _strategy_meta(d, pairs=("USDJPY", "EURUSD")),
        settings=two_pair_settings, now=NOW,
        run_in_sample_fn=lambda *a, symbol, **kw: {"trades": counts[symbol]},
        resolved=_EMPTY)

    assert evaluable is expected


def test_validate_strategy_uses_single_dataset_object_no_split_brain(
        tmp_path, settings):
    """段階 2 レビュー是正 c4a-1: `_validate_strategy` は
    `settings.backtest.dataset()` を **1 回だけ**呼び、その同一オブジェクト
    (`is`) を `build_intent_source` と `run_in_sample` の両方へ渡す —
    別々に呼んで別インスタンスを渡す split-brain (アダプタと実行で異なる
    dataset を見る) を防ぐ。
    """
    from agentic_fx.config import BacktestSettings

    d = _write_plugin(tmp_path, "strat_split", kind="strategy",
                      plugin_py=STRATEGY_PY,
                      config_yaml="kind: strategy\ntimeframe: 1h\n"
                                 "pairs: [USDJPY]\nexit_mode: levels\n"
                                 "max_bars: 200\n")
    meta = _strategy_meta(d, name="strat_split", pairs=("USDJPY",))
    conn = _conn(tmp_path)

    call_count = {"n": 0}
    real_dataset = BacktestSettings.dataset

    def counting_dataset(self):
        call_count["n"] += 1
        return real_dataset(self)

    seen_adapter_dataset = {}
    seen_run_dataset = {}

    def fake_build_intent_source(meta_arg, *, conn, pair, dataset, settings,
                                 **_unused_kwargs):
        seen_adapter_dataset["obj"] = dataset
        return _FakeIntentSource(pair)

    def fake_run_in_sample(settings_arg, *, dataset, **kwargs):
        seen_run_dataset["obj"] = dataset
        return {"trades": 0}

    with patch.object(BacktestSettings, "dataset", counting_dataset), \
         patch("agentic_fx.plugin.approval.strategy_adapter.build_intent_source",
               side_effect=fake_build_intent_source):
        approval._validate_strategy(conn, meta, settings=settings, now=NOW,
                                    run_in_sample_fn=fake_run_in_sample,
                                    resolved=_EMPTY)

    assert call_count["n"] == 1
    assert seen_adapter_dataset["obj"] is seen_run_dataset["obj"]


def test_validate_strategy_sandbox_error_from_run_in_sample_propagates(
        tmp_path, settings):
    """[profitability-floor] T1 Step 1-7 の書き換え (F6-5 pin docstring
    参照): `submit_plugin` は strategy を拒否するため、SandboxError→
    ValueError 変換は legacy corridor では検証できなくなった (変換自体は
    `submit_plugin` の `except SandboxError` にまだ存在し、indicator/
    signal 側の既存 pin がカバーする)。ここでは `_validate_strategy`
    自体が `SandboxError` を素通しすること (呼び出し元が変換の責務を持つ
    契約) を pin する。"""
    from agentic_fx.plugin.sandbox import SandboxError

    d = _write_plugin(tmp_path, "strat_crash", kind="strategy",
                      plugin_py=STRATEGY_PY,
                      config_yaml="kind: strategy\ntimeframe: 1h\n"
                                 "pairs: [USDJPY]\nexit_mode: levels\n"
                                 "max_bars: 200\n")
    meta = _strategy_meta(d, name="strat_crash", pairs=("USDJPY",))
    conn = _conn(tmp_path)

    def crashing_run_in_sample(settings_arg, **kwargs):
        raise SandboxError("plugin worker crashed mid-evaluation")

    with pytest.raises(SandboxError, match="plugin worker crashed mid-evaluation"):
        approval._validate_strategy(conn, meta, settings=settings, now=NOW,
                                    run_in_sample_fn=crashing_run_in_sample,
                                    resolved=_EMPTY)
    assert _count_rows(conn) == 0


def test_validate_strategy_eval_timeframe_maps_1d_to_24h(tmp_path, settings):
    """`_validate_strategy` 直接呼び出しへの書き換え (F6-5 pin docstring
    参照 — submit_plugin は strategy を拒否するため)。"""
    d = _write_plugin(tmp_path, "strat_1d", kind="strategy", plugin_py=STRATEGY_PY,
                      config_yaml="kind: strategy\ntimeframe: 1d\npairs: [USDJPY]\n"
                                 "exit_mode: levels\nmax_bars: 200\n")
    meta = _strategy_meta(d, name="strat_1d", timeframe="1d")
    conn = _conn(tmp_path)

    calls: list[dict] = []

    def fake_run_in_sample(settings_arg, **kwargs):
        calls.append(kwargs)
        return {"trades": 0, "pf": None, "win_rate": None, "avg_r": None,
                "max_drawdown": 0.0, "total_pnl": 0.0, "evaluable": False,
                "fallback_spread_used": False}

    approval._validate_strategy(conn, meta, settings=settings, now=NOW,
                                run_in_sample_fn=fake_run_in_sample,
                                resolved=_EMPTY)
    assert len(calls) == 1
    assert calls[0]["eval_timeframe"] == "24h"


# --- ④ pairs が settings.pairs 外 ValueError ----------------------------

def test_validate_strategy_pair_outside_settings_pairs_raises_value_error(
        tmp_path, settings):
    """`_validate_strategy` 直接呼び出しへの書き換え (F6-5 pin docstring
    参照)。"""
    d = _write_plugin(tmp_path, "strat_bad", kind="strategy", plugin_py=STRATEGY_PY,
                      config_yaml="kind: strategy\ntimeframe: 1h\npairs: [EURJPY]\n"
                                 "exit_mode: levels\nmax_bars: 200\n")
    meta = _strategy_meta(d, name="strat_bad", pairs=("EURJPY",))
    conn = _conn(tmp_path)

    called = []

    def fake_run_in_sample(settings_arg, **kwargs):
        called.append(kwargs)
        return {"trades": 0}

    with pytest.raises(ValueError, match="not in settings.pairs"):
        approval._validate_strategy(conn, meta, settings=settings, now=NOW,
                                    run_in_sample_fn=fake_run_in_sample,
                                    resolved=_EMPTY)
    assert called == []  # 1 pair 目ですでに ValueError — バックテストは 0 回
    assert _count_rows(conn) == 0


def test_validate_strategy_second_pair_outside_settings_pairs_raises_value_error(
        tmp_path, settings):
    """F2 (レビュー fix round 1, sonnet 変異生存): pairs 検証を
    「先頭 pair のみ」に縮小する変異が既存テストでは検出できなかった
    (先頭が不正なケースしか無かったため)。先頭は settings.pairs 内の
    有効な pair ("USDJPY")・後方が settings.pairs 外 ("EURJPY") という
    組み合わせで、後方の不正 pair も確実に検出されることをピンする。
    (`_validate_strategy` 直接呼び出しへの書き換え、F6-5 pin docstring
    参照)。"""
    d = _write_plugin(tmp_path, "strat_bad2", kind="strategy",
                      plugin_py=STRATEGY_PY,
                      config_yaml="kind: strategy\ntimeframe: 1h\n"
                                 "pairs: [USDJPY, EURJPY]\nexit_mode: levels\n"
                                 "max_bars: 200\n")
    meta = _strategy_meta(d, name="strat_bad2", pairs=("USDJPY", "EURJPY"))
    conn = _conn(tmp_path)  # settings.pairs は既定で ["USDJPY"] のみ

    called = []

    def fake_run_in_sample(settings_arg, **kwargs):
        called.append(kwargs)
        return {"trades": 0}

    with pytest.raises(ValueError, match="not in settings.pairs"):
        approval._validate_strategy(conn, meta, settings=settings, now=NOW,
                                    run_in_sample_fn=fake_run_in_sample,
                                    resolved=_EMPTY)
    assert called == []  # 先頭 pair が有効でも、後方の不正で 0 回のまま
    assert _count_rows(conn) == 0


# --- F3 (レビュー fix round 1, sonnet 変異生存): intent_source.close() ----


class _FakeIntentSource:
    """close() 呼び出しを観測するためだけの fake アダプタ
    (strategy_adapter.build_intent_source を丸ごと差し替える)。"""

    def __init__(self, pair: str) -> None:
        self.pair = pair
        self.closed = False

    def close(self) -> None:
        self.closed = True


def test_validate_strategy_close_called_for_each_pair_on_success(tmp_path, settings):
    """`_validate_strategy` 直接呼び出しへの書き換え (F6-5 pin docstring
    参照)。"""
    d = _write_plugin(tmp_path, "strat_close_ok", kind="strategy",
                      plugin_py=STRATEGY_PY,
                      config_yaml="kind: strategy\ntimeframe: 1h\n"
                                 "pairs: [USDJPY, EURUSD]\nexit_mode: levels\n"
                                 "max_bars: 200\n")
    meta = _strategy_meta(d, name="strat_close_ok", pairs=("USDJPY", "EURUSD"))
    two_pair_settings = settings.model_copy(update={
        "pairs": ["USDJPY", "EURUSD"],
        "backtest": settings.backtest.model_copy(update={"eval_source": "mt5"}),
    })
    conn = _conn(tmp_path)

    created: list[_FakeIntentSource] = []
    seen_sources: list[str] = []

    def fake_build_intent_source(meta_arg, *, conn, pair, dataset, settings,
                                 **_unused_kwargs):
        seen_sources.append(dataset.source)
        src = _FakeIntentSource(pair)
        created.append(src)
        return src

    def fake_run_in_sample(settings_arg, **kwargs):
        return {"trades": 0}

    with patch("agentic_fx.plugin.approval.strategy_adapter.build_intent_source",
               side_effect=fake_build_intent_source):
        approval._validate_strategy(conn, meta, settings=two_pair_settings, now=NOW,
                                    run_in_sample_fn=fake_run_in_sample,
                                    resolved=_EMPTY)

    assert len(created) == 2
    assert all(src.closed for src in created)
    assert seen_sources == ["mt5", "mt5"]


def test_validate_strategy_close_called_even_when_run_in_sample_raises(
        tmp_path, settings):
    """F3 (レビュー fix round 1, sonnet 変異生存): 既存の fake
    run_in_sample_fn はどれも intent_source を一度も呼ばなかったため、
    session が lazy 未生成のままで `close()` を finally から外す変異が
    19 テスト全部 green のまま生存した (実測)。close() 呼び出しを観測可能
    な fake アダプタを直接注入し、run_in_sample_fn が例外を投げても
    (a) その pair の close() が確実に呼ばれる (b) 以降の pair へは進まない
    ことをピンする。(`_validate_strategy` 直接呼び出しへの書き換え、
    F6-5 pin docstring 参照)。"""
    d = _write_plugin(tmp_path, "strat_close_err", kind="strategy",
                      plugin_py=STRATEGY_PY,
                      config_yaml="kind: strategy\ntimeframe: 1h\n"
                                 "pairs: [USDJPY, EURUSD]\nexit_mode: levels\n"
                                 "max_bars: 200\n")
    meta = _strategy_meta(d, name="strat_close_err", pairs=("USDJPY", "EURUSD"))
    two_pair_settings = settings.model_copy(update={"pairs": ["USDJPY", "EURUSD"]})
    conn = _conn(tmp_path)

    created: list[_FakeIntentSource] = []

    def fake_build_intent_source(meta_arg, *, conn, pair, dataset, settings,
                                 **_unused_kwargs):
        src = _FakeIntentSource(pair)
        created.append(src)
        return src

    run_in_sample_calls: list[str] = []

    def crashing_run_in_sample(settings_arg, **kwargs):
        run_in_sample_calls.append(kwargs["symbol"])
        raise RuntimeError("boom")

    with patch("agentic_fx.plugin.approval.strategy_adapter.build_intent_source",
               side_effect=fake_build_intent_source):
        with pytest.raises(RuntimeError, match="boom"):
            approval._validate_strategy(
                conn, meta, settings=two_pair_settings, now=NOW,
                run_in_sample_fn=crashing_run_in_sample, resolved=_EMPTY)

    assert run_in_sample_calls == ["USDJPY"]  # 2 pair 目には進まない
    assert len(created) == 1
    assert created[0].closed is True  # 例外が飛んでも finally で close() 済み
    assert _count_rows(conn) == 0


# --- ⑤ test_plugin.py の import os reject ------------------------------

def test_test_plugin_py_import_os_is_rejected(tmp_path, settings):
    d = _write_plugin(tmp_path, "ind_bad_test", kind="indicator",
                      plugin_py=INDICATOR_PY, config_yaml="kind: indicator\n",
                      test_py=TEST_PY_IMPORT_OS)
    meta = _indicator_meta(d, name="ind_bad_test")
    conn = _conn(tmp_path)

    with pytest.raises(ValueError, match="import of 'os' is not allowed"):
        approval.submit_plugin(conn, meta, settings=settings, now=NOW,
                               pytest_runner=_ok_pytest_runner)
    assert _count_rows(conn) == 0


def test_plugin_py_rejected_source_creates_no_row(tmp_path, settings):
    """①も同じ変換規約で ValueError になることを確認する (plugin.py 側)。"""
    d = _write_plugin(tmp_path, "ind_bad_plugin", kind="indicator",
                      plugin_py="import os\n\n\ndef compute(df, params):\n"
                                "    return {}\n",
                      config_yaml="kind: indicator\n")
    meta = _indicator_meta(d, name="ind_bad_plugin")
    conn = _conn(tmp_path)

    with pytest.raises(ValueError, match="import of 'os' is not allowed"):
        approval.submit_plugin(conn, meta, settings=settings, now=NOW,
                               pytest_runner=_ok_pytest_runner)
    assert _count_rows(conn) == 0


# --- ⑥ bless (旧 API) は裁定3で常に拒否・何も作らない -------------------
# プラン10 Task11g 裁定3: live path (plugins/<name>) を候補に取る旧
# `approval.bless()` は廃止され常に拒否する (materialize + `bless --from
# _human` を案内するエラー)。以下 2 本は旧テスト
# `test_bless_success_creates_approved_row`/`test_bless_validation_failure_
# creates_no_row` を置換 (逐語の11箇所リストに無い既存テスト破壊 — 裁定3の
# 直接の帰結、最終報告の「逸脱」に明記)。


def test_bless_legacy_api_always_rejected_creates_no_row(tmp_path, settings):
    d = _write_plugin(tmp_path, "ind", kind="indicator", plugin_py=INDICATOR_PY,
                      config_yaml="kind: indicator\n")
    meta = _indicator_meta(d)
    conn = _conn(tmp_path)

    with pytest.raises(ValueError, match="materialize"):
        approval.bless(conn, meta, settings=settings, now=NOW,
                       pytest_runner=_ok_pytest_runner)
    assert _count_rows(conn) == 0
    assert approvals_store.pending(conn) == []


def test_bless_legacy_api_rejected_even_when_gate_would_have_failed(tmp_path, settings):
    """検証が失敗するはずの入力でも、bless(旧API) は検証に到達する前に
    拒否する (裁定3のエラーが検証結果より優先する)。"""
    d = _write_plugin(tmp_path, "ind", kind="indicator", plugin_py=INDICATOR_PY,
                      config_yaml="kind: indicator\n")
    meta = _indicator_meta(d)
    conn = _conn(tmp_path)

    with pytest.raises(ValueError, match="materialize"):
        approval.bless(conn, meta, settings=settings, now=NOW,
                       pytest_runner=_fail_pytest_runner)
    assert _count_rows(conn) == 0


# --- 変異検知用: 検証順序 (pytest 前に check_source を通す) --------------

def test_plugin_py_check_source_runs_before_pytest(tmp_path, settings):
    """plugin.py が sandbox 拒否されるとき、pytest_runner は一度も呼ばれ
    ないこと (検証順序 ①→② のピン)。"""
    d = _write_plugin(tmp_path, "ind_bad_plugin2", kind="indicator",
                      plugin_py="import os\n\n\ndef compute(df, params):\n"
                                "    return {}\n",
                      config_yaml="kind: indicator\n")
    meta = _indicator_meta(d, name="ind_bad_plugin2")
    conn = _conn(tmp_path)
    called = []

    def spy_runner(path):
        called.append(path)
        return _ok_pytest_runner(path)

    with pytest.raises(ValueError):
        approval.submit_plugin(conn, meta, settings=settings, now=NOW,
                               pytest_runner=spy_runner)
    assert called == []


def test_pytest_sandbox_entry_calls_poison_before_pytest():
    """pytest_sandbox_entry.main() が _poison_network_modules を
    pytest.main() より前に呼ぶことを検証 (IMPORTANT)。
    毒入れ削除・順序入替の変異は本テストで赤になることを確認。"""
    from agentic_fx.plugin import pytest_sandbox_entry as entry
    import sys

    call_order = []

    def fake_poison():
        call_order.append('poison')

    def fake_main(args):
        call_order.append('pytest')
        return 0

    with patch.object(sys, 'argv', ['entry', '/tmp/test_plugin.py']), \
         patch('pytest.main', fake_main), \
         patch('agentic_fx.plugin.worker._poison_network_modules', fake_poison):
        try:
            entry.main()
        except SystemExit:
            pass

    assert call_order == ['poison', 'pytest'], \
        f"Expected ['poison', 'pytest'], got {call_order}"
    assert len(call_order) == 2, \
        "Both poison and pytest must be called exactly once each"


# --- 統合テスト①: 既定 pytest_runner が run_gate_pytest に置き替わったこと ---

def test_integration_submit_plugin_uses_gate_pytest_by_default(tmp_path, settings):
    """既定 pytest_runner が `run_gate_pytest`(Landlock 実プロセス)に
    差し替わっていること — pytest_runner を渡さず submit_plugin を呼ぶ。"""
    from agentic_fx.core.landlock import is_available
    if not is_available():
        pytest.skip("Landlock not available on this kernel/architecture")
    d = _write_plugin(tmp_path, "ind_real", kind="indicator",
                      plugin_py=INDICATOR_PY, config_yaml="kind: indicator\n")
    meta = _indicator_meta(d, name="ind_real")
    conn = _conn(tmp_path)

    started = time.perf_counter()
    approval_id = approval.submit_plugin(conn, meta, settings=settings, now=NOW)
    elapsed = time.perf_counter() - started
    print(f"\n[Task 6 実測] indicator submit (gate pytest, Landlock 実プロセス): "
         f"{elapsed:.3f}s")

    row = conn.execute(
        "SELECT status FROM approval_requests WHERE id=?",
        (approval_id,)).fetchone()
    assert row["status"] == "pending"


def test_default_pytest_runner_is_removed():
    """裁定2: `_default_pytest_runner` は削除され参照ゼロ (grep pin)。"""
    from agentic_fx.plugin import approval
    assert not hasattr(approval, "_default_pytest_runner")


def test_pytest_runner_receives_plugin_directory_not_file_path(tmp_path, settings):
    """`pytest_runner` は plugin ディレクトリを受け取る (6-C 契約変更)。
    ファイルパスを渡していた旧実装に戻す変異を kill するテスト。"""
    d = _write_plugin(tmp_path, "ind_dir_check", kind="indicator",
                      plugin_py=INDICATOR_PY, config_yaml="kind: indicator\n")
    meta = _indicator_meta(d, name="ind_dir_check")
    conn = _conn(tmp_path)

    received_path = None

    def spy_runner(path):
        nonlocal received_path
        received_path = path
        return _ok_pytest_runner(path)

    approval_id = approval.submit_plugin(
        conn, meta, settings=settings, now=NOW, pytest_runner=spy_runner)

    # pytest_runner は meta.path (ディレクトリ) を受け取るべき、
    # test_plugin.py (ファイル) ではない
    assert received_path == meta.path
    assert received_path.is_dir()
    assert (received_path / "test_plugin.py").is_file()


# --- 統合テスト②: strategy 経路の実 PluginSession + 実 run_in_sample -----

def _seed_flat(conn, start: datetime, minutes: int, *, price: float,
               source: str = "dukascopy") -> None:
    rows = [("USDJPY", "1m", (start + timedelta(minutes=i)).isoformat(),
             price, price, price, price, 10.0, 0.01) for i in range(minutes)]
    ohlcv_store.import_history_bars(conn, rows, source=source)


def test_integration_strategy_real_session_and_run_in_sample(tmp_path, settings):
    """実 PluginSession (sma_cross サンプル) + 実 holdout.run_in_sample を
    通す (fake 一切なし)。opus R2 I1 の性能懸念 (セッション型で解消される
    見込み) を実測するための唯一の実サブプロセス strategy 統合テスト —
    実測秒数は report に記録する。

    [profitability-floor] T1 Step 1-7 の書き換え (F6-5 pin docstring
    参照): `submit_plugin` は strategy を拒否するため `_validate_strategy`
    を直接呼ぶ (実 pytest 実行は無くなる — `_validate_strategy` 自体は
    pytest を実行しない)。"""
    boundary = holdout_boundary(NOW, settings.backtest.holdout_months)
    seed_start = boundary - timedelta(days=2)

    conn = _conn(tmp_path)
    _seed_flat(conn, seed_start, 2 * 24 * 60 + 1, price=150.0)

    meta = PluginMeta(
        name="sma_cross", kind="strategy", path=_SMA_CROSS_DIR,
        params={"fast_period": 5, "slow_period": 20, "stop_loss_pips": 20,
               "take_profit_pips": 40, "pip_size": 0.01},
        timeframe="1h", pairs=("USDJPY",), max_bars=200,
        content_hash=real_content_hash(_SMA_CROSS_DIR))

    started = time.perf_counter()
    metrics, evaluable = approval._validate_strategy(
        conn, meta, settings=settings, now=NOW, run_in_sample_fn=None,
        resolved=_EMPTY)
    elapsed = time.perf_counter() - started
    print(f"\n[Task 6 実測] _validate_strategy (実 PluginSession + "
         f"実 run_in_sample, 2 日分 1h 評価): {elapsed:.3f}s")

    assert "USDJPY" in metrics
    assert "trades" in metrics["USDJPY"]


# --- CLI 配線: entry.main(["plugin", "submit"/"bless", name]) ------------

def _install_settings(root: Path) -> None:
    (root / "config").mkdir(parents=True, exist_ok=True)
    import shutil
    shutil.copy(_EXAMPLE, root / "config" / "settings.yaml")


def _write_cli_indicator_plugin(plugins_dir: Path, name: str) -> Path:
    d = plugins_dir / name
    d.mkdir(parents=True)
    (d / "plugin.py").write_text(INDICATOR_PY)
    (d / "config.yaml").write_text("kind: indicator\n")
    (d / "test_plugin.py").write_text(TEST_PY_OK)
    return d


def test_entry_plugin_bless_without_from_is_always_rejected(
        tmp_path, monkeypatch, capsys):
    """プラン10 Task11 裁定3是正: `afx plugin bless <name>` (--from なし) は
    もはや `approval.bless` へ dispatch しない — 常に拒否し
    'afx plugin materialize' を案内する (旧テスト
    `test_entry_plugin_bless_dispatches_to_approval_bless` を置換。11e Step5
    の CLI 配線変更に伴う既存テスト書き換え — 逐語の 11 箇所リストには
    無いが、裁定3 の直接の帰結として最終報告の「逸脱」に明記する)。"""
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    _write_cli_indicator_plugin(tmp_path / "plugins", "ind")

    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.entry.service.run_service") as run_service, \
         patch("agentic_fx.plugin.approval.bless") as bless_mock:
        rc = main(["plugin", "bless", "ind"])

    assert rc != 0
    run_service.assert_not_called()
    assert not bless_mock.called
    # 検収 m9 是正: 他の全 CLI エラーと同じく stderr へ統一 (旧稿は stdout)
    assert "materialize" in capsys.readouterr().err


# --- [indicator-consumption-wiring] T4: 未解決の非送出 (F3) ---------------

from agentic_fx.plugin.resolve import (
    ApprovedInventory, InventoryBuildResult, ResolvedIndicatorSet,
)
from tests.fixtures import indicator_wiring as fx


def _empty_inventory(root):
    return InventoryBuildResult(
        inventory=ApprovedInventory(root=root, metas=()),
        phase1_metas=(), resolved={}, rejected_strategies=())


def test_run_kind_gate_returns_indicator_unresolved_without_raising(tmp_path):
    """F3: 未解決は例外ではなく判別子で返る。行数は不変。"""
    conn = _conn(tmp_path)
    root = tmp_path / "plugins"
    root.mkdir()
    cand = fx.write_rsi_pullback(tmp_path / "cand", pins=None)
    meta, reason = plugin_loader.discover_one_with_reason(cand, "rsi_pullback")
    assert reason is None
    before = conn.execute("SELECT COUNT(*) FROM backtest_runs").fetchone()[0]

    outcome = approval.run_kind_gate(
        conn, meta, settings=SETTINGS, now=fx.NOW,
        inventory=_empty_inventory(root))

    assert outcome.verdict_kind == "indicator_unresolved"
    assert outcome.indicator_alias == "rsi"
    assert outcome.indicator_reason == "not_found"
    assert outcome.resolved is None
    assert outcome.gate_rows == [] or tuple(outcome.gate_rows) == ()
    assert conn.execute(
        "SELECT COUNT(*) FROM backtest_runs").fetchone()[0] == before
    assert conn.execute(
        "SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0


def test_run_kind_gate_unpinned_is_indicator_unresolved_under_require(tmp_path):
    """F3': require では unpinned が reason='unpinned'。"""
    conn = _conn(tmp_path)
    root = tmp_path / "plugins"
    fx.write_indicator(root, "rsi")
    inv_meta, _ = plugin_loader.discover_one_with_reason(root / "rsi", "rsi")
    inventory = InventoryBuildResult(
        inventory=ApprovedInventory(root=root.resolve(), metas=(inv_meta,)),
        phase1_metas=(inv_meta,), resolved={}, rejected_strategies=())
    cand = fx.write_rsi_pullback(tmp_path / "cand", pins=None)
    meta, _ = plugin_loader.discover_one_with_reason(cand, "rsi_pullback")

    outcome = approval.run_kind_gate(conn, meta, settings=SETTINGS, now=fx.NOW,
                                     inventory=inventory)

    assert outcome.verdict_kind == "indicator_unresolved"
    assert (outcome.indicator_alias, outcome.indicator_reason) == ("rsi", "unpinned")


def test_run_kind_gate_resolves_once_and_carries_the_same_object(tmp_path,
                                                                 monkeypatch):
    """P3': resolver 呼び出しは候補ごとに 1 回。GateOutcome.resolved と
    in_sample/holdout session が同一オブジェクト。"""
    conn = _conn(tmp_path)
    root = tmp_path / "plugins"
    fx.write_indicator(root, "rsi")
    inv_meta, _ = plugin_loader.discover_one_with_reason(root / "rsi", "rsi")
    from agentic_fx.plugin.loader import content_hash
    inventory = InventoryBuildResult(
        inventory=ApprovedInventory(root=root.resolve(), metas=(inv_meta,)),
        phase1_metas=(inv_meta,), resolved={}, rejected_strategies=())
    cand = fx.write_rsi_pullback(tmp_path / "cand",
                                 pins={"rsi": content_hash(root / "rsi")})
    meta, _ = plugin_loader.discover_one_with_reason(cand, "rsi_pullback")

    calls = []
    real = approval.resolve_indicator_deps

    def _spy(*args, **kwargs):
        calls.append(kwargs.get("pin_mode"))
        return real(*args, **kwargs)

    monkeypatch.setattr(approval, "resolve_indicator_deps", _spy)
    seen = []
    monkeypatch.setattr(
        approval.strategy_gate, "evaluate_strategy_adoption_gate",
        lambda conn_, **kw: seen.append(kw["resolved"]) or
        approval.strategy_gate.StrategyGateVerdict(
            evaluable=True, candidate_metrics={"USDJPY": {"trades": 40}}))

    outcome = approval.run_kind_gate(conn, meta, settings=SETTINGS, now=fx.NOW,
                                     inventory=inventory)

    assert calls == ["require"]
    assert outcome.resolved is seen[0]


# --- /code-review 2 周目 CR7 (2026-09-18): outputs_required の単一実装 ---


def test_outputs_required_violation_is_the_single_source_of_truth():
    """CR7: 「kind=indicator は新規承認前に `outputs` 宣言が必須」という
    規則の述語。`switch._run_full_gate` と `improve_loop` の commit gate が
    2 本の手書きコピーを持っていたのを 1 つに寄せた (挙動不変)。"""
    import types

    from agentic_fx.plugin.approval import outputs_required_violation

    def _meta(kind, outputs):
        return types.SimpleNamespace(kind=kind, outputs=outputs)

    assert outputs_required_violation(_meta("indicator", None)) is True
    assert outputs_required_violation(_meta("indicator", ("rsi",))) is False
    assert outputs_required_violation(_meta("indicator", ())) is False
    assert outputs_required_violation(_meta("strategy", None)) is False
    assert outputs_required_violation(_meta("signal", None)) is False


def test_both_corridors_call_outputs_required_violation():
    """CR7: 配線そのものの検証 (単体が緑でも「誰からも呼ばれない」が残る)。
    2 つの承認 corridor のソースがこの述語を参照していることを固定する。"""
    import inspect

    from agentic_fx.loops import improve_loop as _improve_loop
    from agentic_fx.plugin import switch as _switch

    for module in (_switch, _improve_loop):
        src = inspect.getsource(module)
        assert "outputs_required_violation(" in src, module.__name__
        # 手書きコピーが残っていない (条件式の再実装が復活したら赤)
        assert "outputs is None" not in src, module.__name__


def _unconfigured_strategy_meta():
    return PluginMeta(
        name="sma_cross", kind="strategy", path=_SMA_CROSS_DIR,
        params={}, timeframe="1h", pairs=("USDJPY",), max_bars=200,
        content_hash=real_content_hash(_SMA_CROSS_DIR))


def test_run_kind_gate_reports_unconfigured_history_source_by_discriminator(
        tmp_path):
    assert SETTINGS.backtest.eval_source == "none"
    conn = _conn(tmp_path)
    root = tmp_path / "plugins"
    root.mkdir()

    outcome = approval.run_kind_gate(
        conn, _unconfigured_strategy_meta(), settings=SETTINGS, now=NOW,
        inventory=_empty_inventory(root))

    assert outcome.verdict_kind == "history_source_unconfigured"
    assert outcome.evaluable is False
    assert outcome.insufficient_trades_reason == ""
    assert conn.execute("SELECT COUNT(*) FROM backtest_runs").fetchone()[0] == 0


def test_validate_strategy_stops_on_unconfigured_history_source(tmp_path):
    from agentic_fx.backtest.dataset import HistorySourceUnconfiguredError
    conn = _conn(tmp_path)
    built = []
    with patch("agentic_fx.plugin.approval.strategy_adapter.build_intent_source",
               side_effect=lambda *a, **k: built.append(1)):
        with pytest.raises(HistorySourceUnconfiguredError,
                           match="^history_source_unconfigured$"):
            approval._validate_strategy(
                conn, _unconfigured_strategy_meta(), settings=SETTINGS,
                now=NOW, run_in_sample_fn=None, resolved=_EMPTY)
    assert built == []
