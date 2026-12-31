"""ImproveLoop — 改善 Mission の三相 (prepare/run/commit)
(設計書 §4、プラン §8.1-6/11/16/23/24/40/42/43)。"""
from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import logging
import itertools
import math
import os
import re
import sqlite3
import stat
import sys
import threading
import time
import uuid
from dataclasses import dataclass, replace as dataclass_replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

import json
import jsonschema
import yaml  # /code-review 2 周目 CR3: `is_relock_transition` の
            # `yaml.YAMLError` ガード用 (noop_gate.py と同じ except 集合)

# F-6 是正 (検収 task12): renameat2(2) の AT_FDCWD / RENAME_NOREPLACE。
# x86_64 Linux の値 (Linux 3.15+ の ABI、glibc 2.28+ が libc wrapper を持つ)。
_AT_FDCWD = -100
_RENAME_NOREPLACE = 1

from agentic_fx._safe_error import one_line_error, safe_error_text, safe_text
from agentic_fx.activity import Category
from agentic_fx.backtest.dataset import (
    HISTORY_SOURCE_UNCONFIGURED_REASON, reference_history_missing_error,
)
from agentic_fx.plugin.design_measurement import EMPTY_DESIGN_JSON, design_json, measure_design
from agentic_fx.store import backtest_runs, strategy_proposals
from agentic_fx.backtest import history_evidence
from agentic_fx.backtest.metrics import (
    REPLAY_RULES, agent_metrics, format_short_pairs,
)
from agentic_fx.backtest.runner import UnsupportedPairError
from agentic_fx.backtest.runner import ReplayAbandoned
from agentic_fx.backtest.excess import MeasureAbandoned
from agentic_fx.backtest import holdout  # precheck 2026-08-22 wave2: 型6#5 —
    # module-level で import する (関数内 import だと monkeypatch.setattr
    # ("agentic_fx.loops.improve_loop.holdout.run_in_sample", ...) が
    # 属性未定義で ImportError になり、足しても sys.modules から取り直す
    # ため効かない)
from agentic_fx.loops.improve_context import (
    mission_template,
    NOT_SUBMITTED_LAST_RESULT, NOT_SUBMITTED_ORIGINS, build_improve_context,
    priority_user_ids,
    approval_pending_last_result, deployed_families, family_tally,
    render_family_attempts)
from agentic_fx.core.improve_repeat import render_oneoff_section
from agentic_fx.backtest import eval_input as eval_inputs
from agentic_fx.datafeed.price_provider import history_symbols
from agentic_fx.core.history_epoch import history_epoch
from agentic_fx.core.rpc_call import RpcSlot
from agentic_fx.tools.registry import (
    FAULT_ARGUMENTS, FAULT_CANDIDATE, FAULT_HARNESS, harness_fault,
)
from agentic_fx.loops.improve_run_context import ImproveRunContext
from agentic_fx.loops import improve_run_summary as run_summary
from agentic_fx.loops import approval_facts
from agentic_fx.loops import improve_quality
from agentic_fx.improve_notice_codes import (
    INDICATOR_LAST_RESULT_CODES, NOTICE_APPROVAL_TX_FAILED, NOTICE_BACKTEST_DATA_UNAVAILABLE,
    NOTICE_COMMIT_CRASHED, NOTICE_DEMOTED_RECOVERED, NOTICE_DUPLICATE_SKIPPED,
    NOTICE_INDICATOR_UNRESOLVED, NOTICE_INTERRUPTED,
    NOTICE_LAUNCH_CRASHED, NOTICE_LOADER_REJECTED,
    NOTICE_MAX_TURNS, NOTICE_OBSERVATION,
    NOTICE_OBSERVATION_NOT_SUBMITTED, NOTICE_SAME_NAME_CONTRACT_CHANGED,
    NOTICE_OUTPUT_INVALID, NOTICE_PREPARE_FAILED,
    NOTICE_REPORT_PUBLISHED, NOTICE_REPORT_WRITE_FAILED,
    NOTICE_RISK_GATE_UNSUPPORTED, NOTICE_RUNNER_FAILED,
    NOTICE_SANDBOX_UNAVAILABLE, NOTICE_SUBMITTED, NOTICE_TIMEOUT,
    NOTICE_TOOL_BUDGET_ABORT, NOTICE_UNPROFITABLE, NOTICE_UNVERIFIED,
    PLUGIN_GATE_CODES, QUALITY_CODES, TRIGGER_MANUAL, TRIGGER_SCHEDULED,
    NoticeCode, notice_for_plugin_gate, notice_for_quality,
    notice_for_unevaluable_kind)
from agentic_fx.loops.improve_rpc_ledger import ImproveRpcLedger
from agentic_fx.runners.base import is_tool_budget_abort
from agentic_fx.loops.summary import IMPROVE_OUTPUT_SCHEMA  # precheck 2026-08-22 wave2: T10-B12
from agentic_fx.plugin import excess_payload
from agentic_fx.plugin.gate_pytest import (
    CandidateReadError, CandidateSnapshotError, check_candidate_snapshot,
    environment_read_error, hashes_of,
    run_gate_pytest,
)
from agentic_fx.plugin import loader as plugin_loader
from agentic_fx.plugin import base_identity
from agentic_fx.plugin import indicator_pipeline
from agentic_fx.plugin.noop_gate import count_self_test_functions, find_noop_copy
from agentic_fx.plugin.resolve import InventoryBuildResult, is_relock_transition
from agentic_fx.plugin.sandbox import (
    SandboxError, allowed_to_conversions, check_source, denied_names,
)
from agentic_fx.plugin.strategy_gate import (
    FLOOR_CONDITION_KINDS,
    ProposalRecorder,
    _check_profitability_floor,
    _eval_timeframe as _strategy_gate_eval_timeframe,
    check_directions,
    declared_directions,
    floor_fail_items,
    evaluate_strategy_adoption_gate,
    floor_rule_text as _strategy_gate_floor_rule_text,
    floor_settings_kv,
    trades_per_eval_bar,
)
from agentic_fx.runners.base import Mission
from agentic_fx.tools.plugin_loader import approved_plugins
from agentic_fx.store import approvals as approvals_store
from agentic_fx.store import backlog as backlog_store
from agentic_fx.store import improve_runs as improve_runs_store
from agentic_fx.store import improve_run_summaries as summaries_store
from agentic_fx.store import improve_waves
from agentic_fx.store import missions as missions_store
from agentic_fx.symbols import readable_symbols
from agentic_fx.tools.improve_rpc_tools import (
    RpcOutcome, RpcPublicError, build_rpc_handlers,
)

if TYPE_CHECKING:
    from agentic_fx.activity import ActivityLog
    from agentic_fx.config import Settings
    from agentic_fx.core.contracts import Clock
    from agentic_fx.core.improve_run_check import RunSelection
    from agentic_fx.runners.worker_runner import WorkerRunner
    from agentic_fx.store.rag import Rag  # precheck 2026-08-22 wave2: T10-B10

_log = logging.getLogger("agentic_fx.improve_loop")

# worker の死因 (SandboxError.code) から agent へ返す公開 error と固定 hint。
# agent に見える面へ出してよいのはこの表の文言だけで、CPU 値・設定値・
# returncode/signal・stderr は含めない。
_SANDBOX_CODE_TO_PUBLIC: dict[str, tuple[str, str]] = {
    "cpu_limit": (
        "worker_cpu_limit",
        "CPU 上限に達しました。評価の呼び出しごとの計算が重いか、評価する足が多く"
        "再生の合計が上限に達しています。依存や計算の削減、より粗い timeframe を試すか、"
        "人間に報告してください"),
    "timeout": (
        "worker_timeout",
        "評価が時間内に完了しません。計算を減らすか、人間に報告してください"),
    "crashed": (
        "worker_crashed",
        "worker が異常終了しました。原因は推測せず、人間に報告してください"),
    "backtest_failed": (
        "backtest_failed",
        "候補を確認して修正してください。繰り返すなら人間に報告してください"),
    "sandbox_unavailable": (
        "worker_sandbox_unavailable",
        "この環境では候補を安全に実行できません。候補の問題ではないので、"
        "候補の修正や再試行はせず、人間に報告してください"),
    "candidate_changed": (
        "candidate_changed_during_backtest",
        "実行中に候補が変わりました。候補の編集を終えてから評価してください"),
}
_SANDBOX_CODE_TO_PUBLIC["plugin_error"] = _SANDBOX_CODE_TO_PUBLIC["backtest_failed"]
_SANDBOX_CODE_TO_PUBLIC["protocol_error"] = _SANDBOX_CODE_TO_PUBLIC["backtest_failed"]

# 公開の語ではなく例外の code から決める。`plugin_error` は公開の語が
# `backtest_failed` でも候補が原因。ここに無い code は原因が分からない
# (既定の code・`crashed`・`protocol_error` は候補でも afx でも起きる)。
# `cpu_limit` は CPU 時間の上限で、1 回の計算が重い場合と、足が多く再生の合計に達した
# 場合がある。どちらも候補の計算量と timeframe で決まる。`timeout` は機械の負荷でも
# 起きるので付けない。
_SANDBOX_CODE_TO_FAULT = {
    "plugin_error": FAULT_CANDIDATE,
    "cpu_limit": FAULT_CANDIDATE,
    "candidate_changed": FAULT_CANDIDATE,
    "sandbox_unavailable": FAULT_HARNESS,
}

# analyze_corr の固定の失敗コードのうち原因が決まるもの。`insufficient_data` は
# 銘柄・窓の選び方と履歴の不足のどちらでも起きる。
_ANALYZE_ARGUMENT_ERRORS = frozenset({"invalid_request", "unknown_symbol"})

# activity の `result` (人間向け) の固定値。protocol_error は plugin_error に寄せる。
_SANDBOX_CODE_TO_RESULT = {
    "cpu_limit": "cpu_limit", "timeout": "timeout", "crashed": "crashed",
    "plugin_error": "plugin_error", "protocol_error": "plugin_error",
    "backtest_failed": "backtest_failed", "sandbox_unavailable": "sandbox_unavailable",
    "candidate_changed": "candidate_changed",
}

# activity に sandbox_reason を足す result と、そのときに許す reason
_SANDBOX_REASON_RESULTS = frozenset({"sandbox_unavailable", "crashed"})


def _sandbox_reason_suffix(outcome: str | None, intent_source: Any,
                           error: BaseException | None = None) -> str:
    """`result=sandbox_unavailable` と SIGSYS による `result=crashed` の行にだけ
    固定 enum の `sandbox_reason` を足す。"""
    if outcome not in _SANDBOX_REASON_RESULTS:
        return ""
    reason = getattr(intent_source, "sandbox_reason", None)
    if reason is None and isinstance(error, SandboxError):
        reason = error.sandbox_reason
    if not isinstance(reason, str):
        return ""
    if outcome == "crashed" and reason != "sigsys_unattributed":
        return ""
    return f" sandbox_reason={reason}"



def accepted_entries(entries):
    """Return ledger entries whose RPC result was accepted successfully."""
    return [e for e in entries if "error" not in e["result_summary"]]


def _is_numeric(value) -> bool:
    """T4 §1 L3: `bool` は `int` の subclass なので明示的に除く。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def best_candidate(rows: list[dict]) -> dict | None:
    """`candidate_archives.list_by_mission` の行から best を 1 件選ぶ
    (ブリーフ「変更点」1)。順序 = `metrics.evaluable` (True 先) →
    `trades` desc → `pf` desc (None/非数値は最下) → `max_drawdown` asc
    (None は最下)。同点は id 昇順で先頭 (決定的)。行 0 件は `None`。"""
    if not rows:
        return None

    def sort_key(row: dict):
        metrics = row.get("metrics") or {}
        evaluable_rank = 0 if metrics.get("evaluable") else 1
        trades = metrics.get("trades")
        trades_rank = -trades if _is_numeric(trades) else float("inf")
        pf = metrics.get("pf")
        pf_rank = -pf if _is_numeric(pf) else float("inf")
        max_drawdown = metrics.get("max_drawdown")
        dd_rank = max_drawdown if _is_numeric(max_drawdown) else float("inf")
        return (evaluable_rank, trades_rank, pf_rank, dd_rank, row["id"])

    return min(rows, key=sort_key)


def _format_metric(value) -> str:
    return f"{value:.3f}" if _is_numeric(value) else "-"


def _best_label(best: dict | None) -> str | None:
    """`best_candidate()` の 1 行から `<name>@<hash8> pf=.. dd=..` を作る。
    `best` が `None` なら `None` (呼び出し側は「best 無し」を意味する)。"""
    if best is None:
        return None
    metrics = best.get("metrics") or {}
    hash8 = str(best.get("artifact_hash", ""))[:8]
    return (f"{best.get('name')}@{hash8} pf={_format_metric(metrics.get('pf'))} "
            f"dd={_format_metric(metrics.get('max_drawdown'))}")


def _release_inputs(ctx: "ImproveRunContext") -> None:
    """回が持つ評価の入力 (準備で写したものと後から写したもの) を閉じる。"""
    ctx.held_input["closed"] = True
    for used in (ctx.eval_input, ctx.held_input.get("input")):
        if used is not None:
            used.release()


class _BacktestReply(dict):
    """公開応答とは別に、同一プロセスのTx-2用元データを保持する。"""

    def __init__(self, reply: dict, save_kwargs: dict) -> None:
        super().__init__(reply)
        self.save_kwargs = save_kwargs


def _backtest_reply_from_save_kwargs(
        save_kwargs: dict, *, submission_blocked: dict | None = None,
        started: bool = True,
        skipped_bars_by_reason: dict | None = None,
        by_direction: dict | None = None,
        vs_unconditional: dict | None = None) -> dict:
    """永続化用 save kwargs を JSON-safe な RPC 応答へ限定投影する。
    期間端点 (`period`) と保存時刻 (`now`) は agent に見せない (遮断 7、
    `improve_rpc_tools._FORBIDDEN_KEYS`) — 台帳用の元データは属性で運ぶ。

    [profitability-floor] T2 Step 2-1 (2026-09-13): `submission_blocked`
    は**agent へ返る公開面にだけ**足す — `save_kwargs` (= 台帳/Tx-2 が
    読む非公開の元データ) には一切混ぜない (`improve_rpc_tools.py:150-154`
    の `save_kwargs` 契約を痩せさせない)。in_sample 段が合格のときは
    キー自体を作らない (`None` を渡さない呼び出し元の既定)。

    [indicator-consumption-wiring] T5b Step 5-4c: `started` は F4 の裏
    (成功応答にも `started` キーを載せる) — 子が解放しない判定を
    キーの有無ではなく値で行えるようにする。

    `skipped_bars_by_reason` は strategy を評価できなかった足の数を固定 reason
    ごとに数えた公開面だけの情報 (日時・値は無い)。0 件ならキー自体を作らない。"""
    reply = {
        "scope": save_kwargs["scope"],
        "pair": save_kwargs["pair"],
        "timeframe": save_kwargs["timeframe"],
        "source": save_kwargs["source"],
        "metrics": agent_metrics(save_kwargs["metrics"]),
        "trial_count": 1,
    }
    if vs_unconditional is not None:
        reply["vs_unconditional"] = vs_unconditional
    if by_direction is not None:
        keys = ("proposals", "trades", "pf", "win_rate", "avg_r", "total_pnl", "evaluable")
        reply["by_direction"] = {side: {key: by_direction[side][key] for key in keys}
                                 for side in ("long", "short")}
    if submission_blocked is not None:
        reply["submission_blocked"] = submission_blocked
    if skipped_bars_by_reason:
        reply["skipped_bars_by_reason"] = dict(skipped_bars_by_reason)
    reply["started"] = started
    return _BacktestReply(reply, save_kwargs)


@dataclass(frozen=True)
class _InspectionVerdict:  # 新規命名
    ok: bool
    reason: str = ""
    risk_gate_unsupported: bool = False
    # A36 裁定 (2026-08-28、束D検収 verified-local-round1.md §7):
    # `out_of_partition` field を撤去した — `commit()` はこの値を一度も
    # 読まなかった (dead field、`grep -n "\.out_of_partition" src/` で
    # `_inspect_output` 内の代入以外にヒット無し)。実質の産物は
    # activity ログ 1 行 (`_inspect_output` 内、下記) のみで、それは
    # 維持する。


@dataclass(frozen=True)
class _SelectionOutcome:  # 新規命名
    won: bool
    backlog_id: int | None
    # [unprofitable-note-hygiene] 設計書 v2.0 §2 (専用列方式への作り直し):
    # `inserted_ids` は撤回。起票時の系譜は INSERT 時点で
    # `improvement_backlog.origin_mission_id` へ直接書く (`commit()` 側で
    # 後から絞り込む必要がなくなった)。


def _cell(value: object) -> str:
    r"""[indicator-consumption-wiring] 段 0 r2 裁定 8 (2026-09-19):
    improve mission prompt の markdown テーブルに差し込む 1 セルを
    無害化する。**行・列の偽造を sink 側で構造的に潰す。**

    背景 (段 0 r2 の裁定 7 で発見): observation artifact の `reason` は
    agent が自由に書くテキストで、`_finalize_observation` が
    `observation:{safe_text(...)}` にして `improvement_backlog.last_result`
    へ保存する。`_safe_error.safe_text` は URL / 秘密パラメータしか
    潰さず**空白を正規化しない**ので、改行を含む `reason` はそのまま
    `_history_table` の 1 行へ差し込まれ、**1 行が 2 行になって
    改善履歴テーブルへ任意の行を偽造できた** (probe 実測)。`|` を
    入れれば同じ行の列を増やせた (6 列 → 8 列、probe 実測)。

    `ActivityLog.write` が `" ".join(summary.split())` で同型の偽造を
    構造的に潰しているのに prompt 側に対応する正規化が無い、という
    非対称だったので、同じ語彙で揃える:

    1. `" ".join(str(value).split())` — 改行・タブ・連続空白を 1 個の
       空白へ (`activity.py:53` / `cli_runner.py:211` /
       `local_runner.py:54` と同じ形)。
    2. `|` → `\|` (markdown のセル内エスケープ)。**文字は消さず**
       読み手には残したまま、列の区切りとしては効かなくする。

    **保存側 (DB の `last_result` / `idea` の値) は変えない**
    (指揮者裁定 8) — 人間向け `backlog` 表示など他の読み手の挙動を
    変えないため。無害化は描画するこの 1 箇所に閉じる。

    全セルに適用する (id・attempts のような数値列は影響を受けないが、
    将来列が増えたときに「自由文の列だけ通し忘れる」形を作らない)。
    """
    return " ".join(str(value).split()).replace("|", "\\|")


def _empty_inventory_result(plugins_root: Path):
    """[indicator-consumption-wiring] T4b: `inventory` が渡されない直接
    テスト呼び出し (conn を持たない経路) 用のフォールバック — 空
    `InventoryBuildResult`。`is_relock_transition` の再ロック例外は
    「現在 inventory」を引けないため常に False になる (安全側)。"""
    from agentic_fx.plugin.resolve import ApprovedInventory, InventoryBuildResult
    inv = ApprovedInventory(root=plugins_root.resolve(), metas=())
    return InventoryBuildResult(inventory=inv, phase1_metas=(), resolved={},
                                rejected_strategies=())


@dataclass(frozen=True)
class _PluginGateVerdict:  # 新規命名
    """plugin gate の判定。`content_hash` / `artifact_hash` は終端に至った
    時点の staging の bytes の hash (最終 artifact)。pytest の実行後に抜ける
    全ての return は、候補自身の self-test が staging を書き換えていても
    最終 bytes を表すよう、return の直前に取り直した値を持つ。取り直せなかった
    ときと、hash を取る前に抜ける snapshot 検査の不合格は None。
    `failure_kind` は不合格の種別 (`noop_copy` か `gate_failed`)。
    `code` は不合格の意味分岐を表す固定語 (通知の分類に使う。文面は含めない)。
    通過のときは None。"""
    passed: bool
    reason: str = ""
    content_hash: str | None = None
    artifact_hash: str | None = None
    failure_kind: str | None = None
    code: str | None = None
    warnings: tuple[str, ...] = ()
    similar_to: tuple[dict[str, str], ...] = ()
    # 親専有レポートにだけ出す補足 (ヒットした token・相手名と列など)。
    report_detail: str = ""
    indicator_report: "indicator_pipeline.IndicatorReport | None" = None

    def __post_init__(self) -> None:
        # 通知側は `code` だけから分類を引く。不合格は固定語を必ず持ち、
        # 通過は持たない。
        if self.passed:
            if self.code is not None:
                raise ValueError("a passing gate verdict carries no code")
        elif self.code not in PLUGIN_GATE_CODES:
            raise ValueError("a failed gate verdict needs a fixed code")


@dataclass(frozen=True)
class _FinalCandidate:
    """候補台帳の最終 artifact の行を作るための材料。staging を消す前に
    親が staging の bytes から作る。"""
    name: str
    content_hash: str
    artifact_hash: str
    pair: str | None
    logic_hash: str | None
    family_key: str | None
    candidate_dir: Path | None
    # indicator の重複・類似の相手 (配備済み名と kind だけ)。族表に残す。
    relation: tuple[dict[str, str], ...] = ()


@dataclass(frozen=True)
class _DuplicateDemotion:
    """質検査 (段 M) が承認依頼のある過去の候補と成績の一致を見つけたときの
    照合先。候補は拒否せず、承認依頼の警告 `duplicate_metrics` と人間専用の
    照合行 (content_hash・pair) に使う。"""
    content_hash: str
    pair: str


@dataclass(frozen=True)
class _QualityVerdict:
    """質検査 (段 L・F・M) の結果。`outcome` が None なら通過で、見つかった
    類似・比較不能は `warnings` (固定語) と `matches` (人間専用の照合先) に載せ、
    承認依頼の payload へ書く。`outcome` を持つのは候補を進められないときだけ。
    その `reason` は固定語彙、`detail` は運用者向けの activity にだけ書く。
    `code` は通知の分類に使う固定語 (`comparison_base_unavailable` ほか)。"""
    outcome: str | None = None
    flags: tuple[str, ...] = ()
    reason: str = ""
    last_result: str | None = None
    detail: str = ""
    code: str | None = None
    warnings: tuple[str, ...] = ()
    matches: tuple[dict[str, str], ...] = ()

    def __post_init__(self) -> None:
        # `code` は降格・拒否の意味を表す固定語 (通知の分類に使う)。
        # 通過のときは持たない。
        if self.outcome is None:
            if self.code is not None:
                raise ValueError("a passing quality verdict carries no code")
        elif self.warnings or self.matches:
            raise ValueError("a quality rejection carries no warnings")
        elif self.code not in QUALITY_CODES:
            raise ValueError("a quality rejection needs a fixed code")


def _artifact_hash_of(plugin_py: bytes, config_yaml: bytes,
                      test_plugin: bytes) -> str:
    h = hashlib.sha256()
    h.update(b"plugin.py\0" + plugin_py + b"\0config.yaml\0" + config_yaml
             + b"\0test_plugin.py\0" + test_plugin)
    return h.hexdigest()


def copy_source_snapshot(metas: list, *, dest_root: Path,
                         plugin_lock: threading.Lock) -> list[str]:
    """稼働中 registry の固定 `PluginMeta.path` (版ディレクトリ実体) から
    承認済み plugin 3 本を読取専用スナップショットへコピーする
    (設計書 §3.4/§4 冒頭、プラン §8.1-11)。**live symlink `plugins/<name>`
    は一切参照しない** — `meta.path` は discover 時点で symlink 解決済みの
    実体パスとして registry が既に保持している (Task 5 の産物)。

    C2 是正 (束D検収, verified-local-round1.md §11 #20): **読み取ったバイト
    列に対して** hash を照合してから書き込む (`read_bytes()` → hash 再計算
    → 一致確認 → その後 `write_bytes()` の順)。以前の docstring は
    「コピー完了後に再計算」と書いていたが実装は逆順 — ただし防御の実効
    (混成版/版切替の検出) は変わらない: 書き込むバイト列は hash を取った
    バイト列そのものなので、`meta.artifact_hash` との不一致は書き込み前に
    確実に検出される。
    """
    dest_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    copied_names: list[str] = []
    with plugin_lock:
        for meta in metas:
            plugin_py = (meta.path / "plugin.py").read_bytes()
            config_yaml = (meta.path / "config.yaml").read_bytes()
            test_plugin = (meta.path / "test_plugin.py").read_bytes()
            recomputed = _artifact_hash_of(plugin_py, config_yaml, test_plugin)
            if recomputed != meta.artifact_hash:
                raise ValueError(
                    f"plugin {meta.name!r}: artifact_hash mismatch after "
                    "copy (expected "
                    f"{meta.artifact_hash}, got {recomputed}) — live version "
                    "may have switched mid-copy or files came from mixed "
                    "versions")
            target = dest_root / meta.name
            target.mkdir(parents=True, exist_ok=True)
            (target / "plugin.py").write_bytes(plugin_py)
            (target / "config.yaml").write_bytes(config_yaml)
            (target / "test_plugin.py").write_bytes(test_plugin)
            copied_names.append(meta.name)
    _chmod_tree_readonly(dest_root)
    return copied_names


def copy_examples_snapshot(examples_root: Path, *, dest_root: Path) -> None:
    """`docs/examples/plugins/*` を `source/_examples/<name>/` へ読取専用
    コピーする (worker は repo の `docs/` を Landlock で読めない — Task 5)。
    """
    dest_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not examples_root.exists():
        return
    for entry in sorted(examples_root.iterdir()):
        if not entry.is_dir():
            continue
        target = dest_root / entry.name
        for fname in ("plugin.py", "config.yaml", "test_plugin.py"):
            src_file = entry / fname
            if src_file.exists():
                target.mkdir(parents=True, exist_ok=True)
                (target / fname).write_bytes(src_file.read_bytes())
    _chmod_tree_readonly(dest_root)


def _chmod_tree_readonly(root: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(root):
        for fname in filenames:
            p = Path(dirpath) / fname
            if p.is_symlink():
                continue
            p.chmod(0o400)
        p = Path(dirpath)
        if p.is_symlink():
            continue
        p.chmod(0o500)


def build_inventory_view(result: "InventoryBuildResult", *, settings=None, conn=None) -> dict:
    """[indicator-consumption-wiring] §2.9(b): 子 worker の tool が読む
    JSON-safe な inventory。**snapshot ディレクトリを列挙しない** —
    phase 2 で落ちた strategy が inventory に混ざらないようにするため、
    最終 admit 済 plugin だけを載せる。遮断 8 との照合: 載るのは
    name / kind / pairs / params / outputs / content_hash のみ
    (成績・期間・段名は一切含まない)。"""
    view = {
        "plugins": [
            {"name": m.name, "kind": m.kind, "pairs": list(m.pairs),
             "params": m.params,
             "outputs": (list(m.outputs) if m.outputs is not None else None),
             "content_hash": m.content_hash}
            for m in result.inventory.metas],
        "pin_broken_strategies": [
            {"name": r.name, "alias": r.alias, "reason": r.reason}
            for r in result.rejected_strategies],
    }
    if settings is not None:
        watches = list(settings.datafeed.watch_symbols)
        readable = readable_symbols(settings)
        dataset = settings.backtest.dataset()
        covered: set[str] = set()
        if conn is not None and not dataset.unconfigured and readable:
            placeholders = ",".join("?" for _ in readable)
            covered = {row[0] for row in conn.execute(
                "SELECT DISTINCT symbol FROM ohlcv_history "
                "WHERE source=? AND interval=? "
                f"AND symbol IN ({placeholders})",
                (dataset.source, dataset.base_interval, *readable))}
        view["watch_symbols"] = watches
        view["reference_symbols"] = readable
        view["history_available"] = {symbol: symbol in covered for symbol in readable}
    return view


# discoveries として受け付ける入力件数の上限。超過分は落として activity に残す。
_MAX_DISCOVERIES_PER_MISSION = 5

# Task 12 Step3: `_prepare_report_if_applicable` が OSError を捕まえて
# その場で Mission を終端させたことを `commit()` に伝えるための sentinel
# (`None` は「report 対象外 (indicator/plugin や risk_gate)」の既存の
# 正常値なので流用できない)。
_REPORT_WRITE_FAILED = object()


class ImprovePrepareFailed(Exception):
    """`prepare()` が Tx-0 の後で失敗した。mission は補償で終端済み
    (`__cause__` に元の例外)。"""

    def __init__(self, mission_id: int,
                 slot_key: "tuple[str, int] | None") -> None:
        super().__init__(f"improve prepare failed mission_id={mission_id}")
        self.mission_id = mission_id
        self.slot_key = slot_key


@dataclass(frozen=True)
class _ObservationChoice:
    """agent の observation を扱う 1 回の判定結果。backlog の `last_result`・
    snapshot に保存する観察文・通知の分類は、同じ結果から同時に決まる。"""
    last_result: str
    observation_text: str | None
    notice: NoticeCode


def _select_observation(artifact: dict) -> _ObservationChoice:
    """reason が `family_redirect:` / `duplicate` で始まるときは agent に理由を
    返さず、`last_result` を中立な固定文言に倒す (観察文も保存しない)。
    文字列の prefix 判定はこの 1 か所だけで行う。"""
    raw_reason = str(artifact.get("reason", ""))
    # 伏せ字で先頭の語が消えることがあるので、判定は元の文字列で行う
    if raw_reason.startswith(("family_redirect:", "duplicate")):
        return _ObservationChoice(
            NOT_SUBMITTED_LAST_RESULT, None, NOTICE_OBSERVATION_NOT_SUBMITTED)
    observation_reason = safe_text(raw_reason)
    return _ObservationChoice(
        f"observation:{observation_reason}", observation_reason,
        NOTICE_OBSERVATION)


_RISK_GATE_UNSUPPORTED_LAST_RESULT = "unsupported_in_plan10:risk_gate"


def _plain_outcome_choice(report_path: "str | None",
                          artifact: dict) -> _ObservationChoice:
    """質検査・resume 回収を経ない通常の終端 (report の公開 / agent の
    observation / 未対応の risk_gate) の分類。observation は selector の
    結果をそのまま返す。上記以外の artifact は、従来どおり未対応の
    risk_gate として観察に倒す (mission は失敗させない)。"""
    if report_path is not None:
        return _ObservationChoice("reported", None, NOTICE_REPORT_PUBLISHED)
    if artifact.get("type") == "observation":
        return _select_observation(artifact)
    return _ObservationChoice(
        _RISK_GATE_UNSUPPORTED_LAST_RESULT, None, NOTICE_RISK_GATE_UNSUPPORTED)


@dataclass(frozen=True)
class _FailedMissionClass:
    """runner が完走しなかった mission の分類。`writes_note` は backlog へ
    system note を残す死因か (timeout / max_turns / tool 予算 abort)。"""
    notice: NoticeCode
    writes_note: bool


def _classify_failed_mission(status: str, reason: str | None, *,
                             stopped: bool = False) -> _FailedMissionClass:
    """優先順位は timeout → max_turns → (failed かつ tool 予算 abort) →
    その他の failed。文面は使わず、閉じた集合の固定語だけを返す。"""
    if stopped:
        # 停止の打ち切りは status によらず先に分ける。時間切れとして申し送らない
        return _FailedMissionClass(NOTICE_INTERRUPTED, False)
    if status == "timeout":
        return _FailedMissionClass(NOTICE_TIMEOUT, True)
    if status == "max_turns":
        return _FailedMissionClass(NOTICE_MAX_TURNS, True)
    if status == "failed" and is_tool_budget_abort(reason):
        return _FailedMissionClass(NOTICE_TOOL_BUDGET_ABORT, True)
    return _FailedMissionClass(NOTICE_RUNNER_FAILED, False)


def _tool_calls_suffix(tool_calls: int | None) -> str:
    """A4 10 回目 #71 観測 B (2026-09-11): registry 経由の tool 呼び出しが
    0 件で終端した improve mission は「agent が自主的に観察を選んだ」
    状態と同じ記録になり区別がつかない。`MissionResult.tool_calls`
    (`WorkerRunner` が improve/非 local backend の終端でだけ埋める) を
    終端 activity 行に ` tool_calls=<N>` として明示する。`None`
    (local backend、または counters 未取得) では何も付けない — 既存の
    local backend 終端 activity の文面を変えない。"""
    if tool_calls is None:
        return ""
    return f" tool_calls={tool_calls}"


@dataclass(frozen=True)
class FloorPairRow:
    """床未達レポートの失敗段の 1 pair 分。数値は表の値そのまま。"""
    pair: str
    trades: int
    pf: float | None
    avg_r: float | None
    evaluable: bool
    conditions: tuple[str, ...] = ()


@dataclass(frozen=True)
class FloorStage:
    stage: str
    pairs: tuple[FloorPairRow, ...]


@dataclass(frozen=True)
class FloorDetail:
    stages: tuple[FloorStage, ...]


_BASELINE_REPORT_SECTION = "Baseline comparison detail"
_INDICATOR_REPORT_SECTION = "Indicator gate detail"
_INDICATOR_REPORT_DETAIL_MAX = 2000
_CONTRACT_VIOLATION_REPORT_DETAIL = (
    "意味が変わる変更 (足または pair 集合の変更) は、新しい名前で提出する。")


def _base_hash_of(verdict) -> str:
    row = verdict.baseline_row or {}
    return row.get("base_content_hash") or ""


_FLOOR_PAIR_RE = re.compile(r"[A-Z0-9_]{3,16}")
_FLOOR_INT_RE = re.compile(r"[0-9]{1,18}")
_FLOOR_FLOAT_RE = re.compile(r"-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_FLOOR_REPORT_NO_APPROVAL = "No approval request was produced by this mission."
_FLOOR_REPORT_DETAIL_HEADING = "## Profitability floor detail"
_FLOOR_STAGES = ("in_sample", "holdout")
_FLOOR_CONDITIONS_HEADER = (
    "| pair | max_drawdown | eval_bars | trades_per_eval_bar | failed_kinds |")
_FLOOR_CONDITIONS_SEPARATOR = "|---|---|---|---|---|"


def _floor_float(cell: str) -> float | None:
    """有限の浮動小数、または `None` (文字列) だけを受ける。"""
    if cell == "None":
        return None
    if _FLOOR_FLOAT_RE.fullmatch(cell) is None:
        raise ValueError("not a finite float")
    value = float(cell)
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError("not a finite float")
    return value


def _floor_row(line: str, keys: tuple[str, ...]) -> tuple[FloorPairRow, bool | None]:
    """表の 1 行。`keys` の末尾が `failed` なら、その列も読んで返す (旧形式は None)。"""
    if not (line.startswith("| ") and line.endswith(" |")):
        raise ValueError("row shape")
    cells = line[2:-2].split(" | ")
    if len(cells) != len(keys) + 1:
        raise ValueError("row width")
    pair = cells[0]
    if _FLOOR_PAIR_RE.fullmatch(pair) is None:
        raise ValueError("pair")
    by_key = dict(zip(keys, cells[1:]))
    trades = by_key["trades"]
    if _FLOOR_INT_RE.fullmatch(trades) is None:
        raise ValueError("trades")
    evaluable = by_key["evaluable"]
    if evaluable not in ("True", "False"):
        raise ValueError("evaluable")
    failed: bool | None = None
    if "failed" in by_key:
        if by_key["failed"] not in ("True", "False"):
            raise ValueError("failed")
        failed = by_key["failed"] == "True"
    return FloorPairRow(
        pair=pair, trades=int(trades), pf=_floor_float(by_key["pf"]),
        avg_r=_floor_float(by_key["avg_r"]), evaluable=evaluable == "True"), failed


def _floor_table(lines: list[str], start: int, stage: str,
                 keys: tuple[str, ...]
                 ) -> tuple[list[tuple[FloorPairRow, bool | None]], int]:
    """`### <stage>` の見出しから表の終わりまでを読む。"""
    i = start
    while i < len(lines) and lines[i] == "":
        i += 1
    if i >= len(lines) or lines[i] != f"### {stage}":
        raise ValueError("table heading")
    i += 1
    while i < len(lines) and lines[i] == "":
        i += 1
    header = "| pair | " + " | ".join(keys) + " |"
    separator = "|---" * (len(keys) + 1) + "|"
    if lines[i:i + 2] != [header, separator]:
        raise ValueError("table columns")
    i += 2
    rows: list[tuple[FloorPairRow, bool | None]] = []
    while i < len(lines) and lines[i].startswith("|"):
        rows.append(_floor_row(lines[i], keys))
        i += 1
    if not rows or len({row.pair for row, _ in rows}) != len(rows):
        raise ValueError("table rows")
    return rows, i


def _parse_floor_report(text: str, mission_id: int) -> FloorDetail:
    lines = text.split("\n")
    while lines and lines[-1] == "":
        lines.pop()
    if not lines or lines[0] != f"# Improve Mission {mission_id} — gate failed":
        raise ValueError("title")
    if lines.count(_FLOOR_REPORT_DETAIL_HEADING) != 1:
        raise ValueError("detail heading")
    at = lines.index(_FLOOR_REPORT_DETAIL_HEADING)
    for line in lines[1:at]:
        if not (line == "" or line.startswith("reason: ")
                or line == _FLOOR_REPORT_NO_APPROVAL):
            raise ValueError("preamble")
    i = at + 1
    while i < len(lines) and lines[i] == "":
        i += 1
    if i + 2 >= len(lines):
        raise ValueError("detail lines")
    stage_line, pairs_line, thresholds_line = lines[i:i + 3]
    if not stage_line.startswith("failed_stage: "):
        raise ValueError("failed_stage")
    stage_names = stage_line[len("failed_stage: "):].split(", ")
    if not stage_names or any(n not in _FLOOR_STAGES for n in stage_names) \
            or len(set(stage_names)) != len(stage_names):
        raise ValueError("failed_stage value")
    if not pairs_line.startswith("failed_pairs: "):
        raise ValueError("failed_pairs")
    failed_pairs = pairs_line[len("failed_pairs: "):].split(", ")
    if (any(_FLOOR_PAIR_RE.fullmatch(p) is None for p in failed_pairs)
            or len(set(failed_pairs)) != len(failed_pairs)):
        raise ValueError("failed_pairs value")
    if not thresholds_line.startswith("thresholds:"):
        raise ValueError("thresholds")
    # `failed` 列の有無は in_sample 表の見出しで決める。無い旧形式は 1 段だけ読む。
    first_header = next((line for line in lines[i + 3:] if line.startswith("| pair |")), "")
    columns = tuple(first_header[2:-2].split(" | "))[1:]
    with_failed = columns[-1:] == ("failed",)
    if (columns[:-1] if with_failed else columns) not in (
            ImproveLoop._FLOOR_REPORT_METRIC_KEYS,
            ImproveLoop._LEGACY_FLOOR_REPORT_METRIC_KEYS):
        raise ValueError("table columns")
    keys = columns
    if not with_failed and len(stage_names) != 1:
        raise ValueError("legacy report with several stages")
    in_sample, i = _floor_table(lines, i + 3, "in_sample", keys)
    tables = {"in_sample": in_sample}
    if "holdout" in stage_names:
        tables["holdout"], i = _floor_table(lines, i, "holdout", keys)
    elif i < len(lines) and lines[i:i + 1] == [""]:
        # in-sample で止まった旧 report は holdout の任意の末尾を読み捨てた。
        # 新形式だけ、その後ろの conditions 節を読む。
        try:
            i = lines.index("### floor_conditions", i)
        except ValueError:
            if with_failed:
                raise ValueError("conditions missing") from None
            i = len(lines)
    while i < len(lines) and lines[i] == "":
        i += 1
    conditions: dict[str, tuple[str, ...]] = {}
    if i < len(lines):
        if lines.count("### floor_conditions") != 1 or lines[i] != "### floor_conditions":
            raise ValueError("conditions heading")
        i += 1
        while i < len(lines) and lines[i] == "":
            i += 1
        if lines[i:i + 2] != [_FLOOR_CONDITIONS_HEADER, _FLOOR_CONDITIONS_SEPARATOR]:
            raise ValueError("conditions columns")
        i += 2
        in_sample_pairs = {row.pair: failed for row, failed in tables["in_sample"]}
        while i < len(lines) and lines[i].startswith("|"):
            line = lines[i]
            if not (line.startswith("| ") and line.endswith(" |")):
                raise ValueError("condition row shape")
            cells = line[2:-2].split(" | ")
            if len(cells) != 5 or cells[0] not in in_sample_pairs or cells[0] in conditions:
                raise ValueError("condition pair")
            for cell in cells[1:4]:
                if cell != "未計測":
                    _floor_float(cell)
            if cells[4] == "-":
                kinds: tuple[str, ...] = ()
            else:
                kinds = tuple(cells[4].split(", "))
                if (not kinds or len(set(kinds)) != len(kinds)
                        or any(kind not in FLOOR_CONDITION_KINDS for kind in kinds)
                        or kinds != tuple(kind for kind in FLOOR_CONDITION_KINDS
                                          if kind in kinds)):
                    raise ValueError("condition kinds")
                if in_sample_pairs[cells[0]] is not True:
                    raise ValueError("condition failed mismatch")
            conditions[cells[0]] = kinds
            i += 1
        if set(conditions) != set(in_sample_pairs):
            raise ValueError("condition pairs")
    elif with_failed:
        raise ValueError("conditions missing")
    stages: list[FloorStage] = []
    seen: set[str] = set()
    for name in (n for n in _FLOOR_STAGES if n in stage_names):
        rows = tables[name]
        if with_failed:
            picked = [row for row, failed in rows if failed]
        else:
            picked = [row for row, _ in rows if row.pair in failed_pairs]
        if not picked:
            raise ValueError("no failed pair in the failed stage")
        seen.update(row.pair for row in picked)
        stages.append(FloorStage(
            stage=name,
            pairs=tuple(FloorPairRow(
                pair=row.pair, trades=row.trades, pf=row.pf, avg_r=row.avg_r,
                evaluable=row.evaluable,
                conditions=conditions.get(row.pair, ()) if name == "in_sample" else ())
                        for row in picked)))
    if stage_names != [s.stage for s in stages]:
        raise ValueError("failed_stage order")
    if with_failed:
        if seen != set(failed_pairs):
            raise ValueError("failed_pairs and failed column disagree")
    elif not set(failed_pairs) <= {row.pair for row, _ in tables[stage_names[0]]}:
        raise ValueError("failed pair missing from the table")
    return FloorDetail(stages=tuple(stages))


def parse_floor_report(text: str, *, mission_id: int) -> FloorDetail | None:
    """床未達レポート本文から、落ちた段ごとの失敗 pair の数値を取り出す純関数。

    形式が 1 つでも崩れていれば全体を捨てて `None` を返す (部分出力しない)。
    `reason:` と `thresholds:` の内容は値として使わない。"""
    if not isinstance(text, str) or type(mission_id) is not int:
        return None
    try:
        return _parse_floor_report(text, mission_id)
    except Exception:  # noqa: BLE001 — 形式不正は理由を持たず None に畳む
        return None


class ImproveLoop:
    # INDEX.md の追記を直列化する (プロセス内、slot スレッド間で共有)。
    _archive_index_lock = threading.Lock()

    # precheck 2026-08-22 wave2: T10-B10 — Rag はここで注入を受ける
    # (`_build_worker_runner` が独自シグネチャで new しない)
    def __init__(self, *, root: Path, settings: "Settings", clock: "Clock",
                 db_write_conn_factory: Callable[[], sqlite3.Connection],
                 db_readonly_conn_factory: Callable[[], sqlite3.Connection],
                 activity: "ActivityLog", rag: "Rag",
                 stop_event: threading.Event | None = None) -> None:
        self._stop_event = stop_event
        self._root = root
        self._settings = settings
        self._clock = clock
        self._db_write_conn_factory = db_write_conn_factory
        self._db_readonly_conn_factory = db_readonly_conn_factory
        self._activity = activity
        self._rag = rag

    # precheck 2026-08-22 wave2: T10-B2/R-D1 — on_ready は
    # `_build_worker_runner` を経由して `WorkerRunner(on_ready=...)` へ渡す。
    # `ImproveSupervisor._launch_slot` (Task 9, on_ready で mark_running を
    # 行う) が指定する。省略時は None (WorkerRunner 既定と同じ、手動
    # one-shot=`submit_manual` は on_ready 不要なので省略する)
    def prepare(self, *, slot_key: tuple[str, int] | None, now: datetime,
               on_ready: Callable[[dict], None] | None = None,
               on_claimed: Callable[[], None] | None = None,
               oneoff_comment: str | None = None,
               on_created: Callable | None = None,
               selection: "RunSelection | None" = None,
               ) -> tuple[Mission, ImproveRunContext, "WorkerRunner"]:
        chosen = self._run_settings(selection).runner.improve
        conn = self._db_write_conn_factory()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                mission_id = missions_store.start(
                    conn, "improve", chosen.backend, chosen.model, now=now, commit=False)
                run_id = improve_runs_store.start(
                    conn, backlog_id=None, mission_id=mission_id, now=now,
                    trigger=(TRIGGER_MANUAL if slot_key is None
                             else TRIGGER_SCHEDULED),
                    commit=False)
                if on_created is not None:
                    # mission と同じ tx で呼ぶ。失敗すれば mission も作られない
                    on_created(conn, mission_id=mission_id)
                if slot_key is not None:
                    period_key, k = slot_key
                    claimed = improve_waves.claim_slot(
                        conn, period_key=period_key, k=k, mission_id=mission_id,
                        now=now, commit=False)
                    if not claimed:
                        raise RuntimeError(
                            f"slot claim failed for {slot_key!r} — "
                            "already claimed by a concurrent process")
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        except BaseException:
            # ACC-B1 是正 (束D検収、verified-local-round1.md §11 #1):
            # Tx-0 *自体*の失敗 (`claim_slot` の CAS 失敗を含む) は
            # rollback 済みでもこの経路のまま prepare() を抜けると、
            # post-Tx0 失敗経路 (下の except BaseException: @227-)
            # の対称 close には到達しない — write conn が漏れる
            # (`probe_leakrate.py` 実測: 1 回につき厳密に 2 fd、retry
            # loop 導入で `_launch_slot` 1 回あたりの露出が 2 倍)。
            # 成功時は下の finally 相当の close 判断 (line ~283) が
            # 別途処理するので、ここでは失敗時のみ close する。
            if getattr(self, "_conn_for_test", None) is None:
                conn.close()
            raise
        # write 接続は commit 相 (10.11 節) の同一接続を使い回す — Tx-0
        # 成功時はここで close しない (呼び出し元が prepare→run→commit
        # を通して所有する。10.9 節で最終形に確定する)

        # I3 是正 (プラン10 束D round1、ユーザー裁定 D②、2026-08-28):
        # Tx-0 は上で durable commit 済み。ここから先 (workspace/context/
        # tools/runner 構築) は try/except を持たなかったため、例外が
        # 起きると Tx-0 で作った mission(running)/run(未終端)/slot(claimed)
        # が dangling のまま残っていた。主害は dangling そのものより
        # `ImproveSupervisor._running_slot_count`
        # (`WHERE status IN ('claimed','running')`) が容量を恒久的に
        # 食い潰すこと — 既定 `improve.parallel=1` では改善ループが
        # 再起動まで完全停止する (`service.py:946` の
        # `capacity=settings.improve.parallel`、`config.py:187` の
        # `default=1`)。`prepare()` 内部で自作の mission/run/slot を
        # 1 tx で終端化してから re-raise する — mission_id/run_id を
        # 知る唯一の点が `prepare()` 内部であるため (`_compensate_tx2_
        # failure`、10.10 節と同型)。
        eval_input = None
        held_input: dict = {}
        try:
            if on_claimed is not None:
                # slot の claim を含む Tx-0 は commit 済み。呼び出し元はここで
                # 週次の開始の排他を放す。
                on_claimed()
            allowed_ids = self._compute_partition_hint(conn, slot_key)
            staging_dir, source_snapshot_dir, inventory_result = \
                self._materialize_workspace(conn, mission_id, allowed_ids)
            # 今回だけの指示がある回は、利用者の課題を先にする規則を外す
            priority_ids = (priority_user_ids(conn, allowed_ids)
                            if oneoff_comment is None else frozenset())
            ledger = ImproveRpcLedger(
                rpc_timeout_sec_by_kind=self._improve_rpc_timeout_sec_by_kind())
            rpc_slot = RpcSlot()
            if not self._settings.backtest.dataset().unconfigured:
                # この回の評価はすべてこの写しを読む
                eval_input = eval_inputs.capture(
                    conn, eval_now=now, settings=self._settings,
                    no_bars_path=history_evidence.no_bars_path(self._root))
            rpc_handlers = self._build_rpc_handlers(
                ledger, staging_dir=staging_dir, inventory=inventory_result,
                rpc_slot=rpc_slot, eval_input=eval_input, held_input=held_input)
            ctx = ImproveRunContext(
                mission_id=mission_id, run_id=run_id, staging_dir=staging_dir,
                source_snapshot_dir=source_snapshot_dir,
                allowed_backlog_ids=allowed_ids, slot_key=slot_key, ledger=ledger,
                rpc_handlers=rpc_handlers,
                rpc_slot=rpc_slot,
                inventory=inventory_result,
                inventory_view=build_inventory_view(
                    inventory_result, settings=self._settings, conn=conn),
                baseline_gate_mode="shadow",
                baseline_replay_wall_clock_max_sec=(
                    self._settings.improve.baseline_replay_wall_clock_max_sec),
                indicator_duplicate_mode="warn",
                priority_user_ids=priority_ids, selection=selection,
                eval_input=eval_input, held_input=held_input)

            # precheck 2026-08-22: T8-B8 追随 -- root= が欠落し戻り値キー
            # `prompt_text` も非実在だった (build_improve_context は
            # improvement_history/current_inventory/backlog/
            # user_policy/references の 5 キーの生データ辞書を返すのみ)。
            # レンダリング (テンプレート .format()) は本メソッドの責務 —
            # 8-I の対応表 (プレースホルダ⇔戻り値キー) に従って組み立てる。
            ctx_data = build_improve_context(
                conn, settings=self._settings, root=self._root,
                allowed_backlog_ids=allowed_ids,
                inventory_view=ctx.inventory_view,
                inventory_metas=list(inventory_result.inventory.metas),
                priority_ids=priority_ids)
            prompt_text = self._render_improve_mission_prompt(
                ctx_data, ctx=ctx, oneoff_comment=oneoff_comment)
            # precheck 2026-08-22 wave2: T10-B12/B17 — tools/output_schema は
            # 10.9 節 Step 12 (`_build_mission_tools`) で完成させる。ここでは
            # その呼び出しに置き換えるだけ (完全実装は 10.9 節参照)
            mission_tools = self._build_mission_tools(
                staging_dir=staging_dir, source_snapshot_dir=source_snapshot_dir,
                ledger=ledger, rpc_handlers=rpc_handlers)
            mission = Mission(prompt=prompt_text, tools=mission_tools,
                              output_schema=IMPROVE_OUTPUT_SCHEMA,
                              max_turns=self._settings.improve.mission_max_turns,
                              timeout_sec=self._settings.improve.mission_timeout_sec)
            # precheck 2026-08-22 wave2: T10-B2/R-D1
            runner = self._build_worker_runner(ctx, on_ready=on_ready)
        except BaseException as exc:
            if eval_input is not None:
                eval_input.release()
            _log.exception(
                "improve prepare failed after Tx-0 for mission_id=%s "
                "slot_key=%r", mission_id, slot_key)
            self._compensate_prepare_failure(
                conn, mission_id=mission_id, run_id=run_id,
                slot_key=slot_key, now=now, notice=NOTICE_PREPARE_FAILED)
            if getattr(self, "_conn_for_test", None) is None:
                conn.close()
            if isinstance(exc, Exception):
                raise ImprovePrepareFailed(mission_id, slot_key) from exc
            raise
        # <!-- precheck 2026-08-24 D-10 是正: 逸脱申告 -->
        # `commit()` (10.11 節) は `_conn_for_test` シームがあれば close
        # しない (テスト共有 conn を守る)。`prepare()` にはこの対称が無く
        # 無条件 close だった — production では factory が呼び出しごとに
        # 新規接続を返すため実害は無いが、テスト用に同一 conn を返す
        # factory (tests/loops/conftest.py) では `prepare()` が返した後に
        # 呼び出し元が同じ `conn` で状態確認できなくなる。commit() と同じ
        # シームで対称化する (プラン L16312-16314 のコメント「ここで
        # close しない」の意図とも整合)。
        if getattr(self, "_conn_for_test", None) is None:
            conn.close()
        return mission, ctx, runner

    def _run_settings(self, selection: "RunSelection | None") -> "Settings":
        """この回の backend・モデル・CLI の設定。違うのは `runner` だけなので、gate や
        資金などは今までどおり `self._settings` から読む。"""
        return self._settings if selection is None else selection.settings

    def _prepare_summary(self, ctx, plan: "run_summary.SummaryPlan"
                         ) -> "run_summary.PreparedSummary":
        """終端 tx の前に、経路ごとの `plan` が許す要約の項目を整える。"""
        return run_summary.prepare(
            getattr(ctx, "summary_material", None) or run_summary.SummaryMaterial(),
            plan, allowed_pairs=self._settings.pairs)

    def _close_summary(self, conn, ctx, prepared: "run_summary.PreparedSummary",
                       *, plan: "run_summary.SummaryPlan",
                       candidate: "_FinalCandidate | None" = None,
                       archive_id: int | None = None
                       ) -> summaries_store.SummaryRecord:
        """終端 tx の中、archive の settle の後に呼ぶ。申し送りを数えて最終の
        直列化をする。申し送りは判定した候補の行が台帳にあるときだけ。"""
        if (plan.handoff and candidate is not None
                and getattr(ctx, "inventory", None) is not None
                and candidate.family_key is not None
                and archive_id is not None and not prepared.failed):
            prepared = run_summary.with_handoff(
                prepared, self._count_handoff(conn, ctx, candidate.family_key))
        return run_summary.serialize(prepared)

    def _record_floor_material(self, ctx, verdict, rows) -> None:
        """gate の判定値から床との差・比較の材料を書く。verdict が成績を
        持たない (評価不能・履歴なし) ときは、候補の計測行だけを参考値にする。
        材料づくりの失敗で commit を止めない。"""
        try:
            material = ctx.summary_material
            if verdict is None:
                material.floor = run_summary.floor_material(
                    self._settings, in_sample=None, holdout=None, rows=rows)
                return
            material.floor = run_summary.floor_material(
                self._settings, in_sample=verdict.candidate_metrics,
                holdout=verdict.holdout_metrics, rows=rows)
            comparison = verdict.comparison
            material.comparison = (
                comparison if isinstance(comparison, dict) else None)
        except Exception:  # noqa: BLE001
            _log.warning("floor material failed for mission_id=%s",
                         ctx.mission_id, exc_info=True)
            self._write_activity_quietly(
                "summary_material_failed",
                f"mission_id={ctx.mission_id} part=floor")

    def _write_activity_quietly(self, event: str, detail: str) -> None:
        """要約の材料が欠けたことを activity に 1 行残す。書けなくても
        終端は止めない。detail は固定の語と id だけにする。"""
        if self._activity is None:
            return
        try:
            self._activity.write(Category.IMPROVE, event, detail)
        except Exception:  # noqa: BLE001
            _log.warning("activity write failed: %s", event, exc_info=True)

    def _count_handoff(self, conn, ctx, family_key: str) -> dict | None:
        """この候補の族が次の mission の族別試行結果でどう見えるかを、
        SAVEPOINT の中で数える。数えられなければ戻して None (欄が無いだけで
        終端は続く)。戻すこと自体の失敗は外へ伝える。"""
        conn.execute("SAVEPOINT summary_handoff")
        try:
            tally = family_tally(
                conn, allowed_pairs=set(self._settings.pairs),
                families=deployed_families(list(ctx.inventory.inventory.metas)),
                family_key=family_key)
        except Exception as exc:
            conn.execute("ROLLBACK TO summary_handoff")
            conn.execute("RELEASE summary_handoff")
            _log.warning("handoff tally failed for mission_id=%s: %s",
                         ctx.mission_id, type(exc).__name__)
            return None
        conn.execute("RELEASE summary_handoff")
        return tally

    def _compensate_prepare_failure(self, conn, *, mission_id, run_id,
                                    slot_key, now, notice: NoticeCode,
                                    tool_calls: int | None = None) -> None:
        """I3 是正 (プラン10 束D round1、ユーザー裁定 D②、2026-08-28):
        Tx-0 commit 後の `prepare()` 例外を、自作の mission/run/(あれば)
        slot に限って 1 tx で終端化する (`_compensate_tx2_failure`、
        10.10 節と同型)。`slot_key=None` (手動 one-shot、`submit_manual`)
        のときは slot が存在しないので `finish_improve_mission
        (slot_key=None, ...)` で mission/run だけ終端化する。"""
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                missions_store.finish_improve_mission(
                    conn, mission_id=mission_id, run_id=run_id,
                    slot_key=slot_key, mission_status="failed",
                    run_result=None, backlog_transition=None, now=now,
                    notice=notice, tool_calls=tool_calls, observation_text=None,
                    summary=summaries_store.EMPTY_SUMMARY, commit=False)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        # C6 裁定 (2026-08-28、束D検収 verified-local-round1.md §7、
        # 現状維持): 内側 tx は `except BaseException:` だが、この外側
        # (補償 tx 自体の失敗を握る経路) は意図的に `except Exception:` —
        # `KeyboardInterrupt`/`SystemExit` (shutdown) はここを通らず、
        # 補償を試みずに呼び出し元 (`prepare()`) へそのまま伝播する。
        # shutdown 時に「元例外の後始末」としての補償 tx を新規に開始
        # するより、即座に終了する方が安全という判断 (mission は
        # 非終端のまま残るが、起動時 reconcile が拾う設計)。
        except Exception:
            _log.exception(
                "compensation itself failed for mission_id=%s — mission "
                "stays in a non-terminal state, will be picked up by "
                "startup reconcile", mission_id)
            # ACC-B3 是正 (束D検収, verified-local-round1.md §11 #14):
            # `activity=None` で構築された `ImproveLoop` では、無条件の
            # `self._activity.write(...)` が `AttributeError` を送出し、
            # 呼び出し元 (`prepare()`) が re-raise しようとしていた元例外
            # (Tx-0 後の実失敗) を置換した上、`conn.close()` も飛ばして
            # いた (fd 漏れが復活する)。本番 (`service.py:967`) は実
            # `ActivityLog` を渡すため到達しない経路だが、テスト/将来の
            # 呼び出し元での既定引数省略に備えてガードする。
            if self._activity is None:
                return
            self._activity.write(
                Category.IMPROVE, "prepare_compensation_failed",
                f"mission_id={mission_id} run_id={run_id}")

    # round2 #5 是正 (2026-08-29): `prepare()` は Tx-0 を完走・close 済みで
    # 呼び出し元 (`ImproveSupervisor._launch_slot`) に mission/run/slot を
    # 渡す。その後 `runner.run(mission)` 自体が例外を投げる窓は I3
    # (`_compensate_prepare_failure`、prepare() 内部の例外) にも I2(b)
    # (pre-ready 失敗を runner が値で返す窓) にも属さない第 4 の窓 —
    # verified-round2.md #5。`_compensate_prepare_failure` と同型の
    # 1 tx 終端を、`_launch_slot` から呼べる形で公開する (新規 write conn
    # を自前で開く — prepare() が close した後の呼び出しのため)。
    def compensate_launch_failure(self, *, ctx: "ImproveRunContext",
                                  now: datetime,
                                  tool_calls: int | None = None) -> None:
        # R5 是正 (2026-08-30): launch failure で DB 行 (mission/run/slot) を
        # 終端化するだけでなく、staging ディレクトリ
        # (`plugins/_staging/<mission_id>/`) も削除する。`_snapshot_src` 配下は
        # `_chmod_tree_readonly` (§4/10.3 節) でディレクトリ 0500・ファイル
        # 0400 の readonly tree になっているため、後段の `sweep_orphans` の
        # `rmtree(ignore_errors=True)` では消えず恒久的に残る (D-15 是正と
        # 同一の欠陥を launch failure 経路が抱えていた)。既存の
        # `_delete_staging` (readonly を書込可に戻してから削除する実装) を
        # 呼ぶ。staging 削除は DB 終端化より先に、例外を握って行う —
        # staging 削除の失敗 (OSError 等) が DB 終端化 (`_compensate_prepare_
        # failure`) を妨げると、mission/run/slot が dangling のまま残る
        # (I3 と同じ主害: `_running_slot_count` が容量を恒久的に食い潰す)。
        _release_inputs(ctx)
        try:
            self._delete_staging(ctx)
        except Exception:
            _log.exception(
                "staging deletion failed during compensate_launch_failure "
                "for mission_id=%s — continuing with DB terminalization",
                ctx.mission_id)
        conn = self._db_write_conn_factory()
        try:
            self._compensate_prepare_failure(
                conn, mission_id=ctx.mission_id, run_id=ctx.run_id,
                slot_key=ctx.slot_key, now=now, notice=NOTICE_LAUNCH_CRASHED,
                tool_calls=tool_calls)
        finally:
            if getattr(self, "_conn_for_test", None) is None:
                conn.close()

    def compensate_commit_failure(
            self, *, ctx: "ImproveRunContext", now: datetime,
            exc: BaseException, slot_terminalize: bool = True,
            tool_calls: int | None = None) -> None:
        """`commit()` 例外後に mission/run/(必要なら slot) を終端する。

        失敗した `commit()` の接続は transaction 状態が不明なため再利用せず、
        新しい write 接続上の `BEGIN IMMEDIATE` で補償する。mission の終端は
        `finish_improve_mission()` の ``WHERE status='running'`` CAS に守られ、
        既に終端済みなら補償は状態を上書きしないため冪等である。
        補償自体の失敗は元の `commit()` 例外を置換しないよう握りつぶす。
        """
        conn = None
        _release_inputs(ctx)
        try:
            ctx.ledger.freeze_if_open(
                drain_timeout_sec=self._settings.improve.accept_drain_sec,
                on_timeout=lambda dropped: self._activity.write(
                    Category.IMPROVE, "ledger_freeze_timeout",
                    f"mission={ctx.mission_id} dropped={dropped}"))
            self._activity.write(
                Category.IMPROVE, "mission_failed",
                f"mission={ctx.mission_id} status=failed "
                f"reason=commit_crashed:{type(exc).__name__}:{str(exc)[:300]}")
            try:
                self._delete_staging(ctx)
            except Exception:
                _log.exception(
                    "staging deletion failed during commit compensation for "
                    "mission_id=%s — continuing with DB terminalization",
                    ctx.mission_id)

            conn = self._db_write_conn_factory()
            state = ctx.ledger.state()
            if state == "DISCARDED":
                return
            prepared = self._prepare_summary(ctx, run_summary.PLAN_COMMIT_CRASH)
            conn.execute("BEGIN IMMEDIATE")
            ledger_ids = [] if state == "PERSISTED" else None
            try:
                mission_row = conn.execute(
                    "SELECT status FROM missions WHERE id=?",
                    (ctx.mission_id,)).fetchone()
                terminal = mission_row is not None and mission_row["status"] != "running"
                if state in ("FROZEN", "PERSIST_FAILED"):
                    already_saved = conn.execute(
                        "SELECT 1 FROM backtest_runs WHERE mission_id=? "
                        "AND mission_outcome='commit_failed' LIMIT 1",
                        (ctx.mission_id,)).fetchone()
                    if not already_saved:
                        ledger_ids = self._persist_ledger_in_tx(
                            conn, ctx=ctx, now=now,
                            mission_outcome="commit_failed")
                    else:
                        ledger_ids = []
                # `missions.recover_interrupted` と同じ selected backlog の
                # 収束。関数自体は全 running mission を対象に別 tx を開始
                # するため再利用せず、この mission の run だけに限定する。
                if not terminal:
                    conn.execute(
                        "UPDATE improvement_backlog SET status='observation', "
                        "last_result='interrupted', updated_at=? WHERE id=("
                        "SELECT backlog_id FROM improvement_runs WHERE id=?"
                        ") AND status='selected'",
                        (now.isoformat(), ctx.run_id))
                    missions_store.finish_improve_mission(
                        conn, mission_id=ctx.mission_id, run_id=ctx.run_id,
                        slot_key=ctx.slot_key if slot_terminalize else None,
                        mission_status="failed", run_result=None, now=now,
                        backlog_transition=None,
                        notice=NOTICE_COMMIT_CRASHED, tool_calls=tool_calls,
                        observation_text=None, output=prepared.output,
                        summary=self._close_summary(
                            conn, ctx, prepared,
                            plan=run_summary.PLAN_COMMIT_CRASH),
                        commit=False)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            if state in ("FROZEN", "PERSIST_FAILED"):
                if ledger_ids is None:
                    if state == "FROZEN":
                        ctx.ledger.mark_persist_failed()
                else:
                    ctx.ledger.mark_persisted()
            self._write_archive_index_safe(
                conn, ctx=ctx, status="commit_failed", now=now)
        except Exception:
            _log.exception(
                "commit failure compensation itself failed for mission_id=%s "
                "— preserving original commit exception", ctx.mission_id)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    _log.exception(
                        "write connection close failed during commit "
                        "compensation for mission_id=%s", ctx.mission_id)

    # precheck 2026-08-22 pass2: RB4 — Step 2a で定義した失敗するテストへの
    # 最小実装。8-I 節「プレースホルダ⇔戻り値キーの対応表 (B8)」の 17 項目
    # をそのまま埋める。self の属性には依存しない (Step 2a のテストが
    # ImproveLoop.__new__ で検証できる理由)。
    def _render_improve_mission_prompt(self, ctx_data: dict, *, ctx,
                                       oneoff_comment: str | None = None) -> str:
        hist = ctx_data["improvement_history"]
        inv = ctx_data["current_inventory"]
        bl = ctx_data["backlog"]
        policy = ctx_data["user_policy"]
        refs = ctx_data["references"]

        def _history_table(rows: list[dict]) -> str:
            if not rows:
                return "(履歴なし)"
            header = ("| id | backlog | idea | result | attempts | "
                      "last_result |\n|---|---|---|---|---|---|\n")
            return header + "\n".join(
                f"| {_cell(r.get('id'))} | {_cell(r.get('backlog_id'))} | "
                f"{_cell(r.get('idea'))} | {_cell(r.get('result'))} | "
                f"{_cell(r.get('attempts'))} | "
                f"{_cell(r.get('last_result'))} |" for r in rows)

        def _backlog_table(items: list[dict], *, notes: bool = False) -> str:
            # `origin` 列は、起票した mission の候補が採用に至らなかった行だけ
            # `not_submitted` を出す (他行は空文字)。理由 (収益性・取引数・
            # 比較不能) の区別は渡さない。移行前に書かれた旧値も同じ語に畳む。
            # 「前回の結果」に渡すのは、投影済みの固定の語だけ。
            if not items:
                return "(バックログなし)"
            extra = "出所" if notes else "前回の申し送り"
            result_heading = "" if notes else "前回の結果 | "
            separator = "|---|---|---|---|---|---|---|" + ("---|" if not notes else "")
            header = (f"| id | idea | status | attempts | assigned | {extra} | "
                      f"{result_heading}origin |\n{separator}\n")

            def _extra(i: dict) -> str:
                if not notes:
                    return i.get("handover", "")
                return ("afx の記録" if i.get("source") == "system"
                        else "自己申告")

            return header + "\n".join(
                f"| {_cell(i.get('id'))} | {_cell(i.get('idea'))} | "
                f"{_cell(i.get('status'))} | {_cell(i.get('attempts'))} | "
                f"{_cell(i.get('assigned', ''))} | {_cell(_extra(i))} | "
                f"{_cell(i.get('last_result') or '') + ' | ' if not notes else ''}"
                f"{_cell('not_submitted' if i.get('origin_outcome') in NOT_SUBMITTED_ORIGINS else '')} |"
                for i in items)

        def _backlog_sections() -> str:
            priority = bl.get("priority", [])
            omitted = bl.get("items_omitted", 0)
            parts = []
            if priority:
                parts.append(
                    "## 先に扱う課題 (利用者の指示)\n\n"
                    "あれば必ずこの中から選ぶ。\n\n" + _backlog_table(priority))
            if bl.get("no_assigned"):
                body = "担当の課題は無い。新しい課題を起こしてよい。"
            elif priority and not bl["items"]:
                body = "(上の節のほかには無し)"
            else:
                body = _backlog_table(bl["items"])
            if omitted:
                body += f"\n\n他 {omitted} 件"
            parts.append(
                "## 選べる課題 (backlog_id を selected に書けます)\n\n"
                "前回の申し送りは agent の自己申告で、確かめた事実ではありません。"
                "\n\n" + body)
            notes = (_backlog_table(bl["notes"], notes=True)
                     if bl["notes"] else "(なし)")
            if bl.get("notes_omitted", 0):
                notes += f"\n\n(他 {bl['notes_omitted']} 件)"
            parts.append(
                "## 過去の記録 (note、選択不可、context として参照)\n\n"
                "証明書の error や時間切れのような障害の記述は、その時点のもので、"
                "恒久の制約ではありません。\n\n" + notes)
            return "\n\n".join(parts)

        # [indicator-consumption-wiring] T5a Step 5-1c (P1'): pin 破れで
        # 配備から外れている strategy の件数・名前を prompt に出す。
        # `ctx` は `synthetic_ctx` / テスト直組みでは `None` もありうる
        # ため `ctx.inventory_view` を防御的に既定 `{}` へ落とす。
        pin_broken = (ctx.inventory_view.get("pin_broken_strategies", [])
                     if ctx is not None else [])
        pin_broken_line = (
            f"pin 破れで配備から外れている strategy: {len(pin_broken)} 本 "
            f"({', '.join(p['name'] for p in pin_broken)})"
            if pin_broken else "pin 破れで配備から外れている strategy: 0 本")

        def _dict_to_line(d: dict) -> str:
            # dict の repr は `{`/`}` を含み、テンプレートの `.format()`
            # 展開結果に生の波括弧が残ってしまう (未展開プレースホルダと
            # 区別できなくなる)。カンマ区切りの key: value 行へ変換する。
            if not d:
                return "(データなし)"
            return ", ".join(f"{k}: {v}" for k, v in d.items())

        render_map = {
            "improvement_history_table": _history_table(hist["recent_runs"]),
            # precheck 2026-08-22 wave2: T10-B4 — improve_context.py:86-92 は
            # list[dict] (name/kind/pairs, name/enabled) を返す。list[str]
            # 前提の `", ".join(list)` は本番で TypeError になるため、
            # 辞書から name を取り出して結合する
            # [indicator-consumption-wiring] T5b Step 5-6c (§2.9(a)):
            # indicator の依存宣言 (`indicators:`) を書くには params/
            # outputs/content_hash を知る必要がある — 名前と kind だけの
            # 旧レンダでは agent が `list_deployed_plugins()` を呼ばない
            # 限り分からなかった。成績・期間・段名は載せない (遮断 8)。
            "approved_plugins": (", ".join(
                f"{p['name']}({p['kind']}) outputs={p.get('outputs')} "
                f"params=[{_dict_to_line(p.get('params') or {})}] "
                f"hash={(p.get('content_hash') or '')[:12]}"
                for p in inv["approved_plugins"])
                or "(なし)"),
            "news_sources": (", ".join(
                f"{s['name']}({'on' if s['enabled'] else 'off'})"
                for s in inv["news_sources"]) or "(なし)"),
            "risk_gate_summary": _dict_to_line(inv["risk_gate"]),
            "pin_broken_strategies": pin_broken_line,
            "family_attempts": render_family_attempts(
                hist["family_attempts"]),
            "backlog_table": _backlog_sections(),
            "min_test_functions": self._settings.improve.gate.min_test_functions,
            "user_policy_tail": policy["tail"],
            "plugin_name_pattern": refs["plugin_name_pattern"],
            "plugin_contract_summary": refs["plugin_contract_summary"],
            "staging_dir": str(ctx.staging_dir),
            "source_snapshot_dir": str(ctx.source_snapshot_dir),
            "sandbox_to_allowed": ", ".join(
                f"`{name}`" for name in allowed_to_conversions()),
            "sandbox_denied_names": ", ".join(
                f"`{name}`" for name in denied_names()),
            "tradable_pairs": ", ".join(self._settings.pairs),
            # [profitability-floor] T2 Step 2-2 (2026-09-13、codex I8):
            # 文言は settings からレンダする (ハードコードすると設定変更後
            # にゲートと説明が食い違う)。
            "profitability_floor_rule": self._floor_rule_text(),
        }
        # 一時指示の節は template の 1 か所だけ。その前後を描画して間に節を挟む
        # (全体を 2 回描画しない)。観測面 (`_last_rendered_prompt`) は節なしの形で、
        # 一時指示の本文を残さない。
        head, _sep, tail = mission_template().partition("{oneoff_comment_section}")
        head_text = head.format(**render_map)
        tail_text = tail.format(**render_map)
        rendered = head_text + render_oneoff_section(oneoff_comment) + tail_text
        # [indicator-consumption-wiring] T5a Step 5-1c: テスト専用の観測面
        # (`tests/loops/test_improve_loop_source_snapshot.py::
        # test_prompt_shows_the_number_of_pin_broken_strategies`)。本番挙動
        # は変わらない。
        self._last_rendered_prompt = head_text + tail_text
        return rendered

    def _floor_rule_text(self) -> str:
        """[profitability-floor] T2 Step 2-2 (2026-09-13、設計書 §6 T2、
        codex I8): 収益性フロアの規律文言を `improve.gate` の実値から
        組み立てる。`.format()` は条件分岐できないため、文そのものを
        ここで組み立ててプレースホルダへ渡す —
        `require_positive_avg_r=False` のときは avg_r の条件を文から
        省く (ハードコードした固定文言にしない)。

        codex 2 周目レビュー CR3/CR1 (2026-09-13): 条件節の組み立て
        自体は共有 helper `strategy_gate.floor_rule_text` に委譲する
        (CLI・`switch._run_full_gate` と同じ実装を通す)。
        `audience="agent"` を渡すため、`require_holdout_evaluable` は
        **この文言に一切現れない** (遮断 8、設計書 §4 のただし書き —
        holdout の閾値・条件を agent に見せない)。"""
        g = self._settings.improve.gate
        condition = _strategy_gate_floor_rule_text(g, audience="agent")
        text = (
            f"**{condition} の候補は提出しても承認申請になりません**。"
            f"`pf >= {g.min_pf}`"
            + (f" かつ `avg_r > 0`" if g.require_positive_avg_r else "")
            + " を満たさない候補は提出しないでください。予算内で満たせなければ"
            "**提出せず** `observation` として、試した仮説を理由に書いてください。")
        return text

    def _compute_partition_hint(self, conn, slot_key) -> frozenset[int] | None:
        # <!-- precheck 2026-08-24 D-10 是正: 逸脱申告 -->
        # プラン L15634-20876 に `_compute_partition_hint` の具体形が無い
        # (grep 4 ヒット全て骨格スタブ/xfail 注記のみ、検収 D-1 参照)。
        # 設計書 §6「注入コンテキスト」/ まとめ表の「wave が parallel=N で
        # N partition を全て担当する」(L24685) から最小実装する:
        # `slot_key=None` (手動 one-shot) は全バックログ担当 = None (印なし、
        # プラン L16077 の既存 pin と一致)。scheduler wave は
        # `improve_wave_slots` の実 slot 数 (= wave の `expected`) を N とし、
        # open|observation な backlog id を `id % N == k` で互いに素な
        # N 分割にする — `list_open` は `select_for_mission` の CAS 対象
        # (open|observation) と同じ集合なので、ヒントと実際に選べる範囲が
        # 一致する。
        if slot_key is None:
            return None
        period_key, k = slot_key
        slots = improve_waves.list_slots(conn, period_key=period_key)
        expected = len(slots)
        if expected <= 0:
            # fail-open (None = 全担当) にしない — 呼び出し元は
            # claim_slot 済みのはずで、対応する wave が無いのは矛盾。
            raise RuntimeError(
                f"_compute_partition_hint: no wave slots for "
                f"period_key={period_key!r} — cannot derive a partition")
        # 0 件でも空の集合のまま始める (None は全担当なので区別する)。課題は改善の
        # 中で生まれるので、止めると最初の 1 件がいつまでも生まれない。
        return frozenset(row["id"] for row in backlog_store.list_open(conn)
                         if row["id"] % expected == k)

    def _materialize_workspace(self, conn, mission_id, allowed_ids):
        # <!-- precheck 2026-08-23 R-D3 -->
        # 裁定 R-D3: 本メソッドの責務は「出所を用意する」ことに縮小された。
        # `staging_dir/_snapshot_src/` へ `copy_source_snapshot`/
        # `copy_examples_snapshot` (10.3 節) を使って plugins/<name> 版実体
        # + `_examples` をコピーし、その `staging_dir/_snapshot_src/` パスを
        # 返す (これが ImproveRunContext.source_snapshot_dir に入る「出所」)。
        # `workdir/source` への配置・実体化は本メソッドの責務ではない —
        # `WorkerRunner.run()` が workdir 作成直後に
        # `shutil.copytree(source_snapshot_dir, workdir/"source")` で行う
        # (Task 1 Step 33 実装時追記)。詳細は 10.3 節参照。
        # D-15 是正 (着手前検証): 設計書 §2.2/§2.3/§4.2-5 の正規形は
        # `<root>/plugins/_staging/<mission_id>/` (worker が rw で書ける
        # 唯一の場所、`switch.py::_CANDIDATE_PATH_RE["staging"]` の regex、
        # 起動時孤児 reconcile (`switch.py:215` の `plugins_root/"_staging"`
        # 走査)、`mission_worker.py:155-159` の dirfd 再検証 (`staging_path.
        # name == mission_id` かつ mode 0700) の 3 者が収束してこの形を
        # 前提にする。旧実装は `<root>/improve-staging-<mission_id>` という
        # 別系統の名前・default mode を使っており、`commit()` が記録する
        # `candidate_path` (`plugins/_staging/<mission_id>/<name>`) と実体
        # パスが一致せず承認時に恒久 `CandidateMissingError` pending になる
        # 上、`mission_worker.py` の名前照合も `"improve-staging-5" != "5"`
        # で必ず fail closed する実バグだった。実 subprocess 経路のテスト
        # (`tests/test_improve_profile_isolation.py`) は `prepare()` を
        # 経由せず自前で正規形の `staging_dir` を組むため、この不一致は
        # これまで一度も実行されたことがなかった。
        staging_dir = self._root / "plugins" / "_staging" / str(mission_id)
        staging_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(staging_dir, 0o700)  # mkdir は umask で masked、exist_ok
                                       # だと既存 dir を re-mode しないため
                                       # 明示 chmod する (mission_worker.py
                                       # の dirfd 再検証が mode 0700 を要求)

        source_snapshot_root = staging_dir / "_snapshot_src"

        # copy_examples_snapshot を先に実行し、その後 copy_source_snapshot を実行する
        # (R-D3 による権限管理: _snapshot_src が 0o500 になる前に _examples も配置)
        # <!-- precheck 2026-08-24 D-10 是正: 逸脱申告 -->
        # 元コードは `self._settings.data_root` を参照していたが
        # `Settings` に `data_root` フィールドは存在しない
        # (`AttributeError`、prepare() が一度も最後まで到達しなかった
        # ため未検出だった)。`service.py:956` の `ImproveLoop(root=root, ...)`
        # と同じ `root` (リポジトリ root) を使う — `docs/examples/plugins`
        # は設計書 §6 の記載どおりリポジトリ直下に存在する。
        examples_root = self._root / "docs" / "examples" / "plugins"
        copy_examples_snapshot(examples_root, dest_root=source_snapshot_root / "_examples")

        # <!-- precheck 2026-08-24 D-10 是正: 逸脱申告 -->
        # R-D3「discover 済みの plugin metas をここでコピーする」の実装。
        # 取得元は `build_improve_context`/`_current_inventory` と同一の
        # `tools.plugin_loader.approved_plugins` (承認済みのみ、二重実装
        # しない)。`conn` は prepare() の Tx-0 完了後 (COMMIT 済み) の
        # 同一接続を再利用する — 新規に readonly factory を開いて close
        # すると、テスト fixture (tests/loops/conftest.py) では
        # write/readonly が同一 conn オブジェクトを指すため、この中で
        # close すると呼び出し元 prepare() が続けて使う conn まで壊れる
        # (D-3 が突き止めた「テスト factory が共有 conn を返すと閉じた
        # 接続を掴む」と同じ罠を作らない)。
        plugins_dir = self._root / "plugins"
        inventory_result = approved_plugins(conn, plugins_dir,
                                            settings=self._settings)
        metas = list(inventory_result.phase1_metas)   # snapshot 材料は第 1 相
        copy_source_snapshot(metas, dest_root=source_snapshot_root,
                            plugin_lock=threading.Lock())

        # [indicator-consumption-wiring] T5a Step 5-1c: `prepare()` が
        # `ImproveRunContext.inventory` / `.inventory_view` の唯一の生成元。
        # ここで一度だけ構築した `inventory_result` を呼び出し元へ返す
        # (第 2 相フィルタ済み — snapshot 材料の第 1 相 `metas` とは別)。
        return staging_dir, source_snapshot_root, inventory_result

    def _write_backtest_cpu(self, outcome: str | None, intent_source: Any, *,
                            mission: str, plugin: str, pair: str,
                            deps: int, scope: str = "in_sample",
                            error: BaseException | None = None) -> None:
        """started 後の backtest ごとに `backtest_cpu` をちょうど 1 行書く。
        評価前の失敗 (履歴なし・pair 未宣言) は worker に触れていないので
        書かない。書き込みの失敗は本来の結果を変えない。"""
        if outcome is None or intent_source is None:
            return
        if outcome in ("backtest_failed", "abandoned") and not getattr(
                intent_source, "evaluation_started", False):
            return

        def _fmt(value: Any) -> str:
            return "null" if value is None else str(value)

        try:
            self._activity.write(
                Category.IMPROVE, "backtest_cpu",
                f"mission={mission} plugin={plugin} scope={scope} "
                f"pair={pair} deps={deps} "
                f"cpu_sec={_fmt(getattr(intent_source, 'cpu_sec', None))} "
                f"cpu_source=parent_wait4 result={outcome} "
                f"returncode={_fmt(getattr(intent_source, 'worker_returncode', None))} "
                f"signal={_fmt(getattr(intent_source, 'worker_signal', None))} "
                f"workers={_fmt(getattr(intent_source, 'workers', None))}"
                f"{_sandbox_reason_suffix(outcome, intent_source, error)}")
        except Exception:
            _log.warning("backtest_cpu activity write failed", exc_info=True)

    def _backtest_cpu_sink(self, *, mission: str, plugin: str, deps: int):
        """commit gate の評価 1 回ごとに `backtest_cpu` を 1 行書く sink。
        gate は失敗を例外で伝播させ、verdict を返さないため、失敗した評価の
        診断は評価の直後にここで書く。書式は run_backtest handler と同じ。"""
        def _sink(scope: str, pair: str, intent_source: Any,
                  error: BaseException | None) -> None:
            if error is None:
                outcome = "ok"
            elif isinstance(error, SandboxError):
                outcome = _SANDBOX_CODE_TO_RESULT.get(error.code, "backtest_failed")
            else:
                outcome = "backtest_failed"
            self._write_backtest_cpu(
                outcome, intent_source, mission=mission, plugin=plugin,
                pair=pair, deps=deps, scope=scope, error=error)
        return _sink

    def _build_rpc_handlers(self, ledger: "ImproveRpcLedger", *,
                            staging_dir: Path,
                            inventory: "InventoryBuildResult | None" = None,
                            rpc_slot: RpcSlot | None = None,
                            eval_input: "eval_inputs.EvalInput | None" = None,
                            held_input: "dict | None" = None,
                            ) -> dict:
        """10.9 Step 11: run_backtest/analyze_corr の親側実装。

        A34 裁定 (2026-08-28、束D検収 verified-local-round1.md §7、
        規約として明文化): 戻り値の `period`/`now` 除去 (遮断7) は**この
        handler の責務ではない** — `tools/improve_rpc_tools.py::
        build_improve_rpc_tooldefs` の `_strip_forbidden` (tooldef 層)
        が担う。`run_backtest_handler`/`analyze_corr_handler` は
        save_kwargs をそのまま返す (`_persist_ledger_rows` が読む契約、
        10.10 節) — ここで剥がすと台帳の記録内容まで痩せてしまう
        (`_strip_forbidden` の docstring 「台帳は痩せない」参照)。
        **この handler をここで返す辞書以外の経路 (tooldef を経由しない
        直接呼び出し) で agent へ晒してはならない** — 遮断7 が抜ける。
        `_build_rpc_handlers` の戻り値は必ず
        `build_improve_rpc_tooldefs(run_backtest_handler=...,
        analyze_corr_handler=...)` を経由させること (設計書 §6 注記)。"""
        from agentic_fx.backtest.analysis import analyze_for_agent, request_error
        from agentic_fx.plugin import loader as plugin_loader
        from agentic_fx.plugin import strategy_adapter
        from agentic_fx.plugin.version_store import (
            artifact_hash_bytes, content_hash_bytes,
        )

        # 後から写した入力も回の持ち主が閉じられるように、呼び出し元の dict に置く
        held = {} if held_input is None else held_input
        held["input"] = eval_input
        held_lock = threading.Lock()
        # この回で最後まで計算した結果。鍵は入力と候補の中身
        computed: dict[str, dict] = {}
        evaluation_numbers = itertools.count(1)

        def fixed_input() -> "eval_inputs.EvalInput":
            # prepare を通らない呼び出しは、最初の評価で 1 度だけ写す
            with held_lock:
                if held.get("closed"):
                    raise eval_inputs.HistorySnapshotError(
                        "the evaluation input is already released")
                if held["input"] is None:
                    source = self._db_readonly_conn_factory()
                    try:
                        held["input"] = eval_inputs.capture(
                            source, eval_now=self._clock.now(),
                            settings=self._settings,
                            no_bars_path=history_evidence.no_bars_path(self._root))
                    finally:
                        source.close()
                return held["input"]

        def run_backtest_handler(args: dict) -> dict:
            # [indicator-consumption-wiring] 段 0 r2 (裁定 5、2026-09-19):
            # `name` はここで `staging_dir / name` に連結される **sink**。
            # 子側 tool (`improve_rpc_tools._safe_join`) が同じ正規形で
            # 検証しているが、CR1 (`switch._plugin_lock`) で学んだとおり
            # **source 側だけの防御は sink を守らない** — 将来 RPC を出す
            # 経路が増えれば素通りする。probe 実測 (段 0 r2): 検証が無いと
            # `name="../victim"` が `_staging/victim` に解決し、
            # `_discover_one` がそのディレクトリを読んだ。join より**前**に
            # 検証する (非 str も来うるので `isinstance` を先に見る —
            # `fullmatch(123)` は TypeError)。
            #
            # 3 周目レビュー指摘 1 (review-r3.md、2026-09-19、Minor):
            # 現行の唯一の呼び出し元は `improve_rpc_tools` のラッパ
            # (`build_rpc_handlers`/`build_improve_rpc_tooldefs` の
            # `run_backtest` closure) で、そこで `_safe_join` が先に同じ
            # 正規形検査をするため、実配線ではこのガードに到達しない。
            # ラッパを経由しない呼び出し元が将来増えた場合の二重防御として
            # 残す。
            # 応答形は `started: False` 側 (§2.9c / F4) — backtest は
            # 始まっていないので、子はこの形で予約を戻す。
            name = args.get("name")
            if not (isinstance(name, str)
                    and plugin_loader._PLUGIN_NAME_RE.fullmatch(name)):
                return {"started": False, "error": "invalid_candidate_name",
                        "fault": FAULT_ARGUMENTS,
                        "hint": "name は [a-z][a-z0-9_]{0,63} の形だけです。"
                                "list_staging で確認してください"}
            # 取引できない pair (`settings.pairs` 外) は executor がすべての
            # open を `not_tradable_symbol` で却下し、backtest は黙って 0 取引に
            # なる。走らせる前に理由つきで返す (未開始なので子が予約を戻す)。
            if args.get("pair") not in self._settings.pairs:
                tradable = ", ".join(self._settings.pairs)
                return {
                    "started": False, "error": "pair_not_tradable",
                    "fault": FAULT_ARGUMENTS,
                    "message": (f"pair {args.get('pair')!r} is not a tradable "
                                "pair, so every open intent would be rejected "
                                "and the backtest would produce no trades"),
                    "hint": (f"Tradable pairs are: {tradable}. Other symbols "
                             "can be used only as references (symbol:) in "
                             "indicators."),
                }
            candidate_dir = staging_dir / args["name"]
            try:
                meta = plugin_loader._discover_one(candidate_dir, args["name"])
            except OSError:
                return {"started": False,
                        "error": "loader_rejected: candidate files are not readable"}
            if meta is None:
                return {"started": False,
                        "error": "loader_rejected: content changed during backtest"}
            if meta.kind != "strategy":
                from agentic_fx.tools.improve_rpc_tools import _RUN_BACKTEST_KIND_HINT
                raise RpcPublicError(
                    f"run_backtest requires a strategy candidate: "
                    f"{args['name']!r}. {_RUN_BACKTEST_KIND_HINT}")
            from agentic_fx.core.plugin_files import read_file_bounded
            try:
                plugin_py = read_file_bounded(candidate_dir / "plugin.py")
                config_yaml = read_file_bounded(candidate_dir / "config.yaml")
                test_plugin = read_file_bounded(candidate_dir / "test_plugin.py")
            except (OSError, ValueError):
                return {"started": False,
                        "error": "loader_rejected: content changed during backtest"}
            if content_hash_bytes(plugin_py, config_yaml) != meta.content_hash:
                return {"started": False,
                        "error": "loader_rejected: content changed during backtest"}
            # [indicator-consumption-wiring] §2.9(c): 解決は**親でしか
            # できない** (`ImproveRunContext.inventory` は親にしかない)。
            # 予約は子で先に起きているので、ここで未解決なら backtest を
            # 走らせずに `started: false` を返し、**子が予約を戻す**。
            # 探索中なので `pin_mode="check"` (pin があれば一致を要求、
            # 無ければ通す)。`available` は inventory の indicator 名だけ
            # (staging・examples は含まない)。
            from agentic_fx.plugin.resolve import (
                IndicatorResolutionError, resolve_indicator_deps,
            )
            # [indicator-consumption-wiring] T5b 逸脱是正: `inventory` は
            # `prepare()` 経由の本番経路では常に非 None だが、
            # `tests/loops/test_improve_loop_rpc_handlers.py` は
            # `_build_rpc_handlers(ledger, staging_dir=...)` を `inventory=`
            # 省略で直接呼ぶ既存テストを多数持つ (T4b の `_run_plugin_gate`
            # と同じ「直接呼び出しテスト用フォールバック」— `_empty_
            # inventory_result` を流用する)。
            inv = (inventory if inventory is not None
                  else _empty_inventory_result(self._root / "plugins"))
            try:
                resolved = resolve_indicator_deps(
                    meta, inv.inventory, settings=self._settings,
                    pin_mode="check")
            except IndicatorResolutionError as exc:
                return {
                    "started": False, "error": "indicator_unresolved",
                    "fault": FAULT_CANDIDATE,
                    "alias": exc.alias, "reason": exc.reason,
                    "available": sorted(
                        m.name for m in inv.inventory.metas
                        if m.kind == "indicator" and m.outputs is not None
                        and m.max_bars <= self._settings.plugin.max_bars_limit),
                }
            # backtest_cpu は started 後の全 outcome で outer finally から
            # ちょうど 1 行書く。成功の書き込み失敗が backtest_failed に
            # 化けないよう、書き込みは本来の結果と切り離す。
            outcome: str | None = None
            intent_source = None
            conn = None
            hit = None
            # この handler を動かしている RPC。待つ側が諦めたら再生を打ち切る
            call = rpc_slot.current() if rpc_slot is not None else None
            stop_kwargs = ({} if call is None
                           else {"should_stop": call.is_abandoned})
            try:
                captured: list[dict] = []
                dataset = self._settings.backtest.dataset()
                if dataset.unconfigured:
                    # 履歴源そのものが未設定: import しても解決しないので
                    # discovery にさせず、利用者の設定事項として固定文面で返す。
                    return {
                        "started": False,
                        "error": HISTORY_SOURCE_UNCONFIGURED_REASON,
                        **harness_fault(
                            retryable=False,
                            next_action="run_backtest を使わずに作業を"
                                        "続けてください"),
                        "hint": ("The history source is not configured, so "
                                 "run_backtest cannot run and importing data "
                                 "does not resolve it. This is a setting for "
                                 "the operator; do not report it as a "
                                 "discovery. Continue without backtest "
                                 "results."),
                    }
                fixed = fixed_input()
                conn = fixed.connect()
                try:
                    holdout.require_reference_history(conn, dataset, resolved)
                except holdout.ReferenceHistoryMissingError as exc:
                    error = reference_history_missing_error(
                        exc.symbol, exc.timeframe, exc.reason)
                    self._activity.write(
                        Category.IMPROVE, "reference_history_missing",
                        f"mission={staging_dir.name} name={args['name']} error={error}")
                    conn.close()
                    # 参照の symbol は依存の解決で検査済みなので、残る原因は
                    # 履歴が取り込まれていないこと
                    return {"started": False, "error": error,
                            **harness_fault(
                                retryable=False,
                                next_action="この参照を使わない候補にするか、"
                                            "backtest なしで作業を続けてください")}
                proposals: list[dict] = []
                direction_metrics: list[dict] = []
                intent_source = ProposalRecorder(
                    strategy_adapter.build_intent_source(
                        meta, conn=conn, pair=args["pair"], dataset=dataset,
                        settings=self._settings, resolved=resolved,
                        **stop_kwargs),
                    pair=args["pair"], sink=proposals)
                key = eval_inputs.cache_key(
                    fixed, eval_inputs.run_inputs(
                        fixed, self._settings, symbol=args["pair"], dataset=dataset,
                        conversion=[s for s in history_symbols(
                            [args["pair"]], self._settings.account_currency)
                            if s != args["pair"]],
                        eval_timeframe=meta.timeframe, now=fixed.eval_now,
                        intent_source=intent_source),
                    content_hash=meta.content_hash, pair=args["pair"],
                    name=args["name"], artifact_hash=artifact_hash_bytes(
                        plugin_py, config_yaml, test_plugin))
                hit = computed.get(key)
                # 台帳に受理されなかった計算は、結果が残っていないので計算し直す
                if hit is not None and not ledger.holds(hit["accepted"]):
                    hit = None
                if hit is not None:
                    intent_source.close()
                    conn.close()
                    captured.append(dict(hit["save_kwargs"]))
                    proposals = list(hit["proposals"])
                    vs_unconditional = hit["vs_unconditional"]
                    if hit["direction_metrics"] is not None:
                        direction_metrics.append(hit["direction_metrics"])
                else:
                    try:
                        holdout.run_in_sample(
                            self._settings, history_conn=conn, symbol=args["pair"],
                            dataset=dataset,
                            intent_source=intent_source,
                            eval_timeframe=meta.timeframe,
                            plugin_ref=f"plugins/_staging/{staging_dir.name}/"
                                       f"{args['name']}",
                            content_hash=meta.content_hash, kind="strategy",
                            now=fixed.eval_now, record_fn=captured.append,
                            direction_metrics_fn=direction_metrics.append,
                            **stop_kwargs)
                        from agentic_fx.plugin.strategy_gate import measure_in_sample_excess
                        vs_unconditional = measure_in_sample_excess(
                            proposals, history_conn=conn, settings=self._settings,
                            dataset=dataset, pair=args["pair"], eval_timeframe=meta.timeframe,
                            eval_now=fixed.eval_now, content_hash=meta.content_hash,
                            **stop_kwargs)
                    finally:
                        # 親観測の診断は close が取り込む。`build_intent_source`
                        # を `close` だけの SimpleNamespace で差し替える既存
                        # テストがあるので、診断は getattr で読む。
                        intent_source.close()
                        conn.close()
                outcome = "ok"
            except (ReplayAbandoned, MeasureAbandoned):
                # 応答は待つ側が捨てる。ここでは記録の分類だけを残す
                outcome = "abandoned"
                return {"error": "backtest_failed"}
            except SandboxError as exc:
                # 公開分類は例外の code だけから決める。例外文字列・stderr・
                # returncode は agent に出さない。
                outcome = _SANDBOX_CODE_TO_RESULT.get(exc.code, "backtest_failed")
                _log.warning("run_backtest_handler sandbox failure for %r "
                             "code=%s", args.get("name"), exc.code)
                public_error, hint = _SANDBOX_CODE_TO_PUBLIC.get(
                    exc.code, _SANDBOX_CODE_TO_PUBLIC["backtest_failed"])
                # started は「plugin のコードが動き得たか」(親が load を送ったか)。
                # 隔離できなかった失敗は候補枠と CPU 観測に数えない (tool error の
                # streak には入る)。worker の作り直しで失敗しても、それまでに
                # 評価していれば枠は戻さない
                started = (exc.code != "sandbox_unavailable"
                           or getattr(intent_source, "eval_count", 0) > 0)
                fault = _SANDBOX_CODE_TO_FAULT.get(exc.code)
                if fault == FAULT_HARNESS:
                    explanation = harness_fault(
                        retryable=False,
                        next_action="候補を直さず、再実行もせず、人間への報告に"
                                    "してください")
                else:
                    explanation = {} if fault is None else {"fault": fault}
                return {"started": started, "error": public_error, "hint": hint,
                        **explanation}
            except ValueError as exc:
                # 文面は例外文を使わず組み立てる (例外文には内部の値が載り得る)
                if isinstance(exc, holdout.ConversionHistoryMissingError):
                    return {
                        "error": "no_history_for_symbol",
                        **harness_fault(
                            retryable=False,
                            next_action="別の取引 pair を使うか、backtest なしで"
                                        "作業を続けてください"),
                        "message": (f"{args['pair']} cannot be replayed: not enough "
                                    f"{dataset.base_interval} history for "
                                    f"{exc.symbol}, which converts it to the account "
                                    "currency"),
                        "hint": ("This is a data setup matter for the operator; "
                                 "do not report it as a discovery."),
                    }
                if isinstance(exc, holdout.NoHistoryError):
                    # settings.pairs (設定 pair) を「available」と言っては
                    # いけない — pair_rules に居てもデータが無い pair が
                    # あり得る (m47 の EURUSD がまさにそれで、モデルを
                    # 死路に再誘導する)。実際に 1m 履歴が存在する symbol
                    # を DB から出す。
                    symbols: list[str] = []
                    try:
                        hist_conn = fixed_input().connect()
                        try:
                            symbols = sorted(
                                row[0] for row in hist_conn.execute(
                                    "SELECT DISTINCT symbol FROM ohlcv_history"
                                    " WHERE interval=? AND source=?",
                                    (dataset.base_interval, dataset.source)))
                        finally:
                            hist_conn.close()
                    except Exception:
                        pass  # hint 構築の失敗で error 応答自体を壊さない
                    if symbols:
                        hint = (f"No {dataset.base_interval} history for {args['pair']}. Pairs "
                                "with local backtest history: "
                                f"{', '.join(symbols)}.")
                    else:
                        hint = (f"No {dataset.base_interval} history for {args['pair']}, and no "
                                "pair has local backtest history yet — "
                                "run_backtest cannot succeed until history "
                                "data is imported. Do not retry other pairs. "
                                "This is a data setup matter for the operator; "
                                "do not report it as a discovery.")
                    return {
                        "error": "no_history_for_symbol",
                        **harness_fault(
                            retryable=False,
                            next_action="hint に従って履歴のある pair を使うか、"
                                        "backtest なしで作業を続けてください"),
                        "message": (f"no {dataset.base_interval} history for "
                                    f"{args['pair']}"),
                        "hint": hint,
                    }
                if isinstance(exc, UnsupportedPairError):
                    # 最初の判断の前に失敗するので、plugin は 1 度も動いていない
                    return {
                        "started": False, "error": "pair_not_replayable",
                        **harness_fault(
                            retryable=False,
                            next_action="別の取引 pair を使うか、backtest なしで"
                                        "作業を続けてください"),
                        "message": (f"{args['pair']} cannot be replayed: there is no "
                                    "instrument spec, or no route to convert its "
                                    "currencies to the account currency"),
                    }
                if isinstance(exc, strategy_adapter.PairNotDeclaredError):
                    declared = ", ".join(meta.pairs)
                    return {
                        "error": "pair_not_declared_by_plugin",
                        "fault": FAULT_ARGUMENTS,
                        "message": (f"pair {args['pair']!r} is not in plugin "
                                    f"{meta.name!r}'s declared pairs "
                                    f"{meta.pairs!r}"),
                        "hint": ("Request one of the plugin's declared pairs: "
                                 f"{declared}."),
                    }
                outcome = "backtest_failed"
                _log.exception("run_backtest_handler failed for %r",
                               args.get("name"))
                return {"error": "backtest_failed"}
            except Exception:
                outcome = "backtest_failed"
                _log.exception("run_backtest_handler failed for %r",
                               args.get("name"))
                return {"error": "backtest_failed"}
            finally:
                # 接続が残ると評価の一時 file が消えない
                if conn is not None:
                    conn.close()
                if hit is None:
                    self._write_backtest_cpu(
                        outcome, intent_source, mission=staging_dir.name,
                        plugin=args["name"], pair=args["pair"],
                        deps=len(meta.indicators))
            save_kwargs = captured[0]
            if hit is None:
                try:
                    declared = declared_directions(meta)
                    labels = [vs_unconditional[side] for side in (declared or ())]
                    base = ('below' if 'below' in labels else
                            'above' if labels and all(v == 'above' for v in labels) else 'unknown')
                    save_kwargs["design_json"] = design_json(
                        {**measure_design(proposals, declared), 'base': base})
                except Exception:
                    save_kwargs["design_json"] = design_json(
                        {**json.loads(EMPTY_DESIGN_JSON), "base": "unknown"})
            # 内訳が無いときに 0 件と返すと、取引が無かったように読める
            direction_values = direction_metrics[0] if direction_metrics else None
            by_direction = None if direction_values is None else {
                side: {**values,
                       "proposals": sum(p["direction"] == side for p in proposals)}
                for side, values in direction_values.items()}
            if hit is None:
                skipped_bars = dict(getattr(intent_source, "skip_counts", None) or {})
                number = f"{staging_dir.name}:{next(evaluation_numbers)}"
                if "inputs_json" in save_kwargs:
                    save_kwargs["inputs_json"] = eval_inputs.canonical_json(
                        {**json.loads(save_kwargs["inputs_json"]),
                         "evaluation_ref": number})
            else:
                skipped_bars, number = dict(hit["skipped_bars"]), hit["number"]
            # [profitability-floor] T2 Step 2-1 (2026-09-13、設計書 §6
            # T2、codex I7): `submission_blocked` は親 handler (ここ) の
            # 1 箇所だけで導出する — `self._settings` を既に持っている
            # ため、`build_improve_rpc_tooldefs`/`build_rpc_handlers`/
            # `tools/mission_registry.py` のシグネチャは変えない (子側
            # tooldef の `_strip_forbidden` は禁止キーのみを剥がすので
            # このキーはそのまま agent へ通る)。**in_sample 段のみ判定
            # (holdout は一切参照しない)**。判定は
            # `_check_profitability_floor` を再利用する (閾値のハード
            # コード禁止、T1 と同じ関数)。
            floor_label, floor_detail_text = _check_profitability_floor(
                {args["pair"]: save_kwargs["metrics"]},
                settings=self._settings, scope="in_sample", audience="agent")
            submission_blocked = (
                {"reason": "unprofitable", "detail": floor_detail_text}
                if floor_label else None)
            # 向きも in-sample だけで決まる。複数 pair の戦略は件数を合計で
            # 見るので、1 pair の再生では件数の不足を判定しない。
            findings = check_directions(
                proposals, declared_directions(meta),
                require_declared=not self._is_relock(
                    args["name"], candidate_dir, inventory=inv),
                count_missing=len(meta.pairs) == 1)["findings"]
            if findings:
                first = findings[0]
                blocked = {"reason": first["reason"]}
                if first["direction"]:
                    blocked["direction"] = first["direction"]
                if submission_blocked is not None:
                    blocked["floor"] = submission_blocked
                submission_blocked = blocked
            if hit is not None:
                try:
                    self._activity.write(
                        Category.IMPROVE, "backtest_cache_hit",
                        f"mission={staging_dir.name} name={args['name']} "
                        f"pair={args['pair']} evaluation={number}")
                except Exception:  # noqa: BLE001 - 記録の失敗で応答と枠を変えない
                    _log.warning("backtest_cache_hit activity failed", exc_info=True)
                reply = _backtest_reply_from_save_kwargs(
                    save_kwargs, submission_blocked=submission_blocked,
                    skipped_bars_by_reason=skipped_bars, by_direction=by_direction,
                    vs_unconditional=vs_unconditional)
                reply["cached"] = True
                reply["trial_count"] = 0
                # 台帳に run として載せない (同じ計算を 2 回数えない)
                reply.save_kwargs = {"cached": True, "evaluation": number,
                                     "trial_count": 0}
                return reply
            if ledger.state() != "OPEN" or (call is not None and call.abandoned):
                # /code-review 2 周目 CR4 (2026-09-11): timeout 後に完了した
                # handler は記録されない (受理境界) — snapshot も書かない
                # (書くと commit 後の plugins/_archive に孤立 tmp が残る)。
                # codex 2 周目 Important: state の読み取りと release/freeze
                # は原子的でないため、release 済み worker thread かどうか
                # (`call.abandoned`) も合わせて見る。
                self._activity.write(
                    Category.IMPROVE, "archive_skipped_late",
                    f"mission={staging_dir.name} name={args.get('name')}")
                return _backtest_reply_from_save_kwargs(
                    save_kwargs, submission_blocked=submission_blocked,
                    skipped_bars_by_reason=skipped_bars, by_direction=by_direction,
                    vs_unconditional=vs_unconditional)
            computed[key] = {"accepted": save_kwargs,
                             "save_kwargs": dict(save_kwargs), "number": number,
                             "proposals": list(proposals), "skipped_bars": skipped_bars,
                             "direction_metrics": direction_values, "vs_unconditional": vs_unconditional}
            artifact_hash = artifact_hash_bytes(
                plugin_py, config_yaml, test_plugin)
            archive_tmp = (self._root / "plugins" / "_archive" /
                           staging_dir.name /
                           f".tmp-{artifact_hash}-{uuid.uuid4()}")
            try:
                self._write_archive_tmp(
                    archive_tmp, plugin_py=plugin_py, config_yaml=config_yaml,
                    test_plugin=test_plugin, metadata={
                        "name": meta.name, "content_hash": meta.content_hash,
                        "artifact_hash": artifact_hash, "pair": args["pair"],
                        "metrics": agent_metrics(save_kwargs["metrics"]),
                        "created_at": self._clock.now().isoformat(),
                    })
            except Exception as exc:
                _log.exception("archive snapshot failed for %r", args.get("name"))
                self._activity.write(
                    Category.IMPROVE, "archive_failed",
                    f"mission={staging_dir.name} name={args.get('name')} "
                    f"reason={type(exc).__name__}:{str(exc)[:300]}")
                # 途中まで書けた file は台帳にも RPC にも載らないので、ここで消す
                try:
                    self._remove_archive_tmp(archive_tmp)
                except OSError:
                    _log.warning("archive snapshot cleanup failed", exc_info=True)
            else:
                # codex 2 周目 Important (2026-09-11): 書き込み中に
                # release/freeze が割り込んだ場合、今書いた tmp を残さず
                # 消す (post-write の再確認 — 事前確認だけでは check-then
                # -act 競合窓を閉じ切れない)。
                if ledger.state() != "OPEN" or (
                        call is not None and call.abandoned):
                    self._remove_archive_tmp(archive_tmp)
                    self._activity.write(
                        Category.IMPROVE, "archive_skipped_late",
                        f"mission={staging_dir.name} name={args.get('name')} "
                        f"reason=post_write")
                else:
                    if call is not None:
                        # 台帳に載るまでは RPC が持ち、放棄や記録の失敗で消す
                        call.hold_file(
                            lambda path=archive_tmp: self._remove_archive_tmp(path))
                    save_kwargs["artifact_hash"] = artifact_hash
                    save_kwargs["archive_tmp"] = str(archive_tmp)
            return _backtest_reply_from_save_kwargs(
                save_kwargs, submission_blocked=submission_blocked,
                skipped_bars_by_reason=skipped_bars, by_direction=by_direction,
                vs_unconditional=vs_unconditional)

        def analyze_corr_handler(args: dict) -> dict:
            unconfigured = harness_fault(
                retryable=False, next_action="analyze_corr を使わずに作業を続けてください")
            try:
                # 引数不正と未設定は、履歴を写す前に返す
                refused = request_error(self._settings, args)
                if refused is None and self._settings.backtest.dataset().unconfigured:
                    refused = {"error": HISTORY_SOURCE_UNCONFIGURED_REASON,
                               **unconfigured}
                if refused is not None:
                    result = refused
                else:
                    fixed = fixed_input()
                    conn = fixed.connect()
                    try:
                        result = analyze_for_agent(
                            conn, self._settings, args, now=fixed.eval_now,
                            persist=False)
                    finally:
                        conn.close()
            except Exception:
                _log.exception("analyze_corr_handler failed")
                return {"error": "analyze_failed"}
            code = result.get("error")
            if code in _ANALYZE_ARGUMENT_ERRORS:
                result = {**result, "fault": FAULT_ARGUMENTS}
            elif code == HISTORY_SOURCE_UNCONFIGURED_REASON:
                result = {**result, **unconfigured}
            # /code-review 2 周目 CR3 (2026-09-11): 台帳は痩せない — 親
            # wrapper が private (= .save_kwargs) を記録するので、公開 dict
            # (遮断 7 で in_sample_until 等が剥がれる) とは別に全量を載せる。
            return _BacktestReply(result, dict(result))

        return {"run_backtest": run_backtest_handler,
                "analyze_corr": analyze_corr_handler}

    def _build_mission_tools(self, *, staging_dir, source_snapshot_dir,
                             ledger, rpc_handlers) -> list[dict]:
        """10.9b Step 12-1: Mission.tools を名前列挙専用の registry から取得。"""
        from agentic_fx.tools.mission_registry import build_mission_registry

        registry = build_mission_registry(
            "improve", None, self._settings, None, None, activity=None,
            staging_dir=staging_dir, source_snapshot_dir=source_snapshot_dir,
            ledger=ledger, rpc_handlers=rpc_handlers)
        names = registry.names()
        return registry.openai_tools(names)

    def _build_worker_runner(self, ctx: ImproveRunContext, *,
                             on_ready: Callable[[dict], None] | None = None) -> "WorkerRunner":
        """10.9 Step 7: ImproveRunContext を WorkerRunner へ渡す。"""
        from agentic_fx.core import improve_admission
        from agentic_fx.runners.worker_runner import WorkerRunner

        # CLI 隔離の判定。admission を通った runner には cleanup protocol と isolation field を渡す。
        # 判定を通らなければ CLI を起こさずに失敗する runner を返す (隔離なしに落とさない)
        settings = self._run_settings(ctx.selection)
        choice = improve_admission.choose_for_mission(
            settings, self._root,
            **({} if ctx.selection is None else {"admission": ctx.selection.admission}))
        if choice.refusal is not None:
            return improve_admission.RefusedRunner(choice.refusal)

        # <!-- precheck 2026-08-24 D-10 是正: 逸脱申告 -->
        # 元コードは `Rag(self._db_readonly_conn_factory)` — `Rag.__init__`
        # の第 1 引数は `data_dir: Path` であり、conn factory (callable) を
        # 渡すのは型不一致 (str(factory) が chroma の永続化先パスに解釈され、
        # `<function ...>/` という実在しないディレクトリを cwd に作ってしまう
        # 実害を確認)。クラス docstring 冒頭のコメント (T10-B10:
        # 「Rag はここで注入を受ける (`_build_worker_runner` が独自
        # シグネチャで new しない)」) が既に意図を明記しており、
        # `__init__` で受け取り済みの `self._rag` を使うのが正しい実装。
        # precheck 2026-08-27 Task13 Step0 是正 (R-D2 dead code): 子
        # (mission_worker.py) の run_backtest/analyze_corr RPC を親側で
        # 消費するには WorkerRunner に rpc_handlers を渡す必要がある。
        # 以前はここで省略されており (rpc_handlers=None のまま)、
        # WorkerRunner.__init__ が受け取って格納するだけで
        # dispatcher_loop から一度も参照されなかった。
        reservations: dict[str, tuple[int, int]] = {}
        reservation_lock = threading.Lock()

        def on_rpc_begin(name: str) -> bool:
            reservation = ctx.ledger.begin_accept()
            if reservation is None:
                return False
            with reservation_lock:
                reservations[name] = reservation
            return True

        def release(name: str) -> None:
            with reservation_lock:
                reservation = reservations.pop(name, None)
            ctx.ledger.end_accept(reservation)

        def on_rpc_accepted(name: str, args: dict, outcome: RpcOutcome) -> None:
            # 前処理 (summary / opaque_ref / params) も finally の中 — ここで
            # 落ちると予約が残り freeze が drain 全時間を待つ (codex 1 周目)。
            try:
                summary = outcome.private or outcome.public
                if summary.get("cached"):
                    return False
                if name == "run_backtest":
                    opaque_ref = f"run_backtest:{args['name']}:{args['pair']}"
                    params = {"name": args["name"], "pair": args["pair"]}
                else:
                    request = args.get("request", args)
                    opaque_ref = f"analyze_corr:{id(request)}"
                    params = request
                return ctx.ledger.record(
                    opaque_ref=opaque_ref, kind=name, params=params,
                    result_summary=summary,
                    trial_count=summary.get("trial_count", 1))
            finally:
                release(name)

        def on_rpc_failed(name: str, error: Exception) -> None:
            self._activity.write(
                Category.IMPROVE, "rpc_failed",
                f"mission={ctx.mission_id} name={one_line_error(name, 60)} "
                f"error={one_line_error(error, 300)}")

        return WorkerRunner(
            root=self._root, settings=settings, clock=self._clock,
            rag=self._rag, worker_profile="improve",
            run_context=ctx, on_ready=on_ready,
            rpc_handlers=build_rpc_handlers(ctx.rpc_handlers, ctx.staging_dir),
            rpc_timeout_sec_by_kind=self._improve_rpc_timeout_sec_by_kind(),
            on_rpc_begin=on_rpc_begin, on_rpc_accepted=on_rpc_accepted,
            on_rpc_released=release, on_rpc_failed=on_rpc_failed,
            rpc_slot=ctx.rpc_slot, stop_event=self._stop_event,
            **choice.worker_options)

    def _improve_rpc_timeout_sec_by_kind(self) -> dict[str, float]:
        timeout = self._settings.improve.backtest_rpc_timeout_sec
        return {"run_backtest": timeout, "analyze_corr": timeout}

    def _freeze_ledger(self, ctx: ImproveRunContext) -> None:
        ctx.ledger.freeze(
            drain_timeout_sec=self._settings.improve.accept_drain_sec,
            on_timeout=lambda dropped: self._activity.write(
                Category.IMPROVE, "ledger_freeze_timeout",
                f"mission={ctx.mission_id} dropped={dropped}"))

    def _inspect_output(self, output: dict, ctx: ImproveRunContext,
                        conn=None) -> _InspectionVerdict:
        artifact = output.get("artifact", {})
        if isinstance(artifact, dict) and artifact.get("type") == "plugin":
            name = artifact.get("name", "")
            # round2 M1 是正 (2026-08-29、verified-round2.md M1): `.match()`
            # + `$` は末尾改行を受理する穴がある (`'foo\n'` が match する —
            # probe 実測)。`fullmatch` に揃える。schema validate より前に置く
            # のは、agent 由来の巨大 name を activity へ 240 文字も echo
            # させないため (120 文字 cap、test_noncanonical_artifact_name_*)。
            # [indicator-consumption-wiring] 段 0 r2 (裁定 6、2026-09-19):
            # 正規形の正本は `plugin/loader._PLUGIN_NAME_RE` 1 本
            # (ここに複製を置かない — 正本を締めても追随しない)。
            if not plugin_loader._PLUGIN_NAME_RE.fullmatch(name):
                display_name = name[:120] + ("…" if len(name) > 120 else "")
                return _InspectionVerdict(
                    ok=False, reason=f"artifact.name {display_name!r} is not in "
                                    "canonical form")
        # 親側の二重防御: worker (local_runner/cli_runner) も validate するが、
        # resume 回収経路や将来の runner 追加で抜けても kind 欠落等を
        # output_invalid で止める。
        try:
            jsonschema.validate(output, IMPROVE_OUTPUT_SCHEMA)
        except jsonschema.ValidationError as exc:
            path = ".".join(str(part) for part in exc.absolute_path)
            location = f" at {path}" if path else ""
            message = exc.message[:240]
            return _InspectionVerdict(
                ok=False,
                reason=f"output schema invalid{location}: {message}")
        atype = artifact.get("type")
        selected_id = output.get("selected", {}).get("backlog_id")
        if selected_id is not None:
            if conn is not None:
                row = conn.execute(
                    "SELECT id FROM improvement_backlog WHERE id=?",
                    (selected_id,)).fetchone()
                if row is None:
                    return _InspectionVerdict(
                        ok=False, reason=f"selected.backlog_id {selected_id} "
                                        "does not exist")
            if (ctx.allowed_backlog_ids is not None
                    and selected_id not in ctx.allowed_backlog_ids):
                # A36 裁定: out_of_partition の選択は拒否せず、activity
                # ログ 1 行だけ残して続行する (CAS が正)。field としては
                # 撤去済み — この activity 行が唯一の観測点。
                self._activity.write(
                    Category.IMPROVE, "out_of_partition",
                    f"mission={ctx.mission_id} backlog_id={selected_id}")

        if atype == "plugin":
            name = artifact.get("name", "")  # 正規形は冒頭で検査済み
            # staging_dir/<name> の dirfd+lstat 検査は 10.6 節 (plugin ゲート)
            # で実装する — ここでは name 正規形のみ (手順1の範囲)。
            return _InspectionVerdict(ok=True)

        if atype == "report" and artifact.get("proposal_kind") == "risk_gate":
            return _InspectionVerdict(ok=True, risk_gate_unsupported=True)

        return _InspectionVerdict(ok=True)

    def _upsert_backlog_idea(self, conn, idea: str, source: str, *,
                             as_task: bool, now: datetime,
                             mission_id: int | None = None) -> tuple[int, str]:
        """正規化した idea の行を再利用するか、無ければ 1 行 INSERT する。

        `as_task=False` (discoveries) は note を作るだけで、選択対象の
        open 行は作らない。`as_task=True` は `selected.idea` の新規課題で、
        その mission が直ちに選択する 1 行だけを open で作る。既存行は
        status に関わらず再利用するだけで、note や done を open に戻さない
        (昇格は人間の操作だけ)。`mission_id` は新規 INSERT のときだけ
        `origin_mission_id` へ書く。既存行の再利用は最初の起票者のまま。"""
        idea_norm = idea.strip().lower()
        row = conn.execute(
            "SELECT id,status FROM improvement_backlog "
            "WHERE idea_norm=? ORDER BY id LIMIT 1", (idea_norm,)).fetchone()
        if row is not None:
            return row["id"], "existing"
        status = "open" if as_task else "note"
        cur = conn.execute(
            "INSERT INTO improvement_backlog "
            "(idea,source,status,created_at,updated_at,idea_norm,"
            "origin_mission_id) VALUES (?,?,?,?,?,?,?)",
            (idea, source, status, now.isoformat(), now.isoformat(), idea_norm,
             mission_id))
        return cur.lastrowid, "inserted"

    # precheck 2026-08-22 wave2: T10-B5 T10-M10 T10-M11
    def _select_and_bind(self, conn, output: dict, ctx: ImproveRunContext,
                         *, now: datetime) -> _SelectionOutcome:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # 正規化は Python 側の `idea.strip().lower()` に閉じる。重複検出は
            # `idea_norm=?` の等値比較のみ (SQLite の lower/trim は ASCII のみ
            # で Python 側の正規形と食い違うため)。
            # discoveries は note (fact / idea) しか作らない。入力件数の
            # 上限を超えた分は重複かどうかを見ずに落とし、件数だけ残す。
            discoveries = output.get("discoveries", [])
            selected = output.get("selected", {})
            # `selected.idea` で新規に選ぶ課題と同文の発見は、note を先に
            # 作ると選択対象の open 行にならなくなるので note にしない。
            selected_norm = (
                selected.get("idea", "").strip().lower()
                if selected.get("backlog_id") is None else None)
            dropped = max(0, len(discoveries) - _MAX_DISCOVERIES_PER_MISSION)
            for d in discoveries[:_MAX_DISCOVERIES_PER_MISSION]:
                dup = conn.execute(
                    "SELECT id FROM improvement_backlog WHERE idea_norm=?",
                    (d["idea"].strip().lower(),)).fetchone()
                if dup is not None or (
                        d["idea"].strip().lower() == selected_norm):
                    continue
                self._upsert_backlog_idea(
                    conn, d["idea"], d.get("source", "agent"), as_task=False,
                    now=now, mission_id=ctx.mission_id)
            if dropped:
                self._activity.write(
                    Category.IMPROVE, "backlog_limit_exceeded",
                    f"mission={ctx.mission_id} dropped={dropped}")

            backlog_id = selected.get("backlog_id")
            if backlog_id is None:
                selected_idea = selected.get("idea", "")
                if not selected_idea.strip():
                    conn.commit()
                    return _SelectionOutcome(won=False, backlog_id=None)
                # discoveries にも既存 backlog にも無い新規 idea の選択は、
                # INSERT してから同じ tx で選ぶ。空文字は選択なし扱い
                # (fail closed)。同文の行が既にあれば status を問わず敗者:
                # 既存の課題を選ぶには backlog_id が必要で、id 無しの
                # 同文指定で open / observation の行を横取りさせない。
                backlog_id, selected_action = self._upsert_backlog_idea(
                    conn, selected_idea, selected.get("source", "agent"),
                    as_task=True, now=now, mission_id=ctx.mission_id)
                if selected_action != "inserted":
                    conn.commit()
                    return _SelectionOutcome(won=False, backlog_id=None)

            won = backlog_store.select_for_mission(
                conn, backlog_id, now=now, commit=False)
            if won:
                improve_runs_store.bind_backlog(
                    conn, ctx.run_id, backlog_id, commit=False)
            conn.commit()
            # 選択は拒まない (拒むと回の成果ごと失う)。同時に選んで負けた回は
            # 利用者の課題を飛ばしたわけではないので記録しない。
            if (won and ctx.priority_user_ids
                    and backlog_id not in ctx.priority_user_ids):
                self._activity.write(
                    Category.IMPROVE, "user_item_skipped",
                    f"mission={ctx.mission_id} backlog_id={backlog_id}")
            return _SelectionOutcome(
                won=won, backlog_id=backlog_id if won else None)
        except BaseException:
            conn.rollback()
            raise

    def _run_plugin_gate(self, plugin_dir: Path, *, name: str,
                         source_snapshot_dir: Path,
                         inventory=None, conn=None,
                         indicator_duplicate_mode: str | None = None,
                         ) -> _PluginGateVerdict:
        # precheck 2026-08-22 wave2: T10-B14 T10-M5 T10-M6 T10-M7
        try:
            check_candidate_snapshot(plugin_dir)
            content_hash_before, artifact_hash_before = hashes_of(plugin_dir)
        except (CandidateSnapshotError, OSError) as exc:
            if environment_read_error(exc) is not None:
                return _PluginGateVerdict(
                    passed=False, reason=str(exc), code="sandbox_unavailable")
            if not isinstance(exc, (CandidateSnapshotError, CandidateReadError)):
                raise
            return _PluginGateVerdict(
                passed=False, reason=str(exc), code="snapshot_rejected")

        def _failed_before_pytest(reason: str, *, code: str,
                                  kind: str = "gate_failed",
                                  report_detail: str = "") -> _PluginGateVerdict:
            # pytest の実行前は staging が変わっていないので、取った hash が
            # そのまま最終 artifact を表す。
            return _PluginGateVerdict(
                passed=False, reason=reason,
                content_hash=content_hash_before,
                artifact_hash=artifact_hash_before, failure_kind=kind,
                code=code, report_detail=report_detail)

        def _failed_after_pytest(reason: str, *, code: str,
                                 report_detail: str = "",
                                 indicator_report=None) -> _PluginGateVerdict:
            # pytest の実行後は候補自身の self-test が staging を書き換えて
            # いる場合があるため、return の直前に取り直す。
            content_hash_final, artifact_hash_final = self._final_hashes(
                plugin_dir)
            return _PluginGateVerdict(
                passed=False, reason=reason, content_hash=content_hash_final,
                artifact_hash=artifact_hash_final, failure_kind="gate_failed",
                code=code, report_detail=report_detail,
                similar_to=(indicator_report.similar_to
                            if indicator_report is not None else ()),
                indicator_report=indicator_report)

        try:
            check_source(plugin_dir / "plugin.py")
            check_source(plugin_dir / "test_plugin.py",
                        extra_allowed=frozenset({"pytest", "plugin"}))
        except SandboxError as exc:
            return _failed_before_pytest(str(exc), code="source_rejected")

        meta, reason = plugin_loader.discover_one_with_reason(plugin_dir, name)
        if meta is None:
            return _failed_before_pytest(
                f"loader_rejected: {reason}", code="loader_rejected")

        violation = self._contract_violation(meta)
        if violation is not None:
            violation_code, violation_reason = violation
            if violation_code == "max_bars_limit":
                return _failed_before_pytest(
                    violation_reason, code="max_bars_limit")
            if violation_code == "kind_unsupported":
                return _failed_before_pytest(
                    violation_reason, code="kind_unsupported")
            if violation_code == "pair_not_tradable":
                return _failed_before_pytest(
                    violation_reason, code="pair_not_tradable")
            return _failed_before_pytest(
                violation_reason, code="outputs_required")

        deployed_indicators: list = []
        static = None
        if meta.kind == "indicator":
            deployed_indicators = [
                m for m in (inventory.inventory.metas
                            if inventory is not None else ())
                if m.kind == "indicator"]
            static = indicator_pipeline.check_static(
                meta, plugin_dir, settings=self._settings,
                deployed=next((m for m in deployed_indicators
                               if m.name == meta.name), None),
                lane="loop")
            if not static.ok:
                notice_for_plugin_gate(static.code)
                return _failed_before_pytest(
                    static.code, code=static.code,
                    report_detail=static.detail)

        try:
            noop_copy = find_noop_copy(
                plugin_dir, source_snapshot_dir=source_snapshot_dir,
                examples_dir=source_snapshot_dir / "_examples", name=name,
                inventory=(inventory if inventory is not None
                          else _empty_inventory_result(self._root / "plugins")))
        except SyntaxError:
            return _failed_before_pytest(
                "plugin.py syntax error", code="syntax_error")
        if noop_copy is not None:
            return _failed_before_pytest(
                f"noop_copy_of:{noop_copy}", code="noop_copy", kind="noop_copy")

        test_count = count_self_test_functions(plugin_dir / "test_plugin.py")
        minimum = self._settings.improve.gate.min_test_functions
        if test_count == 0:
            return _failed_before_pytest(
                "self_test_missing", code="self_test_missing")

        try:
            result = run_gate_pytest(plugin_dir, settings=self._settings)
        except RuntimeError as exc:
            # M7: Landlock 不可 (run_gate_pytest の fail-closed RuntimeError,
            # 設計書 §4.2-3d) は commit() 全体を例外で抜けさせず gate 不合格に倒す
            return _failed_after_pytest(str(exc), code="sandbox_unavailable")
        if not result.passed:
            return _failed_after_pytest(
                f"pytest failed: {result.stdout_tail}", code="pytest_failed")

        # 1 周目 I1: AST の事前カウントは名前規則の近似でしかない (pytest が
        # 収集しない class 内でも数える等の水増しが可能)。真の下限は pytest の
        # summary から取る。pytest -q の summary は `3 passed in 0.1s` のほか
        # `3 passed, 2 skipped, 1 warning in 0.1s` の形も取る (カンマ続き) —
        # 末尾を `\b` にしないと後者が 0 扱いで誤 fail closed する。
        # 解析不能 (summary 無し) は 0 = fail closed。
        # pytest summary is trusted only as the last summary-shaped line. Tests
        # must not emit forged summary-shaped output after pytest's real summary.
        summary = None
        for line in reversed(result.stdout_tail.splitlines()):
            cleaned = line.strip().strip("=").strip()
            if re.fullmatch(r"(?:\d+ [a-z]+(?:, )?)+ in [\d.]+s", cleaned):
                summary = cleaned
                break
        match = re.search(r"(?:^|, )(\d+) passed\b", summary or "")
        collected_count = int(match.group(1)) if match is not None else 0
        if collected_count < minimum:
            return _failed_after_pytest(
                f"self_test_too_thin_collected:{collected_count}<{minimum}",
                code="self_test_too_thin")

        try:
            content_hash_after, artifact_hash_after = hashes_of(plugin_dir)
        except (CandidateReadError, ValueError):
            content_hash_after = artifact_hash_after = None
        except OSError as exc:
            # 環境の読取り失敗。候補は未判定なので、後で試し直せる終わり方にする
            return _PluginGateVerdict(
                passed=False, reason=str(exc), code="sandbox_unavailable")
        if (content_hash_after is None
                or content_hash_after != content_hash_before
                or artifact_hash_after != artifact_hash_before):
            return _PluginGateVerdict(
                passed=False,
                reason=("hash changed after pytest execution "
                        "(candidate was mutated by its own test)"),
                content_hash=content_hash_after,
                artifact_hash=artifact_hash_after, failure_kind="gate_failed",
                code="self_test_mutated")

        if meta.kind == "indicator" and static is not None:
            pending = (indicator_pipeline.pending_indicator_refs(conn)
                       if conn is not None else [])
            report = indicator_pipeline.run_fixture_stage(
                meta, settings=self._settings, data_dir=self._root / "data",
                deployed_metas=deployed_indicators, pending=pending,
                mode=indicator_duplicate_mode or "warn",
                static_warnings=static.warnings)
            if not report.ok:
                found = {"report_detail": report.detail,
                         "indicator_report": report}
                notice_for_plugin_gate(report.code)
                return _failed_after_pytest(
                    report.code, code=report.code, **found)
            return _PluginGateVerdict(
                passed=True, content_hash=content_hash_before,
                artifact_hash=artifact_hash_before,
                warnings=report.warnings, similar_to=report.similar_to,
                report_detail=report.detail, indicator_report=report)

        return _PluginGateVerdict(
            passed=True, content_hash=content_hash_before,
            artifact_hash=artifact_hash_before)

    def _contract_violation(self, meta) -> tuple[str, str] | None:
        """max_bars 上限・kind・取引できる pair・outputs 宣言の契約検査。違反は (固定語, last_result
        用の理由) で、plugin gate の前段と commit の再判定が同じこの関数を通る。理由は
        固定文言 (max_bars の超過量と kind 名だけを含み、`last_result` にそのまま流れる)。"""
        from agentic_fx.plugin import approval
        try:
            approval.assert_max_bars_within_limit(meta, settings=self._settings)
        except ValueError as exc:
            return "max_bars_limit", f"max_bars_limit:{exc}"
        if meta.kind not in {"indicator", "strategy"}:
            return "kind_unsupported", f"kind_unsupported:{meta.kind}"
        if (meta.kind == "strategy"
                and not set(meta.pairs) <= set(self._settings.pairs)):
            return "pair_not_tradable", "pair_not_tradable"
        if approval.outputs_required_violation(meta):
            return "outputs_required", "outputs_required"
        return None

    @staticmethod
    def _gate_failed_reason(verdict, indicator_code: str | None) -> str:
        """gate 不合格の終端理由 (`last_result` の元)。"""
        if indicator_code:
            return indicator_code
        if verdict.code == "outputs_required":
            return verdict.reason
        return f"gate_failed:{verdict.reason}"

    @staticmethod
    def _final_hashes(plugin_dir: Path) -> tuple[str | None, str | None]:
        """staging の現在の bytes の (content_hash, artifact_hash)。ファイルが
        消されたなどで取れないときは (None, None)。"""
        try:
            return hashes_of(plugin_dir)
        except (OSError, ValueError):
            return None, None

    def _run_strategy_gate(self, conn, *, name, pairs, timeframe, content_hash,
                           now, meta, resolved, kind="strategy",
                           record_fn=None, inventory=None,
                           evaluation_sink=None, compare_mode="off",
                           baseline_replay_wall_clock_max_sec=300.0,
                           require_directions=True, history_conn=None):
        # [profitability-floor] T1 Step 1-3 (2026-09-12、設計書 §3 T1-b):
        # 改善ループは常に `floor_mode="enforce"` (in_sample 段の不合格で
        # holdout を回さず即終端 — evaluator の既定と同じ値だが、この
        # 呼び出し元が「常に enforce」であることを明示するために渡す)。
        #
        # [indicator-consumption-wiring] T3 Step 3-1 (5 番目): `resolved`
        # は呼び出し元が composition root で解決したものをそのまま中継する
        # (再解決しない)。T5b Step 5-5: `inventory` も同様に中継する
        # (`find_noop_copy`/再ロック判定が読む)。
        return evaluate_strategy_adoption_gate(
            conn, name=name, pairs=pairs, timeframe=timeframe,
            content_hash=content_hash, now=now, settings=self._settings,
            meta=meta, kind=kind, record_fn=record_fn, floor_mode="enforce",
            inventory=inventory, evaluation_sink=evaluation_sink,
            resolved=resolved, compare_mode=compare_mode,
            excess_mode="enforce", require_directions=require_directions,
            no_bars_path=history_evidence.no_bars_path(self._root),
            baseline_replay_wall_clock_max_sec=(
                baseline_replay_wall_clock_max_sec),
            **({} if history_conn is None else {"history_conn": history_conn}))

    def _build_approval_payload(self, conn, *, name, kind, content_hash,
                                artifact_hash, ctx_ledger, mission_id,
                                backlog_id, candidate_origin, candidate_path,
                                gate_metrics, output, now, base,
                                resolved: "ResolvedIndicatorSet | None" = None,
                                indicator_report=None,
                                ) -> dict:
        entries = accepted_entries(ctx_ledger.entries())
        analysis_entries = [e for e in entries if e["kind"] == "analyze_corr"]
        backtest_entries = [e for e in entries if e["kind"] == "run_backtest"]
        trial_count = sum(e["trial_count"] for e in entries)
        payload = {
            "name": name, "kind": kind,
            "candidate_origin": candidate_origin,
            "candidate_path": candidate_path,
            "content_hash": content_hash, "artifact_hash": artifact_hash,
            "base": base,
            "eval_source": (self._settings.backtest.eval_source
                            if kind == "strategy" else None),
            "base_interval": (self._settings.backtest.dataset().base_interval
                              if kind == "strategy" else None),
            "eval_timeframe": (_strategy_gate_eval_timeframe(
                                   getattr(gate_metrics.get("meta"), "timeframe", None))
                               if kind == "strategy" else None),
            **({"history_epoch": gate_metrics.get("history_epoch") or history_epoch(conn)}
               if kind == "strategy" else {}),
            **({"history_guard": gate_metrics.get("history_guard"),
                "replay_rules": REPLAY_RULES}
               if kind == "strategy" else {}),
            "live_source": self._settings.datafeed.primary,
            "mission_id": mission_id, "backlog_id": backlog_id,
            "in_sample": gate_metrics.get("in_sample"),
            "holdout": gate_metrics.get("holdout"),
            "baseline": gate_metrics.get("baseline"),
            **excess_payload.fields(
                conn, kind=kind, meta=gate_metrics.get("meta"),
                content_hash=content_hash, excess=gate_metrics.get("excess"),
                directions=gate_metrics.get("directions"),
                # この回の試行は台帳にあるだけで、まだ書いていない
                rows=[*(e["result_summary"] for e in backtest_entries),
                      *gate_metrics.get("gate_rows", ())]),
            "analysis_run_ids": [],  # Tx-2 で実 id を解決してから埋める
                                     # (10.10 節 `_finalize_success` — 直前
                                     # 修正の申し送り③)
            "trial_count": trial_count,
            "analysis_call_count": len(analysis_entries),
            "backtest_call_count": len(backtest_entries),
            "selection_rationale": output.get("selection_rationale", ""),
            "summary": output.get("artifact", {}).get("summary", ""),
            "audit_note": "RPC timeout した呼出しは数えていない",
            # [profitability-floor] T1 Step 1-8 (2026-09-13、codex I3):
            # 適用した閾値 snapshot (approval 行を作る 3 箇所すべてに載せる
            # — switch.submit_candidate / switch.bless_candidate / ここ)。
            # CR4 (2026-09-13): `ImproveGateSettings.snapshot()` に一本化。
            "profitability_floor": self._settings.improve.gate.snapshot(),
            # [indicator-consumption-wiring] §2.7: switch.py の
            # submit / bless と**同形**。呼び出し元が解決済み集合を
            # 渡す (ここで再解決しない — P3')。
            "indicator_deps": (resolved.pin_object()
                               if resolved is not None else {}),
        }
        if kind == "indicator" and indicator_report is not None:
            payload.update(indicator_pipeline.payload_fields(indicator_report))
        return payload

    def _check_duplicate_metrics(self, conn, *, content_hash, pair, variant,
                                 source, base_interval, metrics,
                                 exclude_name=None) -> str | None:
        """approval-quality 設計書 §A: `_build_approval_payload` の直後
        (gate 通過後・approval 提出前) に挟む質検査。候補の
        `(trades, pf, avg_r)` が既存の承認済み candidate 行と一致すれば、
        一致した行の `content_hash` を返す (呼び出し元はこれを
        成績一致の警告と照合行に使う)。
        一致が無ければ `None`。

        `content_hash` (候補自身の hash) はこの検査の比較には使わない —
        `_check_duplicate_metrics` の呼び出し規約を
        `_build_approval_payload` と揃え、将来 activity ログに候補自身の
        hash も残すときに引数を増やさず済むようにするための保持。

        /code-review 2 周目 CR2 (2026-09-18): `exclude_name` は
        `find_matching_approved_metrics` へそのまま渡す自己一致除外
        (再ロックのみの再提出でのみ使う)。"""
        from agentic_fx.store import backtest_runs as backtest_runs_store
        return backtest_runs_store.find_matching_approved_metrics(
            conn, pair=pair, variant=variant, source=source,
            base_interval=base_interval, trades=metrics.get("trades"),
            pf=metrics.get("pf"), avg_r=metrics.get("avg_r"),
            exclude_name=exclude_name)

    def _final_report_path(self, reports_dir: Path, *, mission_id: int,
                           now: datetime) -> Path:
        """F-3 是正 (検収 task12、設計書 §4.2 改訂): 最終レポート名は
        `improve-YYYY-MM-DD-<mission_id>.md`。日付を省くと mission_id が
        DB 再構築後などに再利用された場合、最終名が衝突しうる
        (acceptance-task12.md F-3)。`now` は各終端メソッドが Mission の
        決定論的時刻としてすでに受け取っている引数を使う — 壁時計を
        直接読まない現行流儀 (`Clock` 注入) に従う。一時 `.tmp/*.part`
        側は `_write_report_part` が `mission_id` のみで命名する
        (同時に 1 mission につき 1 tmp ファイルしか存在せず、公開後は
        消えるため衝突しない)。"""
        return reports_dir / f"improve-{now:%Y-%m-%d}-{mission_id}.md"

    def _write_report_part(self, reports_dir: Path, *, mission_id: int,
                           body_md: str) -> Path:
        """report outbox — 一時ファイルを O_EXCL + fsync で書く。"""
        part_path = reports_dir / ".tmp" / f"improve-{mission_id}.md.part"
        fd = os.open(str(part_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, body_md.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        return part_path

    def _fsync_dir(self, dirpath: Path) -> None:
        """report outbox — ディレクトリの fsync。"""
        fd = os.open(str(dirpath), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _rename_no_replace(self, src: Path, dst: Path) -> bool:
        """F-6 是正 (検収 task12、設計書 §4.2 L389 の `RENAME_NOREPLACE`
        要求): `renameat2(2)` (Linux 3.15+, glibc 2.28+ に libc wrapper
        あり) で `RENAME_NOREPLACE` フラグを使い、rename を「既存 dst が
        無いときだけ」カーネルに原子的に行わせる。旧実装は
        `if final_path.exists(): raise ... ; os.rename(...)` という
        check-then-act (TOCTOU) — exists() チェックと os.rename の間に
        別プロセスが同名ファイルを作ると `os.rename` は POSIX 上それを
        黙って上書きする (exists+rename 版は「renameat2 の近似」に過ぎず、
        本物の排他ではなかった)。

        戻り値: `renameat2` で原子的にリネームできたら True。**非対応
        環境 (非 Linux / 古いカーネルの ENOSYS・一部 FS の EINVAL) では
        False を返し**、呼び出し元 (`_publish_report`) が旧来の
        exists+rename (TOCTOU 近似) にフォールバックする。**dst が既に
        存在する衝突 (`EEXIST`) は非対応の合図ではない** — `FileExistsError`
        をそのまま送出し、呼び出し元の `_fail_report` 補償 tx へ倒す
        (fallback は行わない — フォールバックしてしまうと `RENAME_NOREPLACE`
        が検出した衝突を exists+rename が再チェックする間に別プロセスが
        入れ替わる余地を新たに作ってしまう)。"""
        if not sys.platform.startswith("linux"):
            return False
        libc = ctypes.CDLL(None, use_errno=True)
        try:
            renameat2 = libc.renameat2
        except AttributeError:
            return False
        renameat2.restype = ctypes.c_long
        renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                              ctypes.c_char_p, ctypes.c_uint]
        ctypes.set_errno(0)
        rc = renameat2(_AT_FDCWD, os.fsencode(str(src)), _AT_FDCWD,
                       os.fsencode(str(dst)), _RENAME_NOREPLACE)
        if rc == 0:
            return True
        err = ctypes.get_errno()
        if err == errno.EEXIST:
            raise FileExistsError(errno.EEXIST, os.strerror(err), str(dst))
        if err in (errno.ENOSYS, errno.EINVAL):
            return False
        raise OSError(err, os.strerror(err), str(dst))

    def _publish_report(self, conn, *, run_id: int, part_path: Path,
                        final_path: Path, now: datetime) -> bool:
        """report outbox — rename 後に published へ遷移、fsync。

        F-6 是正 (検収 task12、設計書 §4.2 L389): 最終名への rename は
        `renameat2(RENAME_NOREPLACE)` で行う (`_rename_no_replace` 参照)。
        非対応環境 (非 Linux・古いカーネル) のみ、旧来の
        exists+rename (TOCTOU 近似) にフォールバックする。

        戻り値: published に遷移したら True、rename 失敗で `_fail_report`
        に落ちたら False (2 周目 CR3: 呼び出し元は True のときだけ
        `report_published` activity を書く — 失敗時に「published」の痕跡を
        残さない)。"""
        try:
            if not self._rename_no_replace(part_path, final_path):
                # renameat2 非対応環境向けフォールバック (TOCTOU 近似 —
                # `_rename_no_replace` 自身が返す False はこの経路でしか
                # 起きない。EEXIST は `_rename_no_replace` が直接
                # FileExistsError を送出する — ここでは再チェックしない)。
                if final_path.exists():
                    raise FileExistsError(final_path)
                os.rename(part_path, final_path)
        except FileExistsError:
            self._fail_report(conn, run_id=run_id, now=now, reason="rename_conflict")
            return False
        except OSError as exc:
            self._fail_report(conn, run_id=run_id, now=now,
                              reason=f"rename_failed:{exc}")
            return False
        self._fsync_dir(final_path.parent)
        self._fsync_dir(part_path.parent)
        conn.execute(
            "UPDATE improvement_runs SET report_state='published' "
            "WHERE id=?", (run_id,))
        conn.commit()
        return True

    def _fail_report(self, conn, *, run_id: int, now: datetime,
                     reason: str) -> None:
        """report outbox — 報告失敗の補償 tx。"""
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE improvement_runs SET report_state='failed', "
                "result=NULL, report_path=NULL WHERE id=?", (run_id,))
            run = conn.execute(
                "SELECT backlog_id FROM improvement_runs WHERE id=?",
                (run_id,)).fetchone()
            if run is not None and run["backlog_id"] is not None:
                # D-15 是正: 元の CAS guard は `status='done'` のみ許可して
                # おり、「report artifact 成功 → done」の分岐しか想定して
                # いなかった。`_finalize_gate_failed` (D-15 是正で report
                # 生成を追加) は Tx-2 の時点で既に backlog を `observation`
                # へ遷移させてから report を publish するため、公開失敗時の
                # 補償も `observation` からの上書きを許す必要がある
                # (`tests/loops/test_improve_e2e.py::
                # test_report_outbox_state_transitions_published_then_rename_failure`
                # の 2 本目、gate_failed 経路での rename 衝突)。backlog_id
                # は Tx-1 CAS で単一 mission だけが占有するため、
                # `done`/`observation` 以外に居るのは無関係な mission
                # (`selected`/`open` 等) のときだけであり、それを誤って
                # 上書きする心配はない。
                conn.execute(
                    "UPDATE improvement_backlog SET status='observation', "
                    "last_result=?, updated_at=? WHERE id=? "
                    "AND status IN ('done', 'observation')",
                    (f"report_failed:{reason}", now.isoformat(),
                     run["backlog_id"]))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    def reconcile_report_outbox(self, conn, *, reports_dir: Path,
                                now: datetime) -> None:
        """report outbox — 起動時 reconcile。"""
        rows = conn.execute(
            "SELECT id, mission_id, report_state, report_path "
            "FROM improvement_runs "
            "WHERE report_state IN ('prepared','published')").fetchall()
        for row in rows:
            report_path = Path(row["report_path"]) if row["report_path"] else None
            if row["report_state"] == "prepared":
                part_path = (reports_dir / ".tmp"
                            / f"improve-{row['mission_id']}.md.part")
                if part_path.exists() and report_path is not None:
                    self._publish_report(conn, run_id=row["id"],
                                        part_path=part_path,
                                        final_path=report_path, now=now)
                elif report_path is not None and report_path.exists():
                    conn.execute(
                        "UPDATE improvement_runs SET report_state='published' "
                        "WHERE id=?", (row["id"],))
                    conn.commit()
                else:
                    self._fail_report(conn, run_id=row["id"], now=now,
                                      reason="missing_temp_and_final")
            elif row["report_state"] == "published":
                if report_path is None or not report_path.exists():
                    self._fail_report(conn, run_id=row["id"], now=now,
                                      reason="missing:published_final_absent")

    # 10.10 節キーホワイトリスト
    _BACKTEST_ROW_KEYS = (
        "scope", "plugin_ref", "content_hash", "kind", "pair", "timeframe",
        "source", "base_interval", "params", "period", "metrics", "settings_hash", "core_commit",
        "initial_balance", "now")
    _ANALYSIS_ROW_KEYS = ("params", "trial_count", "source")

    def _persist_ledger_rows(self, conn, *, ledger_entries, now,
                             mission_id: int | None = None,
                             mission_outcome: str) -> list[int]:
        """10.10 Step 3: 台帳から analysis_runs/backtest_runs へ永続化。"""
        from agentic_fx.store import analysis_runs as analysis_runs_store
        from agentic_fx.store import backtest_runs as backtest_runs_store

        analysis_run_ids: list[int] = []
        for entry in ledger_entries:
            summary = entry["result_summary"]
            if "error" in summary:
                self._activity.write(
                    Category.IMPROVE, "ledger_entry_skipped_error",
                    f"mission={mission_id} kind={entry['kind']} "
                    f"error={summary['error']!r}")
        for entry in accepted_entries(ledger_entries):
            summary = entry["result_summary"]
            if entry["kind"] == "run_backtest":
                row_kwargs = {k: summary[k] for k in self._BACKTEST_ROW_KEYS}
                row_kwargs.update({k: summary[k] for k in ("snapshot_id", "inputs_json")
                                   if k in summary})
                if "design_json" in summary:
                    row_kwargs["design_json"] = design_json(summary["design_json"])
                backtest_runs_store.save_harness_run(
                    conn, commit=False, variant="candidate",
                    mission_id=mission_id, mission_outcome=mission_outcome,
                    **row_kwargs)
            elif entry["kind"] == "analyze_corr":
                row_kwargs = {k: summary[k] for k in self._ANALYSIS_ROW_KEYS}
                run_id = analysis_runs_store.save(
                    conn, commit=False, now=now, mission_id=mission_id,
                    **row_kwargs)
                analysis_run_ids.append(run_id)
        return analysis_run_ids

    def _archive_failed(self, *, mission_id, artifact_hash, reason) -> None:
        if self._activity is not None:
            self._activity.write(
                Category.IMPROVE, "archive_failed",
                f"mission={mission_id} hash={artifact_hash} reason={reason}")

    def _archive_rows_for_note(self, conn, *, mission_id: int) -> list[dict]:
        """T4 変更点2: note 用の best を、`_persist_ledger_in_tx` の後・
        `finish_improve_mission` の前、**同じ tx 内**で読む。例外は活動記録
        のみで終端を止めない (ブリーフ「テスト」節)。"""
        from agentic_fx.store import candidate_archives as candidate_archives_store
        try:
            return candidate_archives_store.list_by_mission(
                conn, mission_id, evaluated_only=True)
        except Exception as exc:
            if self._activity is not None:
                self._activity.write(
                    Category.IMPROVE, "best_candidate_lookup_failed",
                    f"mission={mission_id} reason="
                    f"{type(exc).__name__}:{str(exc)[:300]}")
            return []

    @staticmethod
    def _best_note_suffix(best: dict | None) -> str:
        """T4 変更点2: note の `last_result` 末尾に付ける
        ` best=<name>@<hash8> pf=<pf> dd=<dd> archive=<archive_path>`。
        `best` が `None` なら空文字 (何も付けない)。"""
        label = _best_label(best)
        if label is None:
            return ""
        archive = best.get("archive_path") or "-"
        return f" best={label} archive={archive}"

    def _append_archive_index(self, ctx, *, status: str, rows: list[dict],
                              now: datetime) -> None:
        """T4 変更点3: `plugins/_archive/INDEX.md` に 1 mission 1 行を
        追記する。呼び出し元が `rows` (0 件でないことを確認済み) を渡す。"""
        index_path = self._root / "plugins" / "_archive" / "INDEX.md"
        index_path.parent.mkdir(parents=True, exist_ok=True)
        best = best_candidate(rows)
        label = _best_label(best)
        best_cell = f"best={label}" if label is not None else "-"
        archive_cell = "-"
        if best is not None:
            archive_cell = best.get("archive_path") or "-"
        line = (f"| {now.isoformat()} | mission {ctx.mission_id} | {status} "
                f"| candidates={len(rows)} | {best_cell} | {archive_cell} |\n")
        marker = f"| mission {ctx.mission_id} |"
        # codex 1 周目 (T3+T4) Important 1 (2026-09-11): 「1 mission 1 行」を
        # プロセス内 lock で守る — 外部補償の二重呼び出しは同 mission を
        # 2 回通り、並行 slot の初回終端は双方が「ファイル無し」を観測して
        # ヘッダを重複させていた。lock 内で既出 mission を確認して skip。
        with self._archive_index_lock:
            is_new = not index_path.exists()
            if not is_new:
                with open(index_path, "r") as fh:
                    if any(marker in existing for existing in fh):
                        return
            with open(index_path, "a") as fh:
                if is_new:
                    # approval-quality 設計書 §B (2026-09-12、
                    # [archive-index-naming]): この見出しは「終端ログ」で
                    # あって承認可否の目録ではない旨を明記する — approval
                    # 終端 (T-B で追加) も 1 行だけ載るため、この一覧に
                    # 無いことは「未承認」を意味しない。GC はこのファイルを
                    # 更新しない。承認済み候補の正 (authoritative source)
                    # は `candidate_archives` 表と `approval_requests` 表。
                    fh.write(
                        "終端ログ (GC 非対象)。承認可否の目録ではない。"
                        "承認済み候補の正は `candidate_archives` 表と "
                        "`approval_requests` 表である。\n\n")
                    fh.write(
                        "| date | mission | status | candidates | best | "
                        "archive |\n")
                    fh.write("| --- | --- | --- | --- | --- | --- |\n")
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())

    def _settle_ledger_after_commit(self, conn, *, ctx, ledger_ids,
                                    outcome: str, now: datetime) -> None:
        """外側 commit 成功後の共通処理: ledger の終端状態 (保存結果で決める)
        と INDEX.md (`status` = `mission_outcome` と同じ語)。10 箇所の複製を
        1 本に (/code-review 2 周目 CR9、2026-09-11)。"""
        if ledger_ids is None:
            ctx.ledger.mark_persist_failed()
        else:
            ctx.ledger.mark_persisted()
        self._write_archive_index_safe(conn, ctx=ctx, status=outcome, now=now)

    def _write_archive_index_safe(self, conn, *, ctx, status: str,
                                  now: datetime) -> None:
        """T4 変更点3: 終端 tx の**外側 commit 成功後**に呼ぶ。行 0 件の
        mission は書かない。`OSError` (readonly dir 等) を含むあらゆる
        例外は `archive_index_failed` activity にして終端を壊さない
        (ブリーフ「変更点」3・「テスト」節)。"""
        from agentic_fx.store import candidate_archives as candidate_archives_store
        try:
            rows = candidate_archives_store.list_by_mission(
                conn, ctx.mission_id, evaluated_only=True)
            if not rows:
                return
            self._append_archive_index(ctx, status=status, rows=rows, now=now)
        except Exception as exc:
            if self._activity is not None:
                self._activity.write(
                    Category.IMPROVE, "archive_index_failed",
                    f"mission={ctx.mission_id} reason="
                    f"{type(exc).__name__}:{str(exc)[:300]}")

    @staticmethod
    def _write_archive_tmp(archive_tmp: Path, *, plugin_py: bytes,
                           config_yaml: bytes, test_plugin: bytes,
                           metadata: dict) -> None:
        """archive の中身を tmp ディレクトリに書き、読み取り専用にして
        fsync する。run_backtest の archive と最終 artifact の archive が
        同じ手順を使う。公開 (rename) は呼び出し側が行う。"""
        from agentic_fx.plugin.version_store import _fsync_dir, _write_ro_file
        archive_tmp.mkdir(parents=True, mode=0o700)
        _write_ro_file(archive_tmp / "plugin.py", plugin_py)
        _write_ro_file(archive_tmp / "config.yaml", config_yaml)
        _write_ro_file(archive_tmp / "test_plugin.py", test_plugin)
        _write_ro_file(archive_tmp / "meta.json",
                       json.dumps(metadata, sort_keys=True).encode())
        _fsync_dir(archive_tmp)
        os.chmod(archive_tmp, 0o500)
        _fsync_dir(archive_tmp.parent)

    @staticmethod
    def _publish_dir_noreplace(src: Path, dst: Path) -> None:
        """`renameat2(RENAME_NOREPLACE)` で src を dst へ原子的に公開する。
        dst に何かがあれば (空 dir・ファイル・symlink・非空 dir のいずれも)
        `FileExistsError`。renameat2 が使えない環境は `OSError(ENOSYS)` で
        失敗させ、置換する rename へは落とさない。"""
        if not sys.platform.startswith("linux"):
            raise OSError(errno.ENOSYS, "renameat2_unavailable", str(dst))
        libc = ctypes.CDLL(None, use_errno=True)
        try:
            renameat2 = libc.renameat2
        except AttributeError:
            raise OSError(errno.ENOSYS, "renameat2_unavailable",
                          str(dst)) from None
        renameat2.restype = ctypes.c_int
        renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                              ctypes.c_char_p, ctypes.c_uint]
        ctypes.set_errno(0)
        rc = renameat2(_AT_FDCWD, os.fsencode(str(src)), _AT_FDCWD,
                       os.fsencode(str(dst)), _RENAME_NOREPLACE)
        if rc == 0:
            return
        err = ctypes.get_errno()
        if err == errno.EEXIST:
            raise FileExistsError(err, os.strerror(err), str(dst))
        raise OSError(err, os.strerror(err), str(dst))

    @staticmethod
    def _set_aside_stale(final_path: Path, artifact_hash: str) -> Path:
        """壊れた先着を `.stale-<hash>-<uuid>` へ置換せずに退避する。名前が
        衝突したら新しい uuid で最大 3 回。全部衝突したら FileExistsError。"""
        for _ in range(3):
            aside = final_path.parent / f".stale-{artifact_hash}-{uuid.uuid4()}"
            try:
                ImproveLoop._publish_dir_noreplace(final_path, aside)
                return aside
            except FileExistsError:
                continue
        raise FileExistsError(errno.EEXIST, "stale_name_collision",
                              str(final_path))

    @staticmethod
    def _verify_archive_dir(path: Path, artifact_hash: str) -> None:
        """公開済みの archive が通常のディレクトリで、3 ファイルから再計算した
        artifact_hash が一致することを確かめる。外れたら ValueError / OSError。"""
        from agentic_fx.plugin.version_store import artifact_hash_bytes
        if path.is_symlink() or not path.is_dir():
            raise ValueError("final_not_regular_directory")
        actual = artifact_hash_bytes(
            (path / "plugin.py").read_bytes(),
            (path / "config.yaml").read_bytes(),
            (path / "test_plugin.py").read_bytes())
        if actual != artifact_hash:
            raise ValueError(f"hash_mismatch:{actual}")

    @staticmethod
    def _remove_archive_tmp(path: Path) -> None:
        import shutil
        from agentic_fx.plugin.version_store import chmod_tree_writable
        chmod_tree_writable(path)
        shutil.rmtree(path, ignore_errors=True)

    def _remove_created_archive(self, relative: "str | None") -> None:
        """この呼び出しが新規に作った提出 archive dir を消す。
        `plugins/_archive/<mission>/<hash>` の形の、symlink でない実 dir だけ。"""
        if not relative:
            return
        import shutil
        from agentic_fx.plugin.version_store import chmod_tree_writable
        try:
            archive_root = (self._root / "plugins" / "_archive").resolve()
            target = self._root / relative
            if os.path.islink(target) or not target.is_dir():
                return
            if os.path.islink(target.parent):
                return
            resolved = target.resolve()
            if resolved.parent.parent != archive_root:
                return
            chmod_tree_writable(resolved)
            shutil.rmtree(resolved, ignore_errors=True)
        except OSError:
            _log.warning("created archive cleanup failed: %s", relative,
                         exc_info=True)

    def _publish_archives(self, conn, *, ctx, now,
                          mission_outcome: str) -> None:
        from agentic_fx.plugin.version_store import _fsync_dir
        from agentic_fx.store import candidate_archives

        for entry in accepted_entries(ctx.ledger.entries()):
            if entry["kind"] != "run_backtest":
                continue
            summary = entry["result_summary"]
            archive_tmp = summary.get("archive_tmp")
            artifact_hash = summary.get("artifact_hash")
            if not archive_tmp or not artifact_hash:
                continue
            tmp_path = Path(archive_tmp)
            final_path = self._root / "plugins" / "_archive" / str(
                ctx.mission_id) / artifact_hash
            published = False
            if tmp_path.exists():
                final_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    self._publish_dir_noreplace(tmp_path, final_path)
                    _fsync_dir(final_path.parent)
                    published = True
                except FileExistsError:
                    self._remove_archive_tmp(tmp_path)
                except OSError as exc:
                    self._archive_failed(
                        mission_id=ctx.mission_id,
                        artifact_hash=artifact_hash,
                        reason=f"{type(exc).__name__}:{str(exc)[:300]}")
                    continue
            if not published:
                try:
                    self._verify_archive_dir(final_path, artifact_hash)
                    published = True
                except (OSError, ValueError) as exc:
                    self._archive_failed(
                        mission_id=ctx.mission_id, artifact_hash=artifact_hash,
                        reason=f"{type(exc).__name__}:{str(exc)[:300]}")
                    continue
            relative_path = final_path.relative_to(self._root).as_posix()
            from agentic_fx.plugin.logic_identity import identity_of_dir
            logic_hash, family_key = identity_of_dir(
                final_path, name=entry["params"]["name"])
            candidate_archives.insert(
                conn, mission_id=ctx.mission_id,
                name=entry["params"]["name"],
                content_hash=summary["content_hash"],
                artifact_hash=artifact_hash, archive_path=relative_path,
                pair=summary["pair"],
                metrics=agent_metrics(summary["metrics"]),
                now=now,
                logic_hash=logic_hash, family_key=family_key,
                commit=False)

    def _write_indicator_cache_activity(self, ctx, verdict) -> None:
        """fixture cache の生成本数と GC の掃除しきれなかった本数 (技術ログ)。"""
        report = getattr(verdict, "indicator_report", None)
        if (report is None or self._activity is None
                or not (report.built or report.gc_removed
                       or report.gc_skipped)):
            return
        self._activity.write(
            Category.IMPROVE, "indicator_cache",
            f"mission={ctx.mission_id} built={report.built} "
            f"gc_removed={report.gc_removed} gc_skipped={report.gc_skipped}")

    def _write_indicator_partner_activity(self, ctx, verdict) -> None:
        """比較相手から外した配備済み indicator の名前と理由 (技術ログ)。"""
        report = getattr(verdict, "indicator_report", None)
        if report is None or self._activity is None:
            return
        for partner, detail in report.unavailable:
            self._activity.write(
                Category.IMPROVE, "indicator_partner_unavailable",
                f"mission={ctx.mission_id} partner={partner} detail={detail}")

    @staticmethod
    def _with_relation(candidate: "_FinalCandidate | None", verdict, ctx
                       ) -> "_FinalCandidate | None":
        """類似・重複の相手のうち配備済みの名前だけを kind とともに台帳に残す。"""
        similar_to = getattr(verdict, "similar_to", ())
        if candidate is None or not similar_to:
            return candidate
        deployed = {m.name for m in ctx.inventory.inventory.metas}
        seen: set[tuple[str, str]] = set()
        relation: list[dict[str, str]] = []
        for row in similar_to:
            key = (row["kind"], row["name"])
            if row["name"] in deployed and key not in seen:
                seen.add(key)
                relation.append({"kind": row["kind"], "name": row["name"]})
        return dataclass_replace(candidate, relation=tuple(relation))

    def _final_candidate(self, candidate_dir: Path, *, name: str,
                         content_hash: str | None,
                         artifact_hash: str | None) -> _FinalCandidate | None:
        """終端に至った時点の staging の bytes から最終 artifact の材料を作る。
        hash が取れていない (最終 bytes を確定できない) ときは None。
        staging を消す前に呼ぶ。"""
        if not content_hash or not artifact_hash:
            return None
        from agentic_fx.plugin.logic_identity import read_identity
        logic_hash, family_key, config = read_identity(
            candidate_dir, name=name)
        pair = None
        if config is not None and config.get("kind") == "strategy":
            pairs = config.get("pairs")
            if isinstance(pairs, list) and pairs:
                pair = str(pairs[0])
        return _FinalCandidate(
            name=name, content_hash=content_hash, artifact_hash=artifact_hash,
            pair=pair, logic_hash=logic_hash, family_key=family_key,
            candidate_dir=candidate_dir)

    def _snapshot_final_archive(self, candidate: _FinalCandidate, *,
                                mission_id: int,
                                now) -> "tuple[str | None, bool]":
        """run_backtest と同じ手順 (tmp に書いて rename) で、staging の最終
        bytes から archive を作る。戻り値は (相対パス, この呼び出しが作ったか)。
        作れなければ (None, False) で activity に残す。作成の事実は最後の
        rename が成功したかどうかだけで決め、事前の存在確認には頼らない。
        書き込み tx の外で呼ぶ。呼び出し側が、後で降格・rollback したときに
        作成した dir だけを `_remove_created_archive` で消す。
        同名の dir が既にあるときは中身の hash を再計算し、一致するものだけを
        採用する。一致しないものは `.stale-*` に退避して作り直す。"""
        from agentic_fx.plugin.version_store import (
            _fsync_dir, artifact_hash_bytes,
        )
        final_path = (self._root / "plugins" / "_archive" / str(mission_id)
                      / candidate.artifact_hash)
        relative = final_path.relative_to(self._root).as_posix()
        archive_tmp = final_path.parent / (
            f".tmp-{candidate.artifact_hash}-{uuid.uuid4()}")
        try:
            if candidate.candidate_dir is None:
                raise ValueError("no_candidate_dir")
            plugin_py = (candidate.candidate_dir / "plugin.py").read_bytes()
            config_yaml = (candidate.candidate_dir / "config.yaml").read_bytes()
            test_plugin = (candidate.candidate_dir
                           / "test_plugin.py").read_bytes()
            if artifact_hash_bytes(plugin_py, config_yaml,
                                   test_plugin) != candidate.artifact_hash:
                raise ValueError("staging_changed")
            if os.path.lexists(final_path):
                try:
                    self._verify_archive_dir(final_path, candidate.artifact_hash)
                    return relative, False
                except (OSError, ValueError):
                    self._set_aside_stale(final_path, candidate.artifact_hash)
            self._write_archive_tmp(
                archive_tmp, plugin_py=plugin_py, config_yaml=config_yaml,
                test_plugin=test_plugin, metadata={
                    "name": candidate.name,
                    "content_hash": candidate.content_hash,
                    "artifact_hash": candidate.artifact_hash,
                    "pair": candidate.pair, "metrics": {},
                    "created_at": now.isoformat(),
                })
            for attempt in (1, 2):
                try:
                    self._publish_dir_noreplace(archive_tmp, final_path)
                    break
                except FileExistsError:
                    # 別の実行者が先に宛先へ何かを置いた。正当な archive なら
                    # 自分の tmp は捨てて再利用する (所有はしない)。壊れた
                    # 先着は退避して、もう一度だけ公開を試みる。
                    try:
                        self._verify_archive_dir(
                            final_path, candidate.artifact_hash)
                    except (OSError, ValueError):
                        if attempt == 2:
                            raise
                        self._set_aside_stale(
                            final_path, candidate.artifact_hash)
                        continue
                    self._remove_archive_tmp(archive_tmp)
                    return relative, False
            _fsync_dir(final_path.parent)
        except Exception as exc:
            if archive_tmp.exists():
                self._remove_archive_tmp(archive_tmp)
            self._archive_failed(
                mission_id=mission_id, artifact_hash=candidate.artifact_hash,
                reason=f"{type(exc).__name__}:{str(exc)[:300]}")
            return None, False
        return relative, True

    def _final_archive_row_exists(self, conn, *, mission_id: int,
                                  artifact_hash: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM candidate_archives WHERE mission_id=? "
            "AND artifact_hash=?", (mission_id, artifact_hash)
        ).fetchone() is not None

    def _ensure_final_archive_row(self, conn, *, mission_id: int,
                                  candidate: _FinalCandidate, now,
                                  archive_path: str | None = None) -> int:
        """最終 artifact の行を返す。同じ `(mission_id, artifact_hash)` の行が
        あれば再利用し、無ければ作る。archive_path は提出する候補だけが、
        tx の外で作った archive の相対パスを渡す。tx の中はファイルを触らない。"""
        from agentic_fx.store import candidate_archives as archives_store
        existing = conn.execute(
            "SELECT id FROM candidate_archives WHERE mission_id=? "
            "AND artifact_hash=?",
            (mission_id, candidate.artifact_hash)).fetchone()
        if existing is not None:
            return existing["id"]
        return archives_store.insert(
            conn, mission_id=mission_id, name=candidate.name,
            content_hash=candidate.content_hash,
            artifact_hash=candidate.artifact_hash, archive_path=archive_path,
            pair=candidate.pair, metrics={}, now=now,
            logic_hash=candidate.logic_hash, family_key=candidate.family_key,
            relation=list(candidate.relation), commit=False)

    def _settle_candidate_in_tx(self, conn, *, ctx,
                                candidate: _FinalCandidate | None,
                                outcome: str, now) -> int | None:
        """提出に至らない終端で、判定した候補の行を作って outcome を確定する。
        終端 tx の中で呼ぶ。記録に失敗しても mission の裁定は落とさず、
        activity に残して行を作らない。"""
        from agentic_fx.store import candidate_archives as archives_store
        if candidate is None:
            return None
        conn.execute("SAVEPOINT candidate_settle")
        try:
            archive_id = self._ensure_final_archive_row(
                conn, mission_id=ctx.mission_id, candidate=candidate, now=now)
            if not archives_store.settle(conn, archive_id, outcome):
                _log.warning(
                    "candidate archive %s was not not_submitted; skip %s",
                    archive_id, outcome)
            conn.execute("RELEASE candidate_settle")
            return archive_id
        except Exception as exc:
            conn.execute("ROLLBACK TO candidate_settle")
            conn.execute("RELEASE candidate_settle")
            if self._activity is not None:
                self._activity.write(
                    Category.IMPROVE, "candidate_settle_failed",
                    f"mission={ctx.mission_id} reason="
                    f"{type(exc).__name__}:{str(exc)[:300]}")
            return None

    @staticmethod
    def _submitted_candidate(payload: dict,
                             final_candidate: "_FinalCandidate | None"
                             ) -> _FinalCandidate:
        """承認 tx に入れる最終 artifact の材料。commit が gate 判定の直後に
        作った材料をそのまま使い、tx の中では staging を読まない。材料が
        無い (最終 hash が取れなかった) ときは payload の hash だけで作る。"""
        if final_candidate is not None:
            return final_candidate
        return _FinalCandidate(
            name=payload["name"], content_hash=payload["content_hash"],
            artifact_hash=payload["artifact_hash"], pair=None,
            logic_hash=None, family_key=None, candidate_dir=None)

    def _persist_ledger_in_tx(self, conn, *, ctx, now,
                              mission_outcome: str) -> list[int] | None:
        conn.execute("SAVEPOINT ledger")
        try:
            # 全 entry を渡す (error entry の `ledger_entry_skipped_error`
            # activity は _persist_ledger_rows 側で維持、行は accepted のみ)。
            ids = self._persist_ledger_rows(
                conn, ledger_entries=ctx.ledger.entries(),
                now=now, mission_id=ctx.mission_id,
                mission_outcome=mission_outcome)
            self._publish_archives(
                conn, ctx=ctx, now=now, mission_outcome=mission_outcome)
            conn.execute("RELEASE ledger")
            return ids
        except Exception as exc:
            conn.execute("ROLLBACK TO ledger")
            conn.execute("RELEASE ledger")
            self._activity.write(
                Category.IMPROVE, "ledger_persist_failed",
                f"mission={ctx.mission_id} reason="
                f"{type(exc).__name__}:{str(exc)[:300]}")
            return None

    def _persist_gate_rows(self, conn, *, gate_rows, now,
                           mission_id: int | None = None,
                           mission_outcome: str) -> list[int]:
        """10.10 Step 3: 親ゲート行を永続化。`mission_outcome` は必須 —
        NULL のまま保存すると `latest_in_sample_metrics` の live 絞り
        (`IS NULL OR 'approval'`) を通り、gate 不合格候補の成績が live 表示
        に出る (/code-review 2 周目 CR1、2026-09-11)。書いた行の id を行と同じ順で返す。"""
        from agentic_fx.store import backtest_runs as backtest_runs_store

        return [
            backtest_runs_store.save_harness_run(
                conn, commit=False, mission_id=mission_id,
                mission_outcome=mission_outcome, **row)
            for row in gate_rows]

    def _compensate_tx2_failure(self, conn, *, ctx, mission_id, run_id,
                                backlog_id, slot_key, now,
                                tool_calls: int | None = None) -> None:
        """10.10 Step 3: Tx-2 失敗時の補償 tx。"""
        prepared = self._prepare_summary(ctx, run_summary.PLAN_NONE)
        conn.execute("BEGIN IMMEDIATE")
        ledger_ids = None
        try:
            ledger_ids = self._persist_ledger_in_tx(
                conn, ctx=ctx, now=now, mission_outcome="commit_failed")
            missions_store.finish_improve_mission(
                conn, mission_id=mission_id, run_id=run_id,
                slot_key=slot_key, mission_status="failed", run_result=None,
                now=now,
                backlog_transition=(
                    {"backlog_id": backlog_id, "status": "observation",
                     "last_result": "commit_failed"}
                    if backlog_id is not None else None),
                notice=NOTICE_APPROVAL_TX_FAILED, tool_calls=tool_calls,
                observation_text=None, output=prepared.output,
                summary=self._close_summary(
                    conn, ctx, prepared, plan=run_summary.PLAN_NONE),
                commit=False)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        if ledger_ids is None:
            ctx.ledger.mark_persist_failed()
        else:
            ctx.ledger.mark_persisted()
        self._activity.write(
            Category.IMPROVE, "improve_commit_failed",
            f"mission_id={mission_id} run_id={run_id}")
        self._write_archive_index_safe(
            conn, ctx=ctx, status="commit_failed", now=now)

    def _check_duplicate_metrics_for_approval(
            self, conn, approval_payload: dict, *,
            inventory: "InventoryBuildResult", staging_dir: Path,
            ) -> _DuplicateDemotion | None:
        """/code-review 2 周目 CR1+CR7 是正 (2026-09-12): `_finalize_success`
        の `BEGIN IMMEDIATE` 内側から呼ぶ質検査 (approval-quality 設計書
        §A)。CR7: `eval_source`/`base_interval`/`content_hash`/`in_sample`
        は `approval_payload` (`_build_approval_payload` が数手前に書いた
        もの) からそのまま読む — `commit()` 側で `self._settings` から
        再導出した throwaway `HistoryDataset` を別途作らない (2 つの導出が
        将来ズレて質検査の絞り込みキーが提出される行と食い違うことを
        構造的に防ぐ)。indicator (`kind != 'strategy'`) は成績
        (trades/pf/avg_r) を持たないため対象外。複数 pair の候補は pair
        ごとに検査し、いずれか 1 pair でも既承認候補と一致すれば候補全体に
        成績一致の警告を付ける (実装時点の未決事項 — 設計書は単一 pair を
        前提にした記述のみで多 pair の合成方針を明示していない)。

        [indicator-consumption-wiring] §2.7(b) (opus I5 / /code-review
        2 周目 CR2 で v1.6 に締め付け、2026-09-18 ユーザー承認):
        再ロックのみの再提出では**自分と同名の承認行だけ**を母集団から
        外して検査する。pin はハーネスの派生値なので「同じ戦略を新しい
        indicator 版に貼り直しただけ」の再提出が**自分の旧版との**成績
        一致で降格されると正式な再ロック経路が塞がる — が、
        `find_matching_approved_metrics` の一致は名前非依存なので、
        「質検査を丸ごと skip」にすると**無関係な別 strategy との**成績
        一致まで見逃してしまい、この検査の目的そのものが再ロック経路
        経由で回避できてしまう。除外は自己一致に限定する。"""
        if approval_payload.get("kind") != "strategy":
            return None
        deployed_dir = self._deployed_dir_for(approval_payload.get("name"),
                                              inventory=inventory)
        candidate_dir = self._candidate_dir_for(approval_payload,
                                                staging_dir=staging_dir)
        # /code-review 2 周目 CR3 是正 (2026-09-18): この判定は
        # `_finalize_success` の `BEGIN IMMEDIATE` の**内側**で走る。
        # `is_relock_transition` は file I/O + YAML/AST parse をするので
        # 一過性の読取失敗 (`.versions` GC race・permission・一時的に
        # 読めない等) で例外を投げうる。無防備だと外側の
        # `except Exception` が `_compensate_tx2_failure` を走らせ、
        # 完了済みの backtest/approval 試行ごと捨ててしまう。
        # `plugin/noop_gate.py:71` の同種呼び出しと**同じ except 集合**で
        # 「再ロックではない」に倒し、通常の質検査へ落とす (fail closed)。
        is_relock = False
        if deployed_dir is not None and candidate_dir is not None:
            try:
                is_relock = is_relock_transition(candidate_dir, deployed_dir,
                                                 inventory.inventory)
            except (OSError, UnicodeError, SyntaxError, yaml.YAMLError):
                is_relock = False
        # CR2 (v1.6): 再ロックなら「自分と同名の承認行」だけを母集団から
        # 外して検査する (skip しない)。非再ロック時は `exclude_name=None`
        # = 従来と同一 SQL・同一母集団。
        exclude_name = approval_payload.get("name") if is_relock else None
        in_sample = approval_payload.get("in_sample") or {}
        eval_source = approval_payload.get("eval_source")
        eval_base_interval = approval_payload.get("base_interval")
        for pair, pair_metrics in in_sample.items():
            duplicate_of = self._check_duplicate_metrics(
                conn, content_hash=approval_payload.get("content_hash"),
                pair=pair, variant="candidate", source=eval_source,
                base_interval=eval_base_interval, metrics=pair_metrics,
                exclude_name=exclude_name)
            if duplicate_of is not None:
                return _DuplicateDemotion(content_hash=duplicate_of, pair=pair)
        return None

    def _load_quality_population(self, ctx
                                 ) -> "improve_quality.FilePopulation":
        """配備済みと example の比較対象。配備済みは配備ガードを排他で持った
        いまの `plugins/` の live の状態、example は mission に渡した読み取り
        専用 snapshot から作る。"""
        return improve_quality.load_file_population(
            self._root / "plugins", ctx.source_snapshot_dir / "_examples")

    def _check_candidate_quality(
            self, conn, approval_payload: dict, *,
            candidate: _FinalCandidate, mission_id: int,
            file_population: "improve_quality.FilePopulation | None",
            inventory: "InventoryBuildResult", staging_dir: Path,
            ) -> _QualityVerdict:
        """`_finalize_success` の `BEGIN IMMEDIATE` の内側で、段 L
        (`logic_hash` 一致) → 段 F (仮説族一致) → 段 M (成績完全一致) の順に
        比較する。並行 slot の check-then-insert の競合は、この tx の
        書き込みロックで直列化して閉じる。

        見つかった一致は拒否せず、固定語の警告 (`duplicate_logic` /
        `family_match` / `duplicate_metrics`) と人間専用の照合先として返し、
        承認依頼に載せる。比較は累積し、読めなかった母集団・候補の identity の
        欠落は警告 `comparison_unavailable` にして、独立にできる比較を続ける。

        - 段 L: 別名の配備済み・example・却下済み・降格済みなどと一致したとき。
          配備済みの同名旧版との一致は更新として数えない。
        - 段 F: 配備済みの別名と仮説族が一致したとき。同名は更新。
        - 段 M: 承認依頼のある過去の候補と成績が一致したとき。

        比較対象のファイル群が無い呼び出し (単体の直接呼び出し) では段 L・F を
        行わず、段 M だけを行う。比較対象があるのに候補の staging が無いときは
        質検査の不能として `gate_failed` にする。"""
        warnings: list[str] = []
        matches: list[dict[str, str]] = []

        def warn(code: str) -> None:
            if code not in warnings:
                warnings.append(code)

        def unavailable(reason: str) -> None:
            warn("comparison_unavailable")
            self._note_quality_unavailable(mission_id, reason)

        if file_population is not None:
            if candidate.candidate_dir is None:
                return self._quality_unavailable(
                    mission_id, "candidate_dir_missing",
                    code="comparison_base_unavailable")
            if candidate.logic_hash is None:
                unavailable("candidate_identity_unavailable")
            archive = None
            try:
                archive = improve_quality.load_archive(
                    conn, mission_id=mission_id)
            except (sqlite3.Error, ValueError, OSError) as exc:
                unavailable(f"archive_read_failed:{type(exc).__name__}")
            deployed = examples = None
            if file_population.examples_unavailable is not None:
                unavailable(file_population.examples_unavailable)
            else:
                examples = file_population.examples
            if file_population.deployed_unavailable is not None:
                unavailable(file_population.deployed_unavailable)
            else:
                try:
                    deployed, drift, deployed_reason = (
                        improve_quality.deployed_from_live(
                            conn, file_population))
                except (sqlite3.Error, ValueError, OSError) as exc:
                    deployed, drift, deployed_reason = None, [], (
                        f"deploy_state_read_failed:{type(exc).__name__}")
                if deployed_reason is not None:
                    deployed = None
                    unavailable(deployed_reason)
                else:
                    if drift is None:
                        self._write_quality_activity(
                            "quality_population_drift_unreadable",
                            f"mission={mission_id}", mission_id)
                    for drifted in drift or ():
                        self._write_quality_activity(
                            "quality_population_drift",
                            f"mission={mission_id} name={drifted}", mission_id)
            populations = tuple(
                population for population in (deployed, examples, archive)
                if population is not None)
            for population in populations:
                for skipped in population.skipped:
                    self._write_quality_activity(
                        "quality_row_skipped",
                        f"mission={mission_id} row={skipped}", mission_id)
            if populations and improve_quality.base_unavailable(*populations):
                unavailable("no_usable_comparison_row")
                populations = ()
                deployed = None
            if populations and candidate.logic_hash is not None:
                duplicate = improve_quality.find_duplicate_logic(
                    name=candidate.name, kind=approval_payload.get("kind"),
                    logic_hash=candidate.logic_hash,
                    populations=populations,
                    deployed_known=deployed is not None)
                if duplicate is not None:
                    warn("duplicate_logic")
                    matches.append({"kind": "logic", "source": duplicate.source,
                                    "name": duplicate.name})
            if deployed is not None:
                same_family = improve_quality.find_same_family(
                    name=candidate.name, kind=approval_payload.get("kind"),
                    family_key=candidate.family_key,
                    deployed=deployed)
                if same_family is not None:
                    warn("family_match")
                    matches.append({"kind": "family", "source": "deployed",
                                    "name": same_family.name})
        metrics_dup = self._check_duplicate_metrics_for_approval(
            conn, approval_payload, inventory=inventory,
            staging_dir=staging_dir)
        if metrics_dup is not None:
            warn("duplicate_metrics")
            matches.append({"kind": "metrics", "source": "archive",
                            "content_hash": metrics_dup.content_hash,
                            "pair": metrics_dup.pair})
        return _QualityVerdict(
            warnings=tuple(warnings), matches=tuple(matches))

    @staticmethod
    def _quality_rejection(outcome: str, *, detail: str, code: str,
                           ) -> _QualityVerdict:
        """agent 面の reason は固定語彙だけ。"""
        return _QualityVerdict(
            outcome=outcome, reason="not_submitted", detail=detail, code=code)

    def _quality_unavailable(self, mission_id: int, reason: str, *,
                             code: str) -> _QualityVerdict:
        """比較の根拠が作れなかった: 原因は activity にだけ残し、agent 面には
        固定語彙の `gate_failed` を返す。"""
        self._note_quality_unavailable(mission_id, reason)
        return self._quality_rejection(
            "gate_failed", detail="comparison_base_unavailable", code=code)

    def _note_quality_unavailable(self, mission_id: int, reason: str) -> None:
        self._write_quality_activity(
            "quality_check_unavailable",
            f"mission={mission_id} reason={reason}", mission_id)

    def _write_quality_activity(self, event: str, summary: str,
                                mission_id: int) -> None:
        if self._activity is not None:
            self._activity.write(
                Category.IMPROVE, event, summary, str(mission_id))

    def _deployed_dir_for(self, name, *, inventory) -> "Path | None":
        """`inventory.phase1_metas` のうち同名 strategy の `meta.path`。
        見つからなければ `None`。"""
        for meta in inventory.phase1_metas:
            if meta.name == name and meta.kind == "strategy":
                return meta.path
        return None

    def _candidate_dir_for(self, approval_payload, *, staging_dir) -> "Path | None":
        """`staging_dir / approval_payload["name"]`。存在しなければ `None`。"""
        if staging_dir is None:
            return None
        candidate_dir = staging_dir / approval_payload.get("name", "")
        return candidate_dir if candidate_dir.is_dir() else None

    def _finalize_success(self, conn, *, mission_id, run_id, backlog_id,
                          slot_key, approval_payload, now,
                          ledger_entries=(), gate_rows=(), ctx=None,
                          tool_calls: int | None = None,
                          final_candidate: "_FinalCandidate | None" = None,
                          file_quality: bool = True,
                          proposals: "tuple | None" = None,
                          ) -> _QualityVerdict | None:
        """10.10 Step 3: Tx-2 本体 (台帳→gate→approval→finish)。

        戻り値: 質検査 (段 L・F・M) が比較の根拠を作れず候補を拒否したとき
        (`gate_failed`) は `_QualityVerdict` を返す (この場合、内側 tx は既に
        rollback 済み — 呼び出し元 `commit()` が observation 経路へ再ルート
        する)。類似・比較不能の警告は承認依頼に載せて進み、approval 終端では
        `None` を返す。

        `file_quality=False` は配備済み・example のファイルを比較対象にしない
        単体テスト用の明示指定 (段 M だけを行う)。実 run は常に True。"""
        from agentic_fx.store import approvals as approvals_store
        from agentic_fx.store import missions as missions_store

        packed_proposals = strategy_proposals.pack(proposals)
        # persist_ctx は `BEGIN IMMEDIATE` の**前**に束縛する — 中で BEGIN が
        # 例外 (ロック競合) を出すと外側 except の `_compensate_tx2_failure(
        # ctx=persist_ctx)` が UnboundLocalError になり補償が静かに飛ぶ
        # (ローカル T3 1 周目 申し送り、2026-09-10)。
        guard_stack = contextlib.ExitStack()
        if ctx is None:
            class _EntriesView:
                def entries(self):
                    return list(ledger_entries)
                def mark_persisted(self):
                    return None
                def mark_persist_failed(self):
                    return None
                def mark_discarded(self):
                    return None
            from types import SimpleNamespace
            persist_ctx = SimpleNamespace(
                mission_id=mission_id, ledger=_EntriesView())
        else:
            persist_ctx = ctx
        try:
            # 提出する候補の archive は書き込み tx の前に作る (tx の中でファイルを
            # 触らない)。この呼び出しが新規に作った dir だけを覚えておき、
            # 質検査で降格したとき・tx が戻ったときに消す (既存の dir は触らない)。
            submitted = self._submitted_candidate(
                approval_payload, final_candidate)
            submitted_archive_path = None
            created_archive_path = None
            if not self._final_archive_row_exists(
                    conn, mission_id=mission_id,
                    artifact_hash=submitted.artifact_hash):
                submitted_archive_path, created = self._snapshot_final_archive(
                    submitted, mission_id=mission_id, now=now)
                if submitted_archive_path is not None and created:
                    created_archive_path = submitted_archive_path
            # 配備済み・example の比較対象は、書き込みロックを持つ前にファイル
            # から組み立てる (tx の中ではファイルを触らない)。
            # 母集団の確定から最終行の commit まで、配備操作と排他になる
            # (取得順はガード → DB。配備操作側も同じ順)。
            file_population = None
            if ctx is not None and file_quality:
                from agentic_fx.plugin import switch as plugin_switch
                try:
                    guard_stack.enter_context(plugin_switch.deploy_guard(
                        self._root / "plugins", exclusive=True,
                        deadline=time.monotonic()
                        + improve_quality.DEPLOY_GUARD_TIMEOUT_S))
                except (plugin_switch.PluginBusyError, OSError) as exc:
                    self._remove_created_archive(created_archive_path)
                    return self._quality_unavailable(
                        mission_id,
                        f"deploy_guard_unavailable:{type(exc).__name__}",
                        code="comparison_base_unavailable")
                file_population = self._load_quality_population(ctx)
            prepared = self._prepare_summary(
                persist_ctx, run_summary.PLAN_SUBMITTED)
            try:
                conn.execute("BEGIN IMMEDIATE")
            except BaseException:
                self._remove_created_archive(created_archive_path)
                raise
            try:
                # /code-review 2 周目 CR1 是正 (2026-09-12): 質検査は
                # `_persist_ledger_in_tx` (→ `_publish_archives` が
                # `os.rename` でファイルシステムへ副作用を及ぼす) より前、
                # かつ `BEGIN IMMEDIATE` の内側で行う。ファイルシステムの
                # 変更はトランザクショナルでない (rollback で戻せない) ため、
                # 何か書く前でなければ「ヒットしたら安全に降格して戻る」が
                # 成立しない。WAL の `BEGIN IMMEDIATE` は書き込みロックの
                # 直列化なので、並行 slot の 2 本目はここで待たされ、1 本目
                # の commit 後のスナップショットを読む — bare SELECT だった
                # 旧位置 (`commit()` 内、gate 通過直後) の check-then-insert
                # レースを閉じる。
                # [indicator-consumption-wiring] T5b Step 5-5c: T5a 完了後は
                # `prepare()` が常に非空の `ctx.inventory` を書き込むため
                # `ctx.inventory` を直渡しする (`_inventory_for_gate`
                # フォールバックは削除 — 到達不能な死にコードだった)。
                # `ctx is None` はテスト専用の直接呼び出し経路
                # (`_finalize_success` を単体で呼ぶ既存テストが `ctx` を
                # 省略する) — その場合だけ空 inventory を作る
                # (`_empty_inventory_result`、`staging_dir=None` でも安全)。
                # 評価の後に履歴が直されていたら、依頼を作らず評価し直しに回す
                evaluated = approval_payload.get("history_epoch")
                if evaluated is not None and evaluated != history_epoch(conn):
                    conn.rollback()
                    self._remove_created_archive(created_archive_path)
                    return self._quality_rejection(
                        "gate_failed", detail="history_repaired",
                        code="history_repaired")
                verdict = self._check_candidate_quality(
                    conn, approval_payload, candidate=submitted,
                    mission_id=mission_id,
                    file_population=file_population,
                    inventory=(ctx.inventory if ctx is not None
                              else _empty_inventory_result(
                                  self._root / "plugins")),
                    staging_dir=(ctx.staging_dir if ctx is not None else None))
                if verdict.outcome is not None:
                    conn.rollback()
                    self._remove_created_archive(created_archive_path)
                    return verdict
                # precheck 2026-08-23 wave3: RW4 — mission_id (= ctx.mission_id、
                # commit() が渡すローカル引数) を台帳/親ゲート両方の永続化へ
                # 転送する。Task 12 の `WHERE mission_id=?` assert が読む列。
                analysis_run_ids = self._persist_ledger_in_tx(
                    conn, ctx=persist_ctx, now=now,
                    mission_outcome="approval")
                if analysis_run_ids is None:
                    raise RuntimeError("approval ledger persistence failed")
                written = self._persist_gate_rows(
                    conn, gate_rows=gate_rows, now=now, mission_id=mission_id,
                    mission_outcome="approval")
                approval_payload = dict(approval_payload)
                if gate_rows:
                    run_ids = backtest_runs.run_ids_of(gate_rows, written)
                    approval_payload["run_ids"] = run_ids
                    strategy_proposals.save(conn, run_ids["in_sample"], packed_proposals)
                approval_payload["analysis_run_ids"] = analysis_run_ids
                # 比較で見つかった類似・比較不能は、承認依頼を作る前に完成した
                # payload へ書く (作成後は書き換えない)。
                approval_payload.update(improve_quality.quality_payload_fields(
                    approval_payload, verdict.warnings, verdict.matches))
                # 提出する候補の行を承認依頼の直前に必ず作り、不変の id を
                # payload に入れる (作成後は変えない)。
                from agentic_fx.store import candidate_archives as archives_store
                candidate_archive_id = self._ensure_final_archive_row(
                    conn, mission_id=mission_id, candidate=submitted,
                    now=now, archive_path=submitted_archive_path)
                if not archives_store.settle(
                        conn, candidate_archive_id, "pending",
                        add_flags=verdict.flags):
                    raise RuntimeError(
                        f"candidate archive {candidate_archive_id} was not "
                        "not_submitted; cannot submit")
                approval_payload["candidate_archive_id"] = candidate_archive_id
                accepted = accepted_entries(ledger_entries)
                approval_payload["analysis_call_count"] = sum(
                    1 for e in accepted if e["kind"] == "analyze_corr")
                approval_payload["trial_count"] = sum(
                    e["trial_count"] for e in accepted)
                # 親の事実の収集は読み取りと dict の組み立てだけで書き込みを
                # しない。続行するのは入力の形の不一致 (FactsError) だけで、
                # 固定の印を残して承認依頼を作る。それ以外の例外 (DB 失敗を
                # 含む) は外へ伝え、補償経路に入る。
                try:
                    approval_payload.update(
                        approval_facts.build_facts_payload(
                            conn, run_id=run_id, backlog_id=backlog_id,
                            accepted_entries=accepted,
                            submitted_content_hash=approval_payload.get(
                                "content_hash"),
                            selection_rationale=approval_payload.get(
                                "selection_rationale"),
                            summary=approval_payload.get("summary")))
                except approval_facts.FactsError:
                    _log.warning("approval facts not built for mission_id=%s",
                                 mission_id, exc_info=True)
                    approval_payload.update(
                        approval_facts.collection_failed_payload())
                approval_id = approvals_store.create(
                    conn, kind="plugin", payload=approval_payload, now=now,
                    commit=False)
                missions_store.finish_improve_mission(
                    conn, mission_id=mission_id, run_id=run_id,
                    slot_key=slot_key, mission_status="completed",
                    run_result="approval", now=now, approval_id=approval_id,
                    backlog_transition={
                        "backlog_id": backlog_id, "status": "selected",
                        "last_result": approval_pending_last_result(
                            approval_id,
                            approval_payload.get("gate_warnings") or (),
                            next((m.get("name") for m in verdict.matches
                                  if m["kind"] == "family"), None))},
                    notice=NOTICE_SUBMITTED, tool_calls=tool_calls,
                    observation_text=None, output=prepared.output,
                    summary=self._close_summary(
                        conn, persist_ctx, prepared,
                        plan=run_summary.PLAN_SUBMITTED, candidate=submitted,
                        archive_id=candidate_archive_id),
                    commit=False)
                conn.commit()
            except BaseException:
                conn.rollback()
                self._remove_created_archive(created_archive_path)
                raise
            # 母集団に依存するのは commit までで、以降の処理は別 slot を
            # 待たせないよう排他ガードを先に放す。
            guard_stack.close()
            # 成功系 activity は commit 成功後に書く (1 周目 F2、3 モデル
            # 一致): tx 前に書くと rollback しても「成功」が activity に残る。
            # 失敗系が tx 前に書くのは痕跡を残す意図で、成功系とは逆。
            # 2 周目 R2-1: try の外に置き `_finalize_report_or_observation` と
            # 対称にする (write は非送出契約だが、万一の例外で commit 済みの
            # 成功を補償経路が failed に上書きしないよう構造で保証)。
            if self._activity is not None:
                self._activity.write(
                    Category.IMPROVE, "approval_requested",
                    f"mission={mission_id} backlog={backlog_id} "
                    f"plugin={approval_payload['name']} "
                    f"approval={approval_id}{_tool_calls_suffix(tool_calls)}",
                    str(mission_id))
                if verdict.warnings:
                    self._write_quality_activity(
                        "quality_warned",
                        f"mission={mission_id} approval={approval_id} "
                        f"warnings={','.join(verdict.warnings)}", mission_id)
                for match in verdict.matches:
                    self._write_quality_activity(
                        "quality_matched",
                        f"mission={mission_id} approval={approval_id} "
                        + " ".join(f"{k}={v}" for k, v in match.items()),
                        mission_id)
            # /code-review 2 周目 CR8 是正 (2026-09-12): `mark_persisted` +
            # `_write_archive_index_safe` の対を素の呼び出しで並べていたが、
            # `_settle_ledger_after_commit` はこの対を 1 本化するために
            # 導入された helper (docstring 参照) — この呼び出し元だけ独自に
            # インライン化していた。`analysis_run_ids` はこの行に到達する
            # 時点で non-None 確定 (数行上の `if analysis_run_ids is None:
            # raise` を通過済み) なので drop-in で置き換えられる。`ctx` は
            # 直接呼び出し (単体テスト) で `None` になりうるため、常に
            # `mission_id`/ledger を持つ `persist_ctx` を渡す
            # (`persist_ctx.ledger` は `ctx is None` のとき no-op
            # `_EntriesView` — 従来の `if ctx is not None:` ガードと等価)。
            self._settle_ledger_after_commit(
                conn, ctx=persist_ctx, ledger_ids=analysis_run_ids,
                outcome="approval", now=now)
        # C6 裁定 (2026-08-28、束D検収 verified-local-round1.md §7、
        # 現状維持): 内側 tx は `except BaseException:` (rollback して
        # 必ず re-raise) だが、この外側の補償トリガーは意図的に
        # `except Exception:` — `KeyboardInterrupt`/`SystemExit`
        # (shutdown) はここを通らず補償 tx を走らせずに呼び出し元へ
        # 素通りする。shutdown 中に新たな tx (補償) を開始するより、
        # 補償を諦めて即座に終了する方が安全という判断 (起動時
        # reconcile が非終端 mission を拾う)。`_compensate_prepare_
        # failure` の外側にも同じ非対称がある (下記参照)。
        except Exception:
            _log.exception("Tx-2 failed for mission_id=%s — running "
                           "compensation", mission_id)
            try:
                self._compensate_tx2_failure(
                    conn, ctx=persist_ctx, mission_id=mission_id, run_id=run_id,
                    backlog_id=backlog_id, slot_key=slot_key, now=now,
                    tool_calls=tool_calls)
            except Exception:
                _log.exception(
                    "compensation itself failed for mission_id=%s — mission "
                    "stays in a non-terminal state, will be picked up by "
                    "startup reconcile", mission_id)
                self._activity.write(
                    Category.IMPROVE, "tx2_compensation_failed",
                    f"mission_id={mission_id} run_id={run_id}")
                if ctx is not None:
                    ctx.ledger.mark_discarded()
        finally:
            guard_stack.close()

    def commit(self, *, mission, ctx, result, now,
              slot_terminalize: bool = True) -> None:
        """`slot_terminalize` (I2b 是正、プラン10 束D round1、ユーザー裁定
        D①、2026-08-28): pre-ready 失敗の巻き戻し (`_handle_pre_ready_
        failure` の `revert_to_reserved`) は `commit()` が呼ばれる**前**に
        完了している。既定 `True` (従来どおり無条件に slot も終端) の
        まま `finish_improve_mission(slot_key=ctx.slot_key, ...)` を呼ぶと、
        `mark_terminal` が status ガード無しの無条件 UPDATE なので、直前
        に revert した `reserved` slot を即座に `failed` へ潰してしまう
        (プラン 9.5 節 RW3 が指した「commit() 内部の reached_running 分岐」
        は実在しなかった — 訂正はプラン文書側で行う)。呼び出し元
        (`ImproveSupervisor._launch_slot`) は pre-ready 失敗を再試行する
        ときだけ `slot_terminalize=False` を渡し、mission/run のみを
        終端して slot には触れない。"""
        owns_conn = False
        conn = getattr(self, "_conn_for_test", None)
        if conn is None:
            conn = self._db_write_conn_factory()
            owns_conn = True
        # 比較の activity は終端 tx の commit 後にだけ出す (途中で失敗して
        # rollback した mission に行を残さない)
        deferred_compare_activity: str | None = None
        try:
            self._freeze_ledger(ctx)                                  # 手順0

            # A4 10 回目 #71 観測 B (2026-09-11): `result.tool_calls`/
            # `.stderr_fatal` は `MissionResult` の新設フィールド
            # (2026-09-11 追加)。`getattr` で読む — 一部テストは duck-typed
            # な独自 Result スタブ (これらの属性を持たない) を渡すため、
            # 直接属性アクセスだと `AttributeError` で既存テストを壊す。
            tool_calls = getattr(result, "tool_calls", None)
            stderr_fatal = getattr(result, "stderr_fatal", None)

            # 終端種別より前 (どの経路へ分岐しても漏れなく書く) に、CLI
            # backend の stderr 既知致命パターン検知を activity へ出す。
            # `stderr_fatal` は CliRunner (claude/codex/opencode) だけが
            # 埋め、LocalRunner の結果では常に None — local backend では
            # 一切書かれない。
            if self._activity is not None and stderr_fatal:
                self._activity.write(
                    Category.IMPROVE, "cli_stderr_fatal",
                    f"mission={ctx.mission_id} "
                    f"backend={self._run_settings(ctx.selection).runner.improve.backend} "
                    f"{stderr_fatal}")

            raw_output = getattr(result, "output", None)
            if isinstance(raw_output, dict):
                ctx.summary_material.output = raw_output

            if result.status != "completed":
                self._finalize_failed_mission(
                    conn, ctx=ctx, result=result, now=now,
                    slot_terminalize=slot_terminalize)
                return

            if is_tool_budget_abort(result.reason):
                # /code-review 2 周目 #2: abort 後の追撃で回収できた completed。
                # 成果は通常どおり処理するが、拒否の嵐があったことを activity に残す。
                self._activity.write(
                    Category.IMPROVE, "tool_budget_abort_recovered",
                    f"mission={ctx.mission_id} reason={str(result.reason)[:500]}")
            output = result.output or {}
            verdict = self._inspect_output(output, ctx, conn=conn)     # 手順1
            if not verdict.ok:
                self._finalize_output_invalid(
                    conn, ctx=ctx, reason=verdict.reason, now=now,
                    tool_calls=tool_calls)
                return

            if output.get("artifact", {}).get("type") == "plugin":
                ctx.summary_material.plugin_name = output["artifact"]["name"]
            selection = self._select_and_bind(conn, output, ctx, now=now)  # 手順2
            if not selection.won:
                # 敗者の出力は中身を見ずに見送る
                ctx.submission.made = False
                self._finalize_loser(
                    conn, ctx=ctx, output=output, now=now,
                    tool_calls=tool_calls)
                return

            artifact = output.get("artifact", {})
            atype = artifact.get("type")
            # gate の合否や report の降格・書込みの失敗にかかわらず、出したことは変わらない
            ctx.submission.made = atype in ("plugin", "report")
            gate_metrics: dict = {}
            approval_payload = None
            gate_rows: list[dict] = []

            # M4 (2026-08-30、codex レビュー Major 4): plugin artifact は
            # 既存の決定論 gate (staging 実体・pytest・hash) が虚偽
            # completed を防げるが、report artifact はモデルの body_md を
            # 実体突合なしでファイル公開し得る。`result.recovered` (段B の
            # timeout/no-output からの session resume 追撃で回収した出力)
            # のときは report を公開せず、既存の observation 終端経路
            # (`_finalize_report_or_observation`) を再利用して降格する。
            # plugin/observation 形は従来どおり (plugin は既存 gate が防衛線)。
            # `proposal_kind == "risk_gate"` は対象外 — このケースは
            # `_prepare_report_if_applicable` が本文書込み前に None を返す
            # ため元々ファイルを公開しない (降格の動機である「実体突合
            # なしでファイル公開し得る」が成立しない) — 対象にすると設計書
            # §4.3 状態表の逐語ラベル `unsupported_in_plan10:risk_gate` を
            # 無条件で書き換えてしまう (実装者裁定 — 挙動差分を実際に
            # ファイル公開しうる経路だけに絞る)。
            if (getattr(result, "recovered", False) and atype == "report"
                    and artifact.get("proposal_kind") != "risk_gate"):
                title = safe_text(str(artifact.get("title", "")))
                # activity は終端 tx より前に書く (`_finalize_failed_
                # mission`/`_finalize_output_invalid` と同じ規律 —
                # [fail-observability] 是正: tx が例外を送出しても降格の
                # 痕跡が activity.log に残るようにする)。
                recovered_artifact = {
                    "type": "observation",
                    "reason": f"title={title} — resume 回収経由のため降格",
                }
                ctx.summary_material.parent_reason = (
                    NOTICE_DEMOTED_RECOVERED.reason_code)
                self._activity.write(
                    Category.IMPROVE, "report_demoted_recovered",
                    f"mission={ctx.mission_id} title={title}")
                self._finalize_report_or_observation(
                    conn, ctx=ctx, backlog_id=selection.backlog_id,
                    report_path=None,
                    artifact=recovered_artifact, now=now,
                    tool_calls=tool_calls,
                    choice=dataclass_replace(
                        _select_observation(recovered_artifact),
                        observation_text=None,
                        notice=NOTICE_DEMOTED_RECOVERED),
                    summary_plan=run_summary.PLAN_DEMOTED)
                return

            if atype == "plugin":
                candidate_dir = ctx.staging_dir / artifact["name"]
                try:
                    gate_verdict = self._run_plugin_gate(              # 手順3
                        candidate_dir, name=artifact["name"],
                        source_snapshot_dir=ctx.source_snapshot_dir,
                        # [indicator-consumption-wiring] T5b Step 5-5c:
                        # `commit()` の `ctx` は常に実 `ImproveRunContext`
                        # (`_inventory_for_gate` フォールバックは撤去)。
                        inventory=ctx.inventory, conn=conn,
                        indicator_duplicate_mode=ctx.indicator_duplicate_mode)
                except indicator_pipeline.IndicatorGateUnavailable as exc:
                    # 環境側の失敗 (sandbox・cache)。候補の良し悪しは未判定なので
                    # 承認を作らず、staging を残して retryable に終端する。
                    self._finalize_gate_sandbox_unavailable(
                        conn, ctx=ctx, backlog_id=selection.backlog_id,
                        sandbox_reason=str(exc), now=now,
                        tool_calls=tool_calls)
                    return
                if getattr(gate_verdict, "code", None) == "sandbox_unavailable":
                    # gate を回せなかった。候補は未判定なので不合格にしない
                    _log.warning("plugin gate could not run (mission=%s): %s", ctx.mission_id,
                                 safe_text(str(gate_verdict.reason)))
                    self._finalize_gate_sandbox_unavailable(
                        conn, ctx=ctx, backlog_id=selection.backlog_id,
                        sandbox_reason=None, now=now, tool_calls=tool_calls)
                    return
                self._write_indicator_cache_activity(ctx, gate_verdict)
                self._write_indicator_partner_activity(ctx, gate_verdict)
                # 最終 artifact の材料は staging を消す前に作る。
                final_candidate = self._final_candidate(
                    candidate_dir, name=artifact["name"],
                    content_hash=gate_verdict.content_hash,
                    artifact_hash=gate_verdict.artifact_hash)
                final_candidate = self._with_relation(
                    final_candidate, gate_verdict, ctx)
                if not gate_verdict.passed:
                    indicator_code = (
                        gate_verdict.code
                        if gate_verdict.code in INDICATOR_LAST_RESULT_CODES
                        else None)
                    self._finalize_gate_failed(
                        conn, ctx=ctx, backlog_id=selection.backlog_id,
                        reason=self._gate_failed_reason(
                            gate_verdict, indicator_code),
                        now=now,
                        tool_calls=tool_calls, candidate=final_candidate,
                        candidate_outcome=(
                            gate_verdict.failure_kind or "gate_failed"),
                        last_result=(
                            f"observation:gate_failed:{indicator_code}"
                            if indicator_code else None),
                        report_detail=(
                            getattr(gate_verdict, "report_detail", "")
                            if indicator_code else ""),
                        report_section=(_INDICATOR_REPORT_SECTION
                                        if indicator_code
                                        else "Profitability floor detail"),
                        notice=notice_for_plugin_gate(gate_verdict.code))
                    return

                from agentic_fx.plugin import approval
                from agentic_fx.plugin import loader as plugin_loader
                candidate_meta = plugin_loader._discover_one(
                    candidate_dir, artifact["name"])
                if candidate_meta is not None:
                    ctx.summary_material.candidate = run_summary.candidate_meta(
                        candidate_meta, deployed_names=[
                            m.name for m in ctx.inventory.inventory.metas])
                if candidate_meta is None:
                    self._finalize_gate_failed(
                        conn, ctx=ctx, backlog_id=selection.backlog_id,
                        reason="gate_failed:loader_rejected", now=now,
                        tool_calls=tool_calls,
                        candidate=final_candidate,
                        candidate_outcome="gate_failed",
                        notice=NOTICE_LOADER_REJECTED)
                    return
                try:
                    # 土台は mission 開始時に写した版。live は読み直さない。
                    base = base_identity.base_of_snapshot(
                        ctx.inventory.phase1_metas, artifact["name"],
                        self._root / "plugins")
                except base_identity.BaseUnresolvable:
                    base = None
                if base is None:
                    self._finalize_gate_failed(
                        conn, ctx=ctx, backlog_id=selection.backlog_id,
                        reason="gate_failed:unverified", now=now,
                        activity_extra=" cause=base_unresolvable",
                        tool_calls=tool_calls,
                        candidate=final_candidate,
                        candidate_outcome="gate_failed",
                        notice=NOTICE_UNVERIFIED)
                    return
                violation = self._contract_violation(candidate_meta)
                if violation is not None:
                    violation_code, violation_reason = violation
                    self._finalize_gate_failed(
                        conn, ctx=ctx, backlog_id=selection.backlog_id,
                        reason=(violation_reason
                                if violation_code == "outputs_required"
                                else f"gate_failed:{violation_reason}"),
                        now=now, tool_calls=tool_calls,
                        candidate=final_candidate,
                        candidate_outcome="gate_failed",
                        notice=notice_for_plugin_gate(violation_code))
                    return

                kind = candidate_meta.kind
                if kind == "strategy":
                    # [indicator-consumption-wiring] §2.8: 解決は commit
                    # gate でも `require` (提出物は必ず pinned)。**alias と
                    # cause は activity にだけ出す** — `last_result` は
                    # 固定文言 `indicator_unresolved` のみ (遮断 8)。
                    from agentic_fx.plugin.resolve import (
                        IndicatorResolutionError, resolve_indicator_deps,
                    )
                    try:
                        resolved = resolve_indicator_deps(
                            candidate_meta, ctx.inventory.inventory,
                            settings=self._settings, pin_mode="require")
                    except IndicatorResolutionError as exc:
                        self._finalize_gate_failed(
                            conn, ctx=ctx, backlog_id=selection.backlog_id,
                            reason="indicator_unresolved", now=now,
                            tool_calls=tool_calls,
                            candidate=final_candidate,
                            candidate_outcome="gate_failed",
                            activity_extra=(f" alias={exc.alias or '-'} "
                                            f"cause={exc.reason}"),
                            notice=NOTICE_INDICATOR_UNRESOLVED)
                        return
                    gate_history = (None if ctx.eval_input is None
                                    else ctx.eval_input.connect())
                    try:
                        strategy_verdict = self._run_strategy_gate(     # 手順4
                            conn, name=artifact["name"],
                            pairs=self._read_candidate_pairs(candidate_dir),
                            timeframe=self._read_candidate_timeframe(candidate_dir),
                            content_hash=gate_verdict.content_hash, now=now,
                            meta=candidate_meta, kind=kind,
                            record_fn=gate_rows.append,
                            resolved=resolved, inventory=ctx.inventory,
                            evaluation_sink=self._backtest_cpu_sink(
                                mission=str(ctx.mission_id),
                                plugin=artifact["name"],
                                deps=len(candidate_meta.indicators)),
                            compare_mode=self._baseline_compare_mode(
                                ctx, name=artifact["name"],
                                candidate_dir=candidate_dir),
                            baseline_replay_wall_clock_max_sec=(
                                ctx.baseline_replay_wall_clock_max_sec),
                            # 再ロックは宣言を足すと内容が変わるので求めない
                            require_directions=not self._is_relock(
                                artifact["name"], candidate_dir,
                                inventory=ctx.inventory),
                            history_conn=gate_history)
                    except SandboxError as exc:
                        if exc.code == "sandbox_unavailable":
                            # 環境側の失敗。候補の責任ではないので staging を残し、
                            # backlog を observation にせず、mission を failed で終端
                            # する (環境が直れば再試行できるよう候補を失わない)
                            self._finalize_gate_sandbox_unavailable(
                                conn, ctx=ctx, backlog_id=selection.backlog_id,
                                sandbox_reason=exc.sandbox_reason, now=now,
                                tool_calls=tool_calls)
                            return
                        # 候補由来の失敗 (plugin_error 等) は従来どおり commit の外へ
                        # 伝播させ、compensate_commit_failure の固定文言で終端する
                        raise
                    except holdout.NoHistoryError as exc:
                        # Missing market history is an expected gate verdict;
                        # unrelated ValueErrors still abort the commit.
                        self._record_floor_material(ctx, None, gate_rows)
                        self._finalize_gate_failed(
                            conn, ctx=ctx, backlog_id=selection.backlog_id,
                            reason=("gate_failed:backtest_data_unavailable:"
                                    f"{exc}"), now=now,
                            gate_rows=tuple(gate_rows), tool_calls=tool_calls,
                            candidate=final_candidate,
                            candidate_outcome="gate_failed",
                            not_submitted=True,
                            notice=NOTICE_BACKTEST_DATA_UNAVAILABLE)
                        return
                    finally:
                        if gate_history is not None:
                            gate_history.close()
                    # `backtest_cpu` は gate が評価 1 回ごとに `evaluation_sink`
                    # へ渡し、そこで書く (失敗で例外が伝播する評価でも
                    # 1 行残すため、verdict 経由では書かない)。
                    if strategy_verdict.contract_violation:
                        # 同名で足か pair 集合を変える更新。床や標本数より先に
                        # 判定済みで、候補の backtest は 1 行も回していない。
                        self._finalize_gate_failed(
                            conn, ctx=ctx, backlog_id=selection.backlog_id,
                            reason=strategy_verdict.contract_violation,
                            now=now, tool_calls=tool_calls,
                            mission_outcome=strategy_verdict.contract_violation,
                            report_detail=_CONTRACT_VIOLATION_REPORT_DETAIL,
                            report_section=_BASELINE_REPORT_SECTION,
                            candidate=final_candidate,
                            candidate_outcome="gate_failed",
                            not_submitted=True,
                            notice=NOTICE_SAME_NAME_CONTRACT_CHANGED)
                        return
                    if strategy_verdict.direction_reason:
                        # in-sample だけで決まるので、理由と向きは agent にも返す
                        code = ":".join(filter(None, (
                            strategy_verdict.direction_reason,
                            strategy_verdict.direction_side)))
                        self._finalize_gate_failed(
                            conn, ctx=ctx, backlog_id=selection.backlog_id,
                            reason=f"gate_failed:{code}", now=now,
                            last_result=f"observation:gate_failed:{code}",
                            gate_rows=tuple(gate_rows), tool_calls=tool_calls,
                            report_detail=json.dumps(
                                strategy_verdict.directions, ensure_ascii=False),
                            report_section="Direction check detail",
                            candidate=final_candidate,
                            candidate_outcome="gate_failed",
                            notice=NOTICE_OBSERVATION_NOT_SUBMITTED)
                        return
                    candidate_rows = tuple(gate_rows)
                    self._record_floor_material(
                        ctx, strategy_verdict, candidate_rows)
                    gate_rows.extend(strategy_verdict.baseline_rows)
                    comparison = strategy_verdict.comparison
                    if comparison is not None:
                        deferred_compare_activity = (
                            f"mission={ctx.mission_id} plugin={artifact['name']} "
                            f"mode={comparison['mode']} "
                            f"result={comparison['verdict']} "
                            f"detail={comparison['reason']} "
                            f"candidate={(gate_verdict.content_hash or '')[:12]} "
                            f"base={_base_hash_of(strategy_verdict)[:12]}")
                    if not strategy_verdict.evaluable:
                        self._finalize_gate_failed(
                            conn, ctx=ctx, backlog_id=selection.backlog_id,
                            reason=(
                                "gate_failed:backtest_data_unavailable:"
                                + strategy_verdict.observation_reason
                                if strategy_verdict.unevaluable_kind
                                == "reference_history_missing"
                                else strategy_verdict.observation_reason),
                            now=now,
                            activity_extra=format_short_pairs(
                                strategy_verdict.short_pairs),
                            gate_rows=tuple(gate_rows), tool_calls=tool_calls,
                            candidate=final_candidate,
                            candidate_outcome=(
                                "insufficient_trades"
                                if strategy_verdict.unevaluable_kind
                                == "insufficient_trades" else "gate_failed"),
                            not_submitted=True,
                            notice=notice_for_unevaluable_kind(
                                strategy_verdict.unevaluable_kind))
                        return
                    # [profitability-floor] T1 Step 1-3 (2026-09-12、設計書
                    # §3 T1-b): 収益性フロア不合格の再ルート。`reason` は
                    # activity とレポート用の内部ラベルで、agent 面の
                    # `last_result` は `not_submitted=True` で中立な固定文言に
                    # なる。`report_detail` は親専有レポートにのみ渡り、
                    # activity/last_result には流れない。
                    if strategy_verdict.floor_reason:
                        # [profitability-floor-fix] G2 (2026-09-13): holdout
                        # 段の per-pair 成績は `StrategyGateVerdict.
                        # holdout_metrics` (evaluator が判定に使った実際の
                        # dict、`_run_strategy_gate` が enforce で in_sample
                        # 段を落とし holdout を回さなかったときは `None`)。
                        # `gate_rows` (record_fn sink) 経由では取らない —
                        # sink の `metrics` は永続化用に呼び出し元が別途
                        # 組み立てる値であり、判定に使った pf/avg_r と
                        # 一致する保証がない (fixture 実測で乖離を確認)。
                        report_detail = self._render_floor_report_detail(
                            in_sample_metrics=(
                                strategy_verdict.candidate_metrics or {}),
                            holdout_metrics=(
                                strategy_verdict.holdout_metrics or {}))
                        self._finalize_gate_failed(
                            conn, ctx=ctx, backlog_id=selection.backlog_id,
                            reason="unprofitable", now=now,
                            gate_rows=tuple(gate_rows), tool_calls=tool_calls,
                            mission_outcome="unprofitable",
                            report_detail=report_detail,
                            candidate=final_candidate,
                            candidate_outcome="unprofitable",
                            not_submitted=True,
                            notice=NOTICE_UNPROFITABLE)
                        return
                    if strategy_verdict.excess_reason:
                        # holdout まで通った後の不合格なので、床の不合格と
                        # 見分けが付かない終端にする。理由と数値はレポートだけ
                        self._finalize_gate_failed(
                            conn, ctx=ctx, backlog_id=selection.backlog_id,
                            reason="not_submitted", now=now,
                            gate_rows=tuple(gate_rows), tool_calls=tool_calls,
                            mission_outcome="unprofitable",
                            report_detail=(
                                f"{strategy_verdict.excess_reason}\n\n"
                                + json.dumps({
                                    "excess": strategy_verdict.excess,
                                    "directions": strategy_verdict.directions},
                                    ensure_ascii=False, default=str)),
                            report_section="Excess detail",
                            candidate=final_candidate,
                            candidate_outcome="unprofitable",
                            not_submitted=True,
                            notice=NOTICE_UNPROFITABLE)
                        return
                    baseline_for_payload = strategy_verdict.baseline_row
                    if comparison is not None and baseline_for_payload is not None:
                        baseline_for_payload = {
                            **baseline_for_payload, "comparison": comparison}
                    gate_metrics["baseline"] = baseline_for_payload
                    gate_metrics["history_guard"] = strategy_verdict.history_guard
                    gate_metrics["history_epoch"] = strategy_verdict.history_epoch
                    # [approval-payload-missing-gate-metrics] 是正 (A4 10
                    # 回目 claude #69 観測 A、2026-09-11): ゲートが実際に
                    # 測った in-sample/holdout の成績を承認 payload へ載せる。
                    # 従来はここで代入されるのが baseline (メタ情報のみ) だけ
                    # だったため、holdout で負けている候補でも人間の承認
                    # 材料には agent 自身の自己申告しか出てこなかった。
                    # in_sample は pair→metrics の dict (StrategyGateVerdict.
                    # candidate_metrics をそのまま)。holdout は gate_rows の
                    # scope=='holdout_gate' 行の metrics から組む — pair が
                    # 1 つなら metrics dict そのもの、複数なら pair→metrics
                    # の dict (`_build_approval_payload` が期待する形、
                    # ブリーフの明示指定どおり)。
                    gate_metrics["in_sample"] = backtest_runs.metrics_for_display(
                        strategy_verdict.candidate_metrics, candidate_rows, scope="in_sample")
                    holdout_by_pair = {
                        row["pair"]: row["metrics"] for row in candidate_rows
                        if row.get("scope") == "holdout_gate"}
                    if len(holdout_by_pair) == 1:
                        gate_metrics["holdout"] = next(iter(holdout_by_pair.values()))
                    elif holdout_by_pair:
                        gate_metrics["holdout"] = holdout_by_pair
                    gate_metrics["meta"] = candidate_meta
                    gate_metrics["excess"] = strategy_verdict.excess
                    gate_metrics["proposals"] = strategy_verdict.proposals
                    gate_metrics["directions"] = strategy_verdict.directions
                    gate_metrics["gate_rows"] = candidate_rows

                candidate_path = (f"plugins/_staging/{ctx.mission_id}/"
                                  f"{artifact['name']}")
                approval_payload = self._build_approval_payload(        # 手順5
                    conn, name=artifact["name"], kind=kind,
                    content_hash=gate_verdict.content_hash,
                    artifact_hash=gate_verdict.artifact_hash,
                    ctx_ledger=ctx.ledger, mission_id=ctx.mission_id,
                    backlog_id=selection.backlog_id,
                    candidate_origin="staging", candidate_path=candidate_path,
                    gate_metrics=gate_metrics, output=output, now=now,
                    base=base,
                    # [indicator-consumption-wiring] T5b Step 5-5c:
                    # `resolved` は strategy 分岐でのみ束縛される
                    # (indicator 候補には依存解決が無い、既定 None →
                    # `indicator_deps` は `{}`)。
                    resolved=(resolved if kind == "strategy" else None),
                    indicator_report=getattr(
                        gate_verdict, "indicator_report", None))
                # /code-review 2 周目 CR1 是正 (2026-09-12): 質検査
                # (approval-quality 設計書 §A) は check-then-insert のまま
                # ここ (bare `SELECT` が `_finalize_success` の
                # `BEGIN IMMEDIATE` より前に実行される autocommit) に置くと
                # 並行 slot 間でレースする — `settings.improve.parallel>1`
                # では 2 スレッドが同時にここを通過し両方とも一致無しと
                # 判定しうる。質検査本体は `_finalize_success` の
                # `BEGIN IMMEDIATE` 内側 (`_check_duplicate_metrics_for_
                # approval`) へ移した。ここではもう呼ばない。

            report_path = None
            if approval_payload is None:
                report_path = self._prepare_report_if_applicable(       # 手順6
                    conn, ctx=ctx, artifact=artifact, output=output, now=now,
                    backlog_id=selection.backlog_id, tool_calls=tool_calls)
                if report_path is _REPORT_WRITE_FAILED:
                    # OSError を _prepare_report_if_applicable 自身が Tx-2
                    # で終端済み — 二重終端を避けてここで抜ける。
                    return

            if approval_payload is not None:
                demotion = self._finalize_success(                      # 手順7-9
                    conn, mission_id=ctx.mission_id, run_id=ctx.run_id,
                    backlog_id=selection.backlog_id, slot_key=ctx.slot_key,
                    approval_payload=approval_payload, now=now,
                    ledger_entries=tuple(ctx.ledger.entries()),
                    gate_rows=tuple(gate_rows), ctx=ctx,
                    tool_calls=tool_calls, final_candidate=final_candidate,
                    proposals=gate_metrics.get("proposals"))
                if demotion is not None:
                    # `_finalize_success` が質検査で拒否を決め、内側 tx を
                    # rollback 済み (何も永続化していない) — observation 経路へ
                    # 再ルートする。全 pair 分の gate 行 (in_sample/holdout とも)
                    # を mission_outcome='observation' で残す。降格の細部は
                    # activity にだけ書き、backlog の last_result には
                    # `demotion.reason` だけが出る。
                    self._write_quality_activity(
                        "quality_demoted",
                        f"mission={ctx.mission_id} outcome={demotion.outcome} "
                        f"{demotion.detail}", ctx.mission_id)
                    ctx.summary_material.parent_reason = notice_for_quality(
                        demotion.code).reason_code
                    self._finalize_report_or_observation(
                        conn, ctx=ctx, backlog_id=selection.backlog_id,
                        report_path=None,
                        artifact={
                            "type": "observation",
                            "reason": demotion.reason,
                        },
                        now=now, gate_rows=tuple(gate_rows),
                        tool_calls=tool_calls,
                        candidate=final_candidate,
                        candidate_outcome=demotion.outcome,
                        choice=_ObservationChoice(
                            demotion.last_result
                            or f"observation:{demotion.reason}",
                            None, notice_for_quality(demotion.code)),
                        summary_plan=run_summary.PLAN_DEMOTED)
            else:
                self._finalize_report_or_observation(
                    conn, ctx=ctx, backlog_id=selection.backlog_id,
                    report_path=report_path, artifact=artifact, now=now,
                    tool_calls=tool_calls,
                    choice=_plain_outcome_choice(report_path, artifact))
        except BaseException:
            if ctx.ledger.state() == "FROZEN":
                ctx.ledger.mark_persist_failed()
            raise
        finally:
            try:
                if (deferred_compare_activity is not None
                        and self._activity is not None
                        and self._mission_completed(conn, ctx.mission_id)):
                    self._activity.write(
                        Category.IMPROVE, "baseline_compare",
                        deferred_compare_activity)
            except Exception:  # noqa: BLE001 — 通知の失敗で接続を残さない
                _log.warning("baseline_compare activity write failed",
                             exc_info=True)
            finally:
                _release_inputs(ctx)
                if owns_conn:
                    conn.close()

    @staticmethod
    def _mission_completed(conn, mission_id) -> bool:
        """終端 tx が commit されたか (補償で failed になった mission は含まない)。"""
        try:
            row = conn.execute("SELECT status FROM missions WHERE id=?",
                               (mission_id,)).fetchone()
        except sqlite3.Error:
            return False
        return row is not None and row[0] == "completed"

    def _prepare_report_if_applicable(self, conn, *, ctx, artifact, output,
                                      now, backlog_id=None,
                                      tool_calls: int | None = None,
                                      ) -> str | None:
        """`artifact.type=='report'` かつ `proposal_kind != 'risk_gate'` の
        ときだけ本文を `.tmp/*.part` へ書き、Tx-2 で `report_state=
        'prepared'` + 予定パスを書く。

        Task 12 Step3: `_finalize_gate_failed` と同じ扱いに揃える —
        `_write_report_part` の OSError (symlink 罠等) を捕まえず突き抜けると
        Mission が非終端のまま落ちる。ここで捕まえたときは、この関数自身が
        Tx-2 で Mission を `report_state='failed'`/`run_result=None` に
        終端し、呼び出し元 (`commit()`) には `_REPORT_WRITE_FAILED`
        sentinel を返して以降の `_finalize_report_or_observation` 呼び出し
        (= 二重終端) を止めさせる。"""
        if artifact.get("type") != "report":
            return None
        if artifact.get("proposal_kind") == "risk_gate":
            return None
        reports_dir = self._root / "data" / "improve_reports"
        (reports_dir / ".tmp").mkdir(parents=True, exist_ok=True)
        body_md = artifact.get("body_md", "")
        try:
            part_path = self._write_report_part(
                reports_dir, mission_id=ctx.mission_id, body_md=body_md)
        except OSError as exc:
            prepared = self._prepare_summary(ctx, run_summary.PLAN_REPORT)
            conn.execute("BEGIN IMMEDIATE")
            ledger_ids = None
            try:
                ledger_ids = self._persist_ledger_in_tx(
                    conn, ctx=ctx, now=now,
                    mission_outcome="report_failed")
                missions_store.finish_improve_mission(
                    conn, mission_id=ctx.mission_id, run_id=ctx.run_id,
                    slot_key=ctx.slot_key, mission_status="completed",
                    run_result=None, now=now,
                    report_state="failed",
                    backlog_transition=(
                        {"backlog_id": backlog_id, "status": "observation",
                         "last_result":
                             f"report_failed:{safe_error_text(exc)}"}
                        if backlog_id is not None else None),
                    notice=NOTICE_REPORT_WRITE_FAILED, tool_calls=tool_calls,
                    observation_text=None, output=prepared.output,
                    summary=self._close_summary(
                        conn, ctx, prepared, plan=run_summary.PLAN_REPORT),
                    commit=False)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            self._settle_ledger_after_commit(
                conn, ctx=ctx, ledger_ids=ledger_ids, outcome="report_failed", now=now)
            return _REPORT_WRITE_FAILED
        final_path = self._final_report_path(
            reports_dir, mission_id=ctx.mission_id, now=now)
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE improvement_runs SET report_state='prepared', "
                "report_path=? WHERE id=?", (str(final_path), ctx.run_id))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        return str(final_path)

    def _finalize_report_or_observation(self, conn, *, ctx, backlog_id,
                                        report_path, artifact, now,
                                        choice: _ObservationChoice,
                                        gate_rows=(),
                                        tool_calls: int | None = None,
                                        candidate: _FinalCandidate | None = None,
                                        candidate_outcome: str = "gate_failed",
                                        summary_plan: "run_summary.SummaryPlan"
                                        = run_summary.PLAN_REPORT,
                                        ) -> None:
        """承認申請を出さない経路の Tx-2 + finish。

        /code-review 2 周目 CR3 是正 (2026-09-12): `gate_rows` (既定 ()) —
        質検査で拒否 (`gate_failed`) した strategy 候補は、gate が
        実際に計測した in_sample/holdout の成績行 (全 pair 分、一致しな
        かった pair も含む) を失わずに残す。`_finalize_gate_failed` と
        同じく `_persist_gate_rows(..., mission_outcome='observation')` を
        この tx の内側で呼ぶ。他の呼び出し元 (report/observation
        (質検査以外の理由)/`unsupported_in_plan10:risk_gate`) は
        `gate_rows=()` のまま — `_persist_gate_rows` は空リストで何もしない
        ため無害。

        round2 #6 是正 (2026-08-29、verified-round2.md #6、設計逐語違反):
        `report_path is None` になる分岐は 2 つある —
        `artifact.type != 'report'` (= observation、`IMPROVE_OUTPUT_SCHEMA`
        の正規出力) と `proposal_kind == 'risk_gate'` (本プラン未対応)。
        従来はどちらも `unsupported_in_plan10:risk_gate` を無条件に書いて
        いたが、設計書 §4.3 状態機械表は `artifact=observation →
        observation:<reason>` の逐語行を持つ。`artifact["reason"]` は
        LLM 由来 (次 Mission の context に注入される backlog history) の
        ため `safe_text` でサニタイズする (`safe_error_text` は
        `BaseException` 前提で `type(e).__name__: ` 接頭辞を足すため、
        素の文字列である `reason` には型名の無い `safe_text` を使う —
        どちらも同じ `_URL_RE`/`_SECRET_RE` 抑止を共有する)。"""
        from agentic_fx.store import missions as missions_store
        # last_result・観察文・通知の分類は `choice` 1 つから決まる。観察文を
        # 持つのはマスクされない agent の申告のときだけ。
        observation_last_result = choice.last_result
        observation_text = choice.observation_text
        outcome = "report" if report_path is not None else "observation"
        ctx.summary_material.observation_text = observation_text
        prepared = self._prepare_summary(ctx, summary_plan)
        conn.execute("BEGIN IMMEDIATE")
        ledger_ids = None
        try:
            ledger_ids = self._persist_ledger_in_tx(
                conn, ctx=ctx, now=now, mission_outcome=outcome)
            self._persist_gate_rows(
                conn, gate_rows=gate_rows, now=now, mission_id=ctx.mission_id,
                mission_outcome=outcome)
            archive_id = self._settle_candidate_in_tx(
                conn, ctx=ctx, candidate=candidate,
                outcome=candidate_outcome, now=now)
            missions_store.finish_improve_mission(
                conn, mission_id=ctx.mission_id, run_id=ctx.run_id,
                slot_key=ctx.slot_key, mission_status="completed",
                run_result=("report" if report_path is not None else None),
                now=now,
                report_path=report_path,
                report_state=("prepared" if report_path is not None else "none"),
                backlog_transition=(
                    {"backlog_id": backlog_id, "status": "observation",
                     "last_result": observation_last_result}
                    if report_path is None and backlog_id is not None
                    else ({"backlog_id": backlog_id, "status": "done",
                          "last_result": "reported"}
                          if backlog_id is not None else None)),
                notice=choice.notice, tool_calls=tool_calls,
                observation_text=observation_text, output=prepared.output,
                summary=self._close_summary(
                    conn, ctx, prepared, plan=summary_plan,
                    candidate=candidate, archive_id=archive_id),
                commit=False)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        self._settle_ledger_after_commit(
            conn, ctx=ctx, ledger_ids=ledger_ids, outcome=outcome, now=now)
        # 成功系 activity は commit 成功後 (1 周目 F2。`_finalize_success` と同じ理由)。
        if self._activity is not None and report_path is None:
                self._activity.write(
                    Category.IMPROVE, "mission_observation",
                    f"mission={ctx.mission_id} backlog="
                    f"{backlog_id if backlog_id is not None else '-'} "
                    f"reason={observation_last_result}"
                    f"{_tool_calls_suffix(tool_calls)}", str(ctx.mission_id))
        if report_path is not None:
            reports_dir = self._root / "data" / "improve_reports"
            part_path = reports_dir / ".tmp" / f"improve-{ctx.mission_id}.md.part"
            published = self._publish_report(
                conn, run_id=ctx.run_id, part_path=part_path,
                final_path=Path(report_path), now=now)
            # 2 周目 CR3: rename 失敗 (`_fail_report` → report_state=failed) は
            # 例外を出さず False で返るので、True のときだけ「published」を書く。
            if published and self._activity is not None:
                self._activity.write(
                    Category.IMPROVE, "report_published",
                    f"mission={ctx.mission_id} backlog="
                    f"{backlog_id if backlog_id is not None else '-'} "
                    f"path={report_path}"
                    f"{_tool_calls_suffix(tool_calls)}", str(ctx.mission_id))
        # round2 #7 是正 (2026-08-29、verified-round2.md #7、設計逐語違反):
        # 設計 §4.2 手順9「承認申請を出した staging は残す。それ以外は
        # 削除。」— report/observation 経路は承認申請を出さないため、
        # 他 4 経路 (gate_failed/output_invalid/failed/loser) と同じく
        # staging を削除する (公開の後)。従来は漏れており、`_snapshot_src`
        # が 0500/0400 の readonly tree のまま `sweep_orphans` の
        # rmtree(ignore_errors=True) では消えず、report を出す Mission
        # 1 本につき永久に積んでいた。`mark_discarded()` を先に呼ぶことで
        # `finally` 節の無条件 `mark_persisted()` は (既に DISCARDED のため)
        # RuntimeError → 既存の `except RuntimeError: pass` に吸われる
        # (この経路の台帳エントリは実際には永続化されていないため、
        # mark_persisted は元々誤り — 副次的に解消する)。
        self._delete_staging(ctx)

    def _read_candidate_pairs(self, candidate_dir: Path) -> list[str]:
        """candidate の config.yaml から pairs リストを読む。"""
        import yaml
        config_path = candidate_dir / "config.yaml"
        config = yaml.safe_load(config_path.read_text())
        return config.get("pairs", [])

    def _read_candidate_timeframe(self, candidate_dir: Path) -> str:
        """candidate の config.yaml から timeframe (1h/4h/1d など) を読む。"""
        import yaml
        config_path = candidate_dir / "config.yaml"
        config = yaml.safe_load(config_path.read_text())
        return config.get("timeframe", "1h")

    def _delete_staging(self, ctx: ImproveRunContext) -> None:
        """§4.2 手順9: 「承認申請を出した staging は残す。それ以外は削除」
        — 非承認の全終端経路 (failed/output_invalid/loser/gate_failed) が
        呼ぶ。存在しない/既に消えている場合も無害 (`ignore_errors=True`)。

        D-15 是正 (着手前検証): `staging_dir/_snapshot_src/` は
        `_chmod_tree_readonly` (§4/10.3 節) でディレクトリ 0500・ファイル
        0400 に固めてある。`shutil.rmtree` は削除対象の各ディレクトリに
        書込権限が要る (`unlink`/`rmdir` は親エントリの書込権限で決まる)
        ため、`ignore_errors=True` だけでは読取専用ツリーの削除に失敗して
        `_snapshot_src` 配下がディスクに残り続ける (実測: `improve-staging-
        <mission_id>` 命名時代は削除先が `plugins/_staging/<mission_id>`
        と別パスだったため検査対象自体が常に存在せずこの欠陥が検出
        されなかった)。削除前にツリー全体を書込可能に戻す。"""
        import shutil
        from agentic_fx.plugin.version_store import chmod_tree_writable
        chmod_tree_writable(ctx.staging_dir)
        shutil.rmtree(ctx.staging_dir, ignore_errors=True)

    def _finalize_failed_mission(self, conn, *, ctx, result, now,
                                 slot_terminalize: bool = True) -> None:
        """§3.6: timeout/failed/max_turns → missions を `failed` で終端。
        `improvement_runs.result` は CHECK (`approval`/`report` のみ) の
        制約上 NULL のまま (`result.status` の文字列をそのまま渡すと
        IntegrityError になる)。backlog は未選択 (Tx-1 未到達) のため
        遷移なし。staging を削除し、台帳は `DISCARDED` (呼び出し元
        `commit()` の手順0で既に FROZEN、ここで確定させる)。

        `slot_terminalize=False` (I2b 是正、ユーザー裁定 D①、2026-08-28):
        pre-ready 失敗の巻き戻し (呼び出し元が既に `revert_to_reserved`
        済み) では `slot_key=None` を `finish_improve_mission` へ渡し、
        mission/run のみ終端して slot には触れない (`mark_terminal` の
        無条件 UPDATE が巻き戻した `reserved` を潰すのを防ぐ)。

        [fail-observability] 是正 (2026-08-30): `_finalize_output_invalid`
        は activity に `output_invalid` を書くのに、ここは何も書いておらず
        非対称だった — improve mission が failed のとき死因が一切残らない
        原因の一つ。`result.reason` (runner が診断した失敗理由、無ければ
        `-`) を添えて `mission_failed` を書く。"""
        reason_text = "-" if result.reason is None else str(result.reason)[:500]
        # duck-typed な独自 Result スタブ (`tool_calls` / `stopped` 属性を持たない)
        # を渡すテストがあるため getattr で読む。
        stopped = getattr(result, "stopped", False)
        if stopped:
            # 停止の打ち切りは異常でないので、失敗の記録も agent への申し送りも残さない
            self._activity.write(
                Category.IMPROVE, "mission_stopped",
                f"mission={ctx.mission_id} 停止で打ち切り")
            mission_status = missions_store.STATUS_STOPPED
        else:
            self._activity.write(
                Category.IMPROVE, "mission_failed",
                f"mission={ctx.mission_id} status={result.status} "
                f"reason={reason_text}"
                f"{_tool_calls_suffix(getattr(result, 'tool_calls', None))}")
            mission_status = "failed"
        failed_class = _classify_failed_mission(
            result.status, result.reason, stopped=stopped)
        self._delete_staging(ctx)
        prepared = self._prepare_summary(ctx, run_summary.PLAN_CLAIMS)
        conn.execute("BEGIN IMMEDIATE")
        ledger_ids = None
        try:
            ledger_ids = self._persist_ledger_in_tx(
                conn, ctx=ctx, now=now, mission_outcome="failed")
            if failed_class.writes_note:
                entries = ctx.ledger.entries()
                n_bt = sum(e["kind"] == "run_backtest" for e in entries)
                n_corr = sum(e["kind"] == "analyze_corr" for e in entries)
                # [system-note-type-by-cause] (run7 欠陥 B、2026-09-09): 型は
                # 死因で決める。旧実装は backtest 件数だけで型 B を選び、枯渇して
                # いない timeout に「予算が尽きたら…」を申し送っていた。
                if n_bt == 0:
                    idea = ("improve mission が最終出力なしで終了した "  # 型 A
                            "(timeout/max_turns)。strategy はまず run_backtest "
                            "を呼び、self-test の修正を繰り返さないこと")
                elif is_tool_budget_abort(result.reason):
                    idea = (                                        # 型 B: 予算枯渇 abort
                        "improve mission が backtest 完走後に最終出力を出さずに終了した。"
                        "予算が尽きたら (`budget exhausted` を受けたら) 直ちに現状の"
                        "候補で提出するか observation を出すこと。拒否された tool を"
                        "繰り返し呼ばないこと")
                else:
                    idea = (                                        # 型 C: 時間切れ
                        "improve mission が backtest 完走後に時間切れで終了した "
                        "(最終出力なし)。backtest の結果を得たら self-test の修正に"
                        "戻らず、早めに提出か observation を出すこと")
                # T4 変更点2: note の best は `_persist_ledger_in_tx` の後・
                # `finish_improve_mission` の前、同じ tx 内で読む。
                archive_rows = self._archive_rows_for_note(
                    conn, mission_id=ctx.mission_id)
                last_result = (
                    f"mission #{ctx.mission_id} status={result.status} "
                    f"reason={result.reason or '-'} "
                    f"run_backtest={n_bt} analyze_corr={n_corr}")
                last_result += self._best_note_suffix(
                    best_candidate(archive_rows))
                try:
                    backlog_store.upsert_system_note(
                        conn, idea=idea, last_result=last_result, now=now)
                except sqlite3.Error as e:
                    self._activity.write(
                        Category.IMPROVE, "backlog_note_failed",
                        f"mission={ctx.mission_id} {safe_error_text(e)}")
            missions_store.finish_improve_mission(
                conn, mission_id=ctx.mission_id, run_id=ctx.run_id,
                slot_key=ctx.slot_key if slot_terminalize else None,
                mission_status=mission_status,
                run_result=None, now=now, backlog_transition=None,
                notice=failed_class.notice,
                tool_calls=getattr(result, "tool_calls", None),
                observation_text=None, output=prepared.output,
                summary=self._close_summary(
                    conn, ctx, prepared, plan=run_summary.PLAN_CLAIMS),
                commit=False)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        self._settle_ledger_after_commit(
            conn, ctx=ctx, ledger_ids=ledger_ids, outcome="failed", now=now)

    def _finalize_gate_sandbox_unavailable(self, conn, *, ctx, backlog_id,
                                           sandbox_reason, now,
                                           tool_calls: int | None = None) -> None:
        """commit gate で隔離不能 (環境側の失敗) になったときの終端。候補の責任では
        ないので、`_finalize_gate_failed` と違い **staging を削除せず**、backlog を
        `observation` にもしない。mission は固定 reason で `failed` 終端し、backlog は
        再選択可能な `open` へ戻す (環境が直れば後続 mission が同じ候補を作り直せる —
        旧実装は observation + staging 削除で候補が二度と戻らなかった)。

        `sandbox_reason` は activity (技術ログ) にだけ出し、`last_result`・backlog・
        agent 応答には流さない (遮断 8)。backlog を `open` へ戻すとき `last_result` は
        NULL にする (`set_status` は常に上書きするため。sandbox_reason を書かない)。
        `select_for_mission` が増やした `attempts` は戻さない (表示用の回数で、
        選択の上限や優先度には使われていない)。"""
        # staging は残す (候補の問題ではない。環境が直れば作り直せるよう消さない)
        self._activity.write(
            Category.IMPROVE, "mission_failed",
            f"mission={ctx.mission_id} status=failed "
            f"reason=gate_worker_sandbox_unavailable"
            f"{f' sandbox_reason={sandbox_reason}' if sandbox_reason else ''}"
            f"{_tool_calls_suffix(tool_calls)}")
        prepared = self._prepare_summary(ctx, run_summary.PLAN_CLAIMS)
        conn.execute("BEGIN IMMEDIATE")
        ledger_ids = None
        try:
            ledger_ids = self._persist_ledger_in_tx(
                conn, ctx=ctx, now=now, mission_outcome="failed")
            missions_store.finish_improve_mission(
                conn, mission_id=ctx.mission_id, run_id=ctx.run_id,
                slot_key=ctx.slot_key, mission_status="failed",
                run_result=None, now=now,
                # observation にはしない。再選択可能な open へ戻す (last_result は NULL)
                backlog_transition=(
                    {"backlog_id": backlog_id, "status": "open", "last_result": None}
                    if backlog_id is not None else None),
                notice=NOTICE_SANDBOX_UNAVAILABLE, tool_calls=tool_calls,
                observation_text=None, output=prepared.output,
                summary=self._close_summary(
                    conn, ctx, prepared, plan=run_summary.PLAN_CLAIMS),
                commit=False)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        self._settle_ledger_after_commit(
            conn, ctx=ctx, ledger_ids=ledger_ids, outcome="failed", now=now)

    def _finalize_output_invalid(self, conn, *, ctx, reason, now,
                                 tool_calls: int | None = None) -> None:
        """§4.2 手順1 不合格 (schema 不整合・`artifact.name` 非正規形・
        `staging_dir/<name>` 異常等) → Mission `failed`、
        `improvement_runs.result` は NULL のまま、staging 削除、
        台帳 `DISCARDED`。backlog は Tx-1 未到達のため遷移なし。

        T4 変更点2: `_finalize_failed_mission` の型 A/B/C と対の system
        note を新設する (型 A の「最終出力なし」の流用ではなく、
        schema/名前検査不合格専用の文面)。best があれば末尾に付く。"""
        self._delete_staging(ctx)
        self._activity.write(
            Category.IMPROVE, "output_invalid",
            f"mission={ctx.mission_id} reason={reason}"
            f"{_tool_calls_suffix(tool_calls)}")
        prepared = self._prepare_summary(ctx, run_summary.PLAN_NONE)
        conn.execute("BEGIN IMMEDIATE")
        ledger_ids = None
        try:
            ledger_ids = self._persist_ledger_in_tx(
                conn, ctx=ctx, now=now, mission_outcome="output_invalid")
            archive_rows = self._archive_rows_for_note(
                conn, mission_id=ctx.mission_id)
            idea = (
                "improve mission の最終出力が schema/名前検査に不合格。"
                "出力 schema を守り、candidate 名は "
                "`^[a-z][a-z0-9_]{0,63}$` に従うこと")
            last_result = f"mission #{ctx.mission_id} reason={reason}"
            last_result += self._best_note_suffix(best_candidate(archive_rows))
            try:
                backlog_store.upsert_system_note(
                    conn, idea=idea, last_result=last_result, now=now)
            except sqlite3.Error as e:
                self._activity.write(
                    Category.IMPROVE, "backlog_note_failed",
                    f"mission={ctx.mission_id} {safe_error_text(e)}")
            missions_store.finish_improve_mission(
                conn, mission_id=ctx.mission_id, run_id=ctx.run_id,
                slot_key=ctx.slot_key, mission_status="failed",
                run_result=None, now=now, backlog_transition=None,
                notice=NOTICE_OUTPUT_INVALID, tool_calls=tool_calls,
                observation_text=None, output=prepared.output,
                summary=self._close_summary(
                    conn, ctx, prepared, plan=run_summary.PLAN_NONE),
                commit=False)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        self._settle_ledger_after_commit(
            conn, ctx=ctx, ledger_ids=ledger_ids, outcome="output_invalid", now=now)

    def _finalize_loser(self, conn, *, ctx, output, now,
                        tool_calls: int | None = None) -> None:
        """§4.2 手順2 敗者経路 (Tx-1 の選択 CAS で rowcount=0):
        backlog は一切遷移しない (自分は選択に負けただけで、勝者側の状態を
        壊さない — §4.3「遷移は起きない」)。親が「重複のため見送り」の
        自動レポートを 10.9 節の outbox ヘルパ (`_write_report_part`/
        `_publish_report`) で書き、run を `result='report'` で終端する
        (プラン10 Task10-11 申し送り)。staging は残す候補が無いため削除、
        台帳はこの Mission の RPC 結果を一切永続化しないため `DISCARDED`。"""
        self._delete_staging(ctx)
        idea = output.get("selected", {}).get("idea", "")
        body_md = (
            f"# Improve Mission {ctx.mission_id} — skipped (duplicate)\n\n"
            f"Selected backlog idea `{idea!r}` was already claimed by a "
            "concurrent mission before this mission's Tx-1 CAS. No "
            "candidate was produced by this mission.\n")
        reports_dir = self._root / "data" / "improve_reports"
        (reports_dir / ".tmp").mkdir(parents=True, exist_ok=True)
        # Task 12 Step3: `_finalize_gate_failed` と同じ扱いに揃える —
        # `_write_report_part` の O_EXCL|O_NOFOLLOW 書込失敗 (symlink 罠等)
        # を捕まえず OSError が commit() を突き抜けると Mission が非終端の
        # まま落ちる。ここで捕まえて fail closed の終端 tx へ倒す
        # (backlog は敗者経路なので触らない — 本メソッドの docstring 参照)。
        try:
            part_path = self._write_report_part(
                reports_dir, mission_id=ctx.mission_id, body_md=body_md)
        except OSError:
            prepared = self._prepare_summary(ctx, run_summary.PLAN_LOSER)
            conn.execute("BEGIN IMMEDIATE")
            ledger_ids = None
            try:
                ledger_ids = self._persist_ledger_in_tx(
                    conn, ctx=ctx, now=now, mission_outcome="report_failed")
                missions_store.finish_improve_mission(
                    conn, mission_id=ctx.mission_id, run_id=ctx.run_id,
                    slot_key=ctx.slot_key, mission_status="completed",
                    run_result=None, now=now,
                    report_state="failed",
                    backlog_transition=None,
                    notice=NOTICE_REPORT_WRITE_FAILED, tool_calls=tool_calls,
                    observation_text=None, output=prepared.output,
                    summary=self._close_summary(
                        conn, ctx, prepared, plan=run_summary.PLAN_LOSER),
                    commit=False)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            self._settle_ledger_after_commit(
                conn, ctx=ctx, ledger_ids=ledger_ids, outcome="report_failed", now=now)
            return
        final_path = self._final_report_path(
            reports_dir, mission_id=ctx.mission_id, now=now)

        prepared = self._prepare_summary(ctx, run_summary.PLAN_LOSER)
        conn.execute("BEGIN IMMEDIATE")
        ledger_ids = None
        try:
            ledger_ids = self._persist_ledger_in_tx(
                conn, ctx=ctx, now=now, mission_outcome="loser")
            missions_store.finish_improve_mission(
                conn, mission_id=ctx.mission_id, run_id=ctx.run_id,
                slot_key=ctx.slot_key, mission_status="completed",
                run_result="report", now=now,
                report_path=str(final_path), report_state="prepared",
                backlog_transition=None,
                notice=NOTICE_DUPLICATE_SKIPPED, tool_calls=tool_calls,
                observation_text=None, output=prepared.output,
                summary=self._close_summary(
                    conn, ctx, prepared, plan=run_summary.PLAN_LOSER),
                commit=False)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        self._settle_ledger_after_commit(
            conn, ctx=ctx, ledger_ids=ledger_ids, outcome="loser", now=now)
        self._publish_report(conn, run_id=ctx.run_id, part_path=part_path,
                             final_path=final_path, now=now)

    def _is_relock(self, name, candidate_dir, *, inventory) -> bool:
        """pin の貼り直しだけの更新か。読み取りで失敗したら違うと扱う。"""
        deployed_dir = self._deployed_dir_for(name, inventory=inventory)
        if deployed_dir is None or candidate_dir is None:
            return False
        try:
            return is_relock_transition(
                candidate_dir, deployed_dir, inventory.inventory)
        except (OSError, UnicodeError, SyntaxError, yaml.YAMLError):
            return False

    def _baseline_compare_mode(self, ctx, *, name, candidate_dir) -> str:
        """gate に渡す比較 mode。再ロック (pin の貼り直しだけの更新) は
        コードが同じなので比較しない。判定が読み取りで失敗したら再ロックでは
        ないものとして扱い、比較する側に倒す。"""
        mode = ctx.baseline_gate_mode
        if mode == "off":
            return mode
        deployed_dir = self._deployed_dir_for(name, inventory=ctx.inventory)
        if deployed_dir is None or candidate_dir is None:
            return mode
        if self._is_relock(name, candidate_dir, inventory=ctx.inventory):
            return "off"
        return mode

    _FLOOR_REPORT_METRIC_KEYS = (
        "trades", "pf", "win_rate", "avg_r", "max_drawdown", "total_pnl",
        "dd_trips", "replay_rules", "evaluable")
    # DD で止めて翌日解除する規則で再生していた頃のレポートの列 (読むだけ)。
    _LEGACY_FLOOR_REPORT_METRIC_KEYS = (
        "trades", "pf", "win_rate", "avg_r", "max_drawdown", "total_pnl",
        "kill_switch_latches", "evaluable")

    def _render_floor_report_detail(self, *, in_sample_metrics: dict,
                                     holdout_metrics: dict) -> str:
        """[profitability-floor-fix] G2 (2026-09-13、plan `:258-263`):
        `_finalize_gate_failed` のフロア不合格レポート本文専用の
        Markdown を組み立てる。in_sample/holdout の pair ごとに
        `trades/pf/win_rate/avg_r/max_drawdown/total_pnl/
        dd_trips/replay_rules/evaluable` の 9 指標 + 落ちた段 + 落ちた
        pair + 適用閾値を含める。`floor_fail_items` (`_check_
        profitability_floor` と同じ判定条件) を再利用し、判定条件を
        二重実装しない。

        `holdout_metrics` が空 (in_sample 段が落ち、
        holdout を回さなかった場合) は holdout 表を出さない — plan pin
        「in_sample で落ちた場合は holdout 表無し / holdout で落ちた場合
        は両方」。戻り値は `_finalize_gate_failed` の `body_md` に
        そのまま追記される文字列であり、`last_result`/`activity`/
        INDEX には一切流れない (呼び出し元がそこへ渡さない契約)。"""
        stages: list[tuple[str, dict]] = [("in_sample", in_sample_metrics)]
        if holdout_metrics:
            stages.append(("holdout", holdout_metrics))

        failed_scopes: list[str] = []
        failed_pairs: list[str] = []
        tables: list[str] = []
        for scope, per_pair in stages:
            fail_items = floor_fail_items(
                per_pair, settings=self._settings, scope=scope)
            if fail_items:
                failed_scopes.append(scope)
                for item in fail_items:
                    pair = item.pair
                    if pair not in failed_pairs:
                        failed_pairs.append(pair)
            scope_failed = {item.pair for item in fail_items}
            header = "| pair | " + " | ".join(
                self._FLOOR_REPORT_METRIC_KEYS + ("failed",)) + " |"
            separator = "|---" * (len(self._FLOOR_REPORT_METRIC_KEYS) + 2) + "|"
            rows = [header, separator]
            for pair, m in per_pair.items():
                values = [str(m.get(key, "")) for key
                          in self._FLOOR_REPORT_METRIC_KEYS]
                values.append(str(pair in scope_failed))
                rows.append("| " + pair + " | " + " | ".join(values) + " |")
            tables.append(f"### {scope}\n\n" + "\n".join(rows))

        lines = [
            f"failed_stage: {', '.join(failed_scopes)}",
            f"failed_pairs: {', '.join(failed_pairs)}",
            f"thresholds: {floor_settings_kv(self._settings.improve.gate)}",
            "",
        ]
        condition_rows = [_FLOOR_CONDITIONS_HEADER, _FLOOR_CONDITIONS_SEPARATOR]
        condition_detail: list[str] = []
        failures = floor_fail_items(
            in_sample_metrics, settings=self._settings, scope="in_sample")
        by_pair: dict[str, list] = {}
        for item in failures:
            by_pair.setdefault(item.pair, []).append(item)

        def measured(value: object) -> str:
            return f"{value:.3f}" if type(value) in (int, float) and math.isfinite(value) else "未計測"

        for pair, m in in_sample_metrics.items():
            dd = m.get("max_drawdown")
            bars = m.get("eval_bars")
            trades = m.get("trades")
            frequency = trades_per_eval_bar(trades, bars)
            kinds = tuple(kind for kind in FLOOR_CONDITION_KINDS if any(
                item.kind == kind for item in by_pair.get(pair, [])))
            condition_rows.append(
                f"| {pair} | {measured(dd)} | {measured(bars)} | "
                f"{measured(frequency)} | {', '.join(kinds) if kinds else '-'} |")
            for kind in kinds:
                if kind == "drawdown_too_deep":
                    condition_detail.append(
                        f"floor_failed: {pair} {kind} (max_drawdown={dd:.3f} > "
                        f"{self._settings.improve.gate.max_drawdown:g})")
                else:
                    condition_detail.append(
                        f"floor_failed: {pair} {kind} (trades_per_eval_bar={frequency:.3f} > "
                        f"{self._settings.improve.gate.max_trades_per_eval_bar:g})")
        condition_section = "### floor_conditions\n\n" + "\n".join(condition_rows)
        if condition_detail:
            condition_section += "\n\n" + "\n".join(condition_detail)
        return "\n".join(lines) + "\n\n".join(tables) + "\n\n" + condition_section

    @staticmethod
    def _baseline_monitor_report_section(conn) -> str:
        """親専有レポートの末尾に付ける集計節。読めなければ節ごと省き、終端は止めない。"""
        from agentic_fx.loops import baseline_monitor
        try:
            body = baseline_monitor.render_monitor_section(
                baseline_monitor.monitor_summary(conn))
        except Exception:
            _log.warning("baseline monitor section omitted", exc_info=True)
            return ""
        return f"\n## {baseline_monitor.MONITOR_SECTION_TITLE}\n\n{body}\n"

    def _finalize_gate_failed(self, conn, *, ctx, backlog_id, reason, now,
                              gate_rows=(), tool_calls: int | None = None,
                              mission_outcome: str = "gate_failed",
                              report_detail: str = "",
                              activity_extra: str = "",
                              candidate: _FinalCandidate | None = None,
                              candidate_outcome: str = "gate_failed",
                              not_submitted: bool = False,
                              report_section: str = "Profitability floor detail",
                              last_result: str | None = None,
                              notice: NoticeCode) -> None:
        """§4.2 手順3/4 不合格・評価不能 → §4.3: backlog を `observation`
        (`last_result` は呼び出し元が組み立てた `reason` そのまま —
        `commit()` が `gate_failed:<...>`/`insufficient_trades:<n>` の形で
        渡す)。承認申請は出さないため mission は `completed` で終端
        (取引は止めない — R8)。staging を削除し、台帳は `DISCARDED`。

        [indicator-consumption-wiring] §2.8: `activity_extra` は activity 行
        にだけ足す補足 (`alias=<alias> cause=<reason>`)。**`last_result` /
        `report_detail` には絶対に流さない** — `reason` (固定文言) だけが
        `improvement_backlog.last_result` へ行く (遮断 8)。

        `not_submitted=True` は、収益性・取引数不足・比較不能のように
        agent に理由を区別して渡さない非提出。backlog の `last_result` は
        中立な固定文言 `observation:not_submitted` になり (`reason` は
        activity と人間向けレポートにだけ残る)、この mission が起票した行の
        `origin_outcome` も `not_submitted` になる。

        [profitability-floor] T1 Step 1-3 (2026-09-12、設計書 §3 T1-b、
        codex I6): `mission_outcome` は正常分岐 (report 作成成功) の
        gate 行・ledger 行・settle の 3 箇所すべてへ渡す branch-local な
        1 つの値 (既定 `"gate_failed"`、フロア経路は呼び出し元が
        `"unprofitable"` を渡す)。**report 作成失敗分岐は
        `outcome="report_failed"` に固定し、この引数で上書きしない**
        (既存の `report_failed` 意味論を壊さない)。`report_detail` は
        `body_md` の後段に追記する人間向けレポート専用の文字列 —
        `last_result`/`activity` には一切流さない (pin F2-7/F5-2 の
        「ラベルと数値の分離」契約)。

        [profitability-floor-fix] G1 (2026-09-13、plan `:258-263`):
        フロア経路 (`mission_outcome=="unprofitable"`) だけ、`activity`
        の `gate_failed` 行に `reason=unprofitable` と同じ行で適用閾値
        3 値 (`floor_settings_kv` — `ImproveGateSettings.snapshot()`
        由来) を足す。**`report_detail` の数値 (per-pair 8 指標) は
        ここには一切書かない** — 通常の `gate_failed` (標本不足など)
        には閾値も出ない。

        D-15 是正 (着手前検証): 設計書 §4.2 手順6「ゲート不合格・評価不能・
        observation・敗者のとき、reports に書く」に従い、`_finalize_loser`
        と**全く同じ既存の outbox 規約** (`data/improve_reports/
        improve-YYYY-MM-DD-<mission_id>.md` — F-3 是正 (検収 task12
        2026-08-27) で日付を追加) でレポートを書く。旧実装は report を
        一切書かず `run_result=None`/
        `report_state='none'` のまま終端していた
        (`tests/loops/test_improve_e2e.py::
        test_gate_failure_stops_at_report_no_approval_request` が期待する
        レポートファイルに届かなかった)。"""
        self._delete_staging(ctx)
        # [profitability-floor-fix] G1: フロア不合格 (mission_outcome=
        # "unprofitable") のときだけ同じ行に閾値 3 値を足す。他の
        # gate_failed 経路 (標本不足・pytest 不合格等) には出さない。
        floor_suffix = (
            f" {floor_settings_kv(self._settings.improve.gate)}"
            if mission_outcome == "unprofitable" and reason == "unprofitable"
            else "")
        self._activity.write(
            Category.IMPROVE, "gate_failed",
            f"mission={ctx.mission_id} reason={reason}{floor_suffix}"
            f"{activity_extra}{_tool_calls_suffix(tool_calls)}")
        body_md = (
            f"# Improve Mission {ctx.mission_id} — gate failed\n\n"
            f"reason: `{reason}`\n\nNo approval request was produced by "
            "this mission.\n")
        if report_detail:
            # [profitability-floor] T1 Step 1-3: 親専有レポート本文の
            # 後段にのみ全数値を書く。activity/last_result には流れない
            # (report_detail の呼び出し元は `reason` と混ぜていない)。
            if report_section == _INDICATOR_REPORT_SECTION:
                report_detail = report_detail[:_INDICATOR_REPORT_DETAIL_MAX]
            body_md += f"\n## {report_section}\n\n{report_detail}\n"
            if report_section == _BASELINE_REPORT_SECTION:
                body_md += self._baseline_monitor_report_section(conn)
        reports_dir = self._root / "data" / "improve_reports"
        (reports_dir / ".tmp").mkdir(parents=True, exist_ok=True)
        # D-15 是正: 設計書 §4.2 手順6/7「一時ファイル作成に失敗していたら
        # result=NULL, report_state='failed'」/ §4.3 状態表「selected →
        # レポートの一時ファイル作成に失敗 → observation
        # (report_failed:<safe_reason>)」。旧実装 (3 箇所とも) は
        # `_write_report_part` の `O_EXCL|O_NOFOLLOW` 書込失敗 (symlink 罠
        # 等) を一切捕まえておらず、`OSError` が `commit()` を突き抜けて
        # Mission が非終端のまま落ちていた
        # (`tests/loops/test_improve_e2e.py::
        # test_report_tmp_symlink_fails_closed`)。ここで捕まえて fail
        # closed の終端 tx へ倒す。
        try:
            part_path = self._write_report_part(
                reports_dir, mission_id=ctx.mission_id, body_md=body_md)
        except OSError as exc:
            prepared = self._prepare_summary(
                ctx, run_summary.PLAN_GATE_FAILED)
            conn.execute("BEGIN IMMEDIATE")
            ledger_ids = None
            try:
                ledger_ids = self._persist_ledger_in_tx(
                    conn, ctx=ctx, now=now, mission_outcome="report_failed")
                self._persist_gate_rows(
                    conn, gate_rows=gate_rows, now=now,
                    mission_id=ctx.mission_id, mission_outcome="report_failed")
                archive_id = self._settle_candidate_in_tx(
                    conn, ctx=ctx, candidate=candidate,
                    outcome=candidate_outcome, now=now)
                missions_store.finish_improve_mission(
                    conn, mission_id=ctx.mission_id, run_id=ctx.run_id,
                    slot_key=ctx.slot_key, mission_status="completed",
                    run_result=None, now=now,
                    report_state="failed",
                    backlog_transition=(
                        {"backlog_id": backlog_id, "status": "observation",
                         "last_result":
                             f"report_failed:{safe_error_text(exc)}"}
                        if backlog_id is not None else None),
                    notice=notice, tool_calls=tool_calls,
                    observation_text=None, output=prepared.output,
                    summary=self._close_summary(
                        conn, ctx, prepared, plan=run_summary.PLAN_GATE_FAILED,
                        candidate=candidate, archive_id=archive_id),
                    commit=False)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            self._settle_ledger_after_commit(
                conn, ctx=ctx, ledger_ids=ledger_ids, outcome="report_failed", now=now)
            return
        final_path = self._final_report_path(
            reports_dir, mission_id=ctx.mission_id, now=now)

        # [profitability-floor] T1 Step 1-3 (codex I6): outcome を
        # branch-local に 1 つ決めて gate 行・ledger 行・settle の 3 箇所
        # 全てへ同じ値を渡す (分裂させない)。
        outcome = mission_outcome
        prepared = self._prepare_summary(ctx, run_summary.PLAN_GATE_FAILED)
        conn.execute("BEGIN IMMEDIATE")
        ledger_ids = None
        try:
            ledger_ids = self._persist_ledger_in_tx(
                conn, ctx=ctx, now=now, mission_outcome=outcome)
            self._persist_gate_rows(
                conn, gate_rows=gate_rows, now=now,
                mission_id=ctx.mission_id, mission_outcome=outcome)
            archive_id = self._settle_candidate_in_tx(
                conn, ctx=ctx, candidate=candidate,
                outcome=candidate_outcome, now=now)
            # [unprofitable-note-hygiene] 設計書 v2.0 §2-2/§3: フロア不合格
            # (`mission_outcome=="unprofitable"`) のときだけ、この mission
            # が起票した全行 (`origin_mission_id=ctx.mission_id` — INSERT
            # 時に書かれた専用列、既存行の再利用は含まれない) の
            # `origin_outcome` を `'unprofitable'` にする。`last_result`/
            # `idea`/`idea_norm`/`status` には一切触れない — 専用列なので
            # 他の書き手 (終端・人間コマンド・note 昇格) と衝突しない
            # (CAS 不要、v1.x の `AND last_result IS NULL` は撤回)。同じ
            # tx 内 — 後段 (`finish_improve_mission` の rollback を含む)
            # が失敗すればこの UPDATE も一緒に rollback する。当該 mission
            # の選択行 (`backlog_id`) 自身が起票行でも、`origin_outcome`
            # と `last_result` は別列なので衝突しない (N11)。
            if not_submitted:
                conn.execute(
                    "UPDATE improvement_backlog SET origin_outcome='not_submitted' "
                    "WHERE origin_mission_id=?", (ctx.mission_id,))
            missions_store.finish_improve_mission(
                conn, mission_id=ctx.mission_id, run_id=ctx.run_id,
                slot_key=ctx.slot_key, mission_status="completed",
                run_result="report", now=now,
                report_path=str(final_path), report_state="prepared",
                backlog_transition=(
                    {"backlog_id": backlog_id, "status": "observation",
                     "last_result": (NOT_SUBMITTED_LAST_RESULT
                                     if not_submitted
                                     else (last_result or reason))}
                    if backlog_id is not None else None),
                notice=notice, tool_calls=tool_calls,
                observation_text=None, output=prepared.output,
                summary=self._close_summary(
                    conn, ctx, prepared, plan=run_summary.PLAN_GATE_FAILED,
                    candidate=candidate, archive_id=archive_id),
                commit=False)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        self._settle_ledger_after_commit(
            conn, ctx=ctx, ledger_ids=ledger_ids, outcome=outcome, now=now)
        self._publish_report(conn, run_id=ctx.run_id, part_path=part_path,
                             final_path=final_path, now=now)
