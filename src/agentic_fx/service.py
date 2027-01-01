"""起動シーケンス (init ウィザード・起動ガード) とサービス本体の配線 — 設計書 §8。

`build_app` が全部品 (決定論的コア + 2 つの loop + Commands) を配線し、
`run_service` が scheduler スレッド・watchdog スレッド・対話シェル/daemon 待機・
graceful shutdown を担う (Phase 1 プラン 5)。
"""
from __future__ import annotations

import dataclasses
import faulthandler
import functools
import logging
import hashlib
import os
import re
import shutil
import signal
import stat
import sys
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import wait as futures_wait
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jsonschema

from agentic_fx.backtest import eval_input
from agentic_fx.core.failure_backoff import FailureBackoff
from agentic_fx._safe_error import safe_error_text
from agentic_fx.alert import ALERT_ASK_TEXT
from agentic_fx.activity import ActivityLog, Category
from agentic_fx.commands import Commands
from agentic_fx.config import (
    day_close_before, load_env_file, load_settings, load_settings_text,
    warn_surplus_pair_rules,
)
from agentic_fx.core import landlock
from agentic_fx.core.app_state_health import UNREADABLE, AppStateHealth
from agentic_fx.core import mission_ceiling, model_trial, unit_admission
from agentic_fx.core import time_cutover
from agentic_fx.core import transitions
from agentic_fx.core.display_time import convert_or_raw
from agentic_fx.core.contracts import Clock, SystemClock
from agentic_fx.core.econ_slice_worker import CapacityMeasurer, EconSliceWorker
from agentic_fx.core.econ_window import WindowSettings, currencies_by_pair
from agentic_fx.analytics.econ_reaction_pass import ReactionCursor
from agentic_fx.analytics.econ_reaction_pass import run_pass as run_econ_reaction_pass
from agentic_fx.core.executor import Executor
from agentic_fx.core.clock_sync import ClockSyncMonitor
from agentic_fx.core.close_only import any_may_hold
from agentic_fx.core.close_only import resolve as resolve_close_only
from agentic_fx.core.health_latch import HealthLatch
from agentic_fx.core.notifier import Notifier
from agentic_fx.core.paper_broker import PaperBroker
from agentic_fx.core.paper_dd import DDPolicy, PaperDDHealth, dd_policy_for
from agentic_fx.core.scheduler import TICK_INTERVAL_SEC, Scheduler, SchedulerProgress
from agentic_fx.core.history_promote import (
    HistoryPromoteTick, eligible as history_promote_eligible, reconcile_interval)
from agentic_fx.core.history_reference import (
    HistoryReferenceTick, eligible_reference as history_reference_eligible, reference_symbols)
from agentic_fx.core.market_map_build import build_market_map
from agentic_fx.core.market_map_fetch import (
    MarketMapFetchTick, eligible as market_map_eligible)
from agentic_fx.core.weekly_review_tick import WeeklyReviewTick
from agentic_fx.core.supervisor import MissionSupervisor, SubmitResult
from agentic_fx.core.writer_admission import WriterAdmission
from agentic_fx.datafeed import bridge_observe, cache_window, sources
from agentic_fx.core.fill_quotes import PrefetchedQuotes
from agentic_fx.datafeed.ingest import Ingest
from agentic_fx.datafeed.outage import IngestTickReport, OutageStateMachine, unknown_guidance
from agentic_fx.datafeed.planner import RequirementPlanner, startup_disposition
from agentic_fx.datafeed.reference_status import reference_rows
from agentic_fx.datafeed.requirements import build_registry
from agentic_fx.core.background_fetch import BackgroundFetch
from agentic_fx.datafeed.econ_fetch import fetch_calendar
from agentic_fx.datafeed.econ_calendar import EconCalendar
from agentic_fx.datafeed.health import DataUnhealthy
from agentic_fx.datafeed.news_collector import NewsCollector
from agentic_fx.datafeed.price_provider import PriceProvider, validate_instrument_specs
from agentic_fx.logging_setup import setup_technical_logging
from agentic_fx.ops import (
    bot_health, change_requests, news_freshness_notices, paper_dd_view, settings_apply,
    settings_requests, state_error_view)
from agentic_fx.ops.kill_switch_marker_view import MARKER_PENDING_NOTICE
from agentic_fx.ops import keys as ops_keys
from agentic_fx.ops.api_server import ApiLimits, ApiServer, ApiStartError
from agentic_fx.ops.contracts import ErrorCode, OpsError
from agentic_fx.ops.events import EventStore
from agentic_fx.ops.service import OpsLimits, OpsService, plan_kill_switch_notice
from agentic_fx.ops.settings_view import SettingsView
from agentic_fx.ops.strategy_evaluation import StrategyEvaluation
from agentic_fx.ops.trade_event_sink import BUSY_RETRY_SEC, TradeEventEmitter, TradeEventSink
from agentic_fx import weekly_review, weekly_review_report, weekly_review_stops
from agentic_fx.loops import econ_signal_report, reflection_cycle
from agentic_fx.loops.mission_watch import MissionWatch
from agentic_fx.loops.reflection_cycle import ReflectionCycle
from agentic_fx.loops.summary import ANSWER_SCHEMA, trade_intent_schema
from agentic_fx.loops.trade_loop import _TRADE_TOOLS, TradeLoop
from agentic_fx.plugin import deploy_reconcile, read_model_inputs, switch
from agentic_fx.plugin.sandbox import reap_orphans, startup_diagnostics
from agentic_fx.plugin.signal_producer import SignalProducer
from agentic_fx.plugin.source_state import deployment_standing, indicator_names
from agentic_fx.policy import Policy, directives_path
from agentic_fx.runners.base import AgentRunner
from agentic_fx.runners.local_runner import LocalRunner
from agentic_fx.runners.worker_runner import WorkerRunner
from agentic_fx.signal_admission import (
    CalendarFreshnessNotice, CapacityMonitor, DeployedStrategies, SignalAdmission,
    WaitBudgetEvaluator,
    FRESHNESS_ABANDON_REASONS, TERMINAL_FRESHNESS_ABANDONED, signal_due,
)
from agentic_fx.setup import last_good, time_limit
from agentic_fx.setup.checks import (CheckReason, CheckResult, check_cli_backend,
                                     check_llama_swap, cli_candidate, is_executable_file)
from agentic_fx.setup.preflight import Finding, PreflightFailure, is_warning
from agentic_fx.setup.running_settings import RunningSettings
from agentic_fx.setup.settings_edit import atomic_write_settings
from agentic_fx.store import run_marker, signal_rescore, strategy_proposals
from agentic_fx.store import (approvals, missions, orders, signals, ohlcv, ohlcv_slices,
                             outage_facts, order_uncertainties, improve_directives)
from agentic_fx.store.db import connect, connect_readonly, init_db
from agentic_fx.store.enroll_marker import (
    ENROLL_IN_PROGRESS, EXIT_ENROLL_IN_PROGRESS, EnrollInProgress, enroll_marker_present,
)
from agentic_fx.store.setup_marker import (
    EXIT_SETUP_IN_PROGRESS, SETUP_IN_PROGRESS, SetupInProgress, format_setup_marker, remove_setup_marker,
    setup_marker_present, write_setup_marker,
)
from agentic_fx.store.instance_lock import InstanceAlreadyRunning, acquire_instance_lock
from agentic_fx.store.rag import Rag
from agentic_fx.store.setup_record import SetupRecord, read_setup_record, write_setup_record
from agentic_fx.symbols import readable_symbols
from agentic_fx.ops_setup.setup_lease import SetupLeaseBusy, acquire_setup_lease
from agentic_fx.setup.settings_migrate import CURRENT_SCHEMA_VERSION, _schema_version
from agentic_fx.store.state import StateStore
from agentic_fx.setup.pending_facts import collect_pending_facts
from agentic_fx.display_tz import region_name_warning
from agentic_fx.setup.pending_steps import pending_steps
from agentic_fx.setup.pending_text import STEP_PARAMS, render_pending_step, sanitize_param
from agentic_fx.tools import (
    plugin_loader, signal_tools,
)
from agentic_fx.tools.mission_registry import build_mission_registry
from agentic_fx.tools.registry import ToolRegistry

_log = logging.getLogger("agentic_fx.service")

def _state_store(root: Path, *, must_exist: bool = False) -> StateStore:
    return StateStore(root / "data" / "state" / "app_state.json",
                      must_exist=must_exist)


def ensure_initialized(root: Path) -> None:
    """起動の入口の確認。状態ファイルが無い・読めないときも案内して rc 2 で止める。

    壊れているときは `afx init` を勧めない (途中で失敗して導入中の印が残るため)。"""
    try:
        initialized = _state_store(root, must_exist=True).load().initialized
    except Exception as exc:  # noqa: BLE001 — traceback を出さず分類して案内する
        kind = state_error_view.failure_kind(exc) or UNREADABLE
        print(state_error_view.startup_message(kind, exc), file=sys.stderr)
        raise SystemExit(2) from None
    if not initialized:
        print("初期化が完了していません。先に `uv run afx init` を実行してください。",
              file=sys.stderr)
        raise SystemExit(2)


def _model_load_order(settings) -> list[str]:
    """trade/improve の重複除去済み順序付きリスト。異なる場合は
    improve→trade (trade を最後に置くのは意図的 — 設計書 §4.4: llama-swap
    の常駐数/VRAM/TTL 次第では後発ロードが先発を unload しうるため、
    init 終了時に取引判断で使うモデルを hot な状態で終わらせる)。"""
    trade = settings.runner.trade.model
    improve = settings.runner.improve.model
    return [trade] if trade == improve else [improve, trade]


# `/props` は**モデルをロードさせる** (llama-swap が swap/spawn する)。
# したがって呼び出し側の状況で必要な予算が 4 桁違う — 単一の timeout では
# 必ずどちらかが壊れる。実測 (2026-08-12、:8080):
#   nomic-embed-text (137M) cold 4.26s / hot 0.0003s
#   qwen3.6-35b-a3b_Q4 (35B) cold 13.86s / hot 0.0005s
# 2 周目レビューの指摘: 全経路 timeout=5 だったため improve 側 (常に cold)
# が必ず ReadTimeout → None となり、improve の ctx 行は**この機能が作られた
# 唯一の構成 (trade != improve) で永久に出なかった**。テストは MockTransport
# が即答するので 1802 passed はこの行の証拠にならない。
# 短い予算で中断すると llama-swap を swap 途中に置き去りにし、後続の trade
# smoke がそれを待つ (llama-swap-environment の TTL/incoming-request race)。
# 3 周目レビュー: cold load を跨ぎうる要求は **smoke 自身も含めて** この 1 つの
# 予算に束ねる。分離した当初は `/props` の 2 箇所だけを対象にしたため、最も
# cold-load 耐性が要る smoke の `timeout=120` が pin から漏れ、5 へ縮める変異が
# 1808 passed のまま生存した。
_COLD_LOAD_TIMEOUT = 120   # smoke 本体と、smoke 前の improve `/props`
_PROPS_TIMEOUT_HOT = 5     # smoke 直後の trade `/props`。既にロード済み


def _fetch_model_ctx(base: str, model: str, timeout: float, *, get=None) -> int | None:
    """`GET /props?model=<model>` から `default_generation_settings.n_ctx`
    を取得する。**例外境界を限定する** (codex I2) — 取得・形状のいずれかの
    失敗でも None を返し、想定外例外は伝播させて init を落とす。

    `timeout` に既定値は置かない。呼び出し側が cold / hot のどちらを踏むか
    を必ず意識させるため (既定値を置くと第 3 の呼び出し点が黙って cold に
    5 秒を割り当てて同じ欠陥が再発する)。

    `get` は `httpx.get` の代わり (途中で打ち切りたい呼び出し元が渡す)。
    """
    import httpx
    try:
        api_root = base.rstrip("/")
        if api_root.endswith("/v1"):
            api_root = api_root[:-3]
        r = (get or httpx.get)(f"{api_root}/props", params={"model": model},
                               timeout=timeout)
        r.raise_for_status()
        n_ctx = r.json()["default_generation_settings"]["n_ctx"]
    except (httpx.RequestError, httpx.HTTPStatusError, ValueError,
            TypeError, KeyError):
        return None
    if not isinstance(n_ctx, int) or isinstance(n_ctx, bool) or n_ctx <= 0:
        return None
    return n_ctx


def _check_llama_swap_result(settings, *, fetch=None) -> CheckResult:
    """Return the catalogue check in its safe, recordable form."""
    if fetch is None:
        import httpx
        fetch = httpx.get
    return check_llama_swap(settings.llama_swap.base_url, settings.runner.trade.model,
                            fetch=fetch, timeout=5)


def _check_llama_swap(settings) -> CheckResult:
    """llama-swap 接続確認 (上書き 2、プラン 9 Task 5)。一覧取得不能 /
    モデル不在 / cold-load smoke 失敗の 3 種を区別して警告する。init から
    呼ばれる (失敗は警告のみ — 取引判断 Mission は実行時に fail closed で
    保護される)。

    **対象モデルは重複除去した順序付きリスト** (`_model_load_order`)。
    trade == improve なら存在確認→smoke→/props を各 1 回。異なるなら
    improve の /props を先に (表示のみ)、trade は従来どおり最後に
    存在確認→smoke→/props (設計書 §4.4 — trade を最後に置くのは意図的。
    improve が trade と異なる場合、init に cold load 1 回分の時間が
    増えることを既知コストとして許容する)。`n_ctx` は表示のみで
    保存しない (§3 のドリフト回避 — llama-swap 側の --ctx-size 変更で
    陳腐化するため)。
    """
    import httpx
    base = settings.llama_swap.base_url
    trade_model = settings.runner.trade.model
    details: dict[str, object] = {}

    def fetch(url: str, *, timeout: float):
        try:
            response = httpx.get(url, timeout=timeout)
            response.raise_for_status()
            payload = response.json()
            details["ids"] = [m.get("id") for m in payload.get("data", [])
                              if isinstance(m, dict)]
            return response
        except (httpx.RequestError, httpx.HTTPStatusError,
                ValueError, TypeError) as error:
            details["error"] = error
            raise

    result = _check_llama_swap_result(settings, fetch=fetch)
    if result.reason_code is CheckReason.CONNECT_ERROR:
        error = details.get("error", "unknown error")
        print(f"警告: llama-swap のモデル一覧を取得できません ({error})。"
              "取引判断 Mission は失敗として記録されます。")
        return result

    ids = details.get("ids", [])
    if result.reason_code is CheckReason.MODEL_NOT_FOUND:
        print(f"警告: モデル '{trade_model}' が llama-swap の /models に存在しません。"
              f"alias 設定を確認してください (存在: {ids})")
        return result

    order = _model_load_order(settings)
    if len(order) == 2:
        # improve はここが初回接触なので**必ず cold**。smoke と同額を積む
        improve_ctx = _fetch_model_ctx(base, order[0], _COLD_LOAD_TIMEOUT)
        if improve_ctx is not None:
            print(f"improve model '{order[0]}' ctx {improve_ctx}")

    try:
        # cold-load smoke: TTL unload 後の初回 Mission がロード時間で
        # timeout しないよう、1 トークン生成でロードを促す
        r = httpx.post(f"{base}/chat/completions",
                       json={"model": trade_model, "max_tokens": 1,
                             "messages": [{"role": "user", "content": "ping"}]},
                       timeout=_COLD_LOAD_TIMEOUT)
        r.raise_for_status()
    except (httpx.RequestError, httpx.HTTPStatusError) as e:
        print(f"警告: モデル '{trade_model}' の cold-load smoke に失敗しました ({e})。"
              "初回 Mission が timeout する可能性があります。")
        return CheckResult("llama_swap", "unverified", CheckReason.CONNECT_ERROR,
                           datetime.now(timezone.utc))

    # trade は直前の smoke でロード済みなので hot
    trade_ctx = _fetch_model_ctx(base, trade_model, _PROPS_TIMEOUT_HOT)
    if trade_ctx is not None:
        print(f"llama-swap OK (model '{trade_model}' loaded, ctx {trade_ctx})")
    else:
        print(f"llama-swap OK (model '{trade_model}' loaded)")
    return result


_SECRET_ENV_PATTERNS = ("_API_KEY", "TOKEN", "SECRET", "WEBHOOK",
                        "ANTHROPIC_", "OPENAI_")


def _resolve_cli_bin(bin_value: str, *, require_elf: bool) -> Path:
    import shutil

    # opencode の既定 bin "~/.opencode/bin/opencode" (チルダ入り) 対応
    # (検収実測 2026-08-30): which は "~" を展開しないため、まず展開する。
    # claude ("claude" = PATH 解決) / codex (絶対パス) には無影響。
    bin_value = str(Path(bin_value).expanduser())
    resolved = cli_candidate(bin_value, which=shutil.which)
    if resolved is None:
        raise PreflightFailure(
            "bin_not_found",
            f"runner CLI bin {bin_value!r} not found on PATH nor an "
            "absolute path")
    path = Path(resolved).resolve()
    if not is_executable_file(path):
        raise PreflightFailure(
            "bin_not_found", f"runner CLI bin {path} is not an executable file")
    if require_elf:
        with open(path, "rb") as f:
            magic = f.read(4)
        if magic != b"\x7fELF":
            raise PreflightFailure(
                "cli_not_elf",
                f"runner.codex.bin {path} is not an ELF binary (vendor "
                "native required — node wrappers like 'codex.js' are "
                "rejected; find the vendor bin under "
                "'@openai/codex-linux-x64/vendor/.../bin/codex')")
    return path


def _check_cli_version(bin_path: Path) -> bytes | str | None:
    import subprocess

    try:
        r = time_limit.run([str(bin_path), "--version"], timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise PreflightFailure(
            "version_check_failed", f"runner CLI --version check failed: {e}") from e
    if r.returncode != 0:
        raise PreflightFailure(
            "version_check_failed",
            f"runner CLI --version exited {r.returncode} for {bin_path}")
    return r.stdout


def _check_opencode_version(bin_path: Path) -> None:
    """v2 は、隔離の下で起動できない (自分自身を子の server として起こす) ので断る。"""
    out = _check_cli_version(bin_path)
    text = out.decode("utf-8", "replace") if isinstance(out, bytes) else out or ""
    major = re.match(r"\s*(?:opencode\s+)?v?(\d+)\.", text)
    if major is not None and int(major[1]) >= 2:
        raise PreflightFailure(
            "version_check_failed",
            f"opencode {major[1]}.x is not supported by the isolated improve runner "
            f"(use 1.x): {bin_path}")


def _check_credentials_file(path_str: str, *, label: str) -> None:
    path = Path(path_str).expanduser()
    if not path.is_file():
        raise PreflightFailure(
            "credentials_missing",
            f"{label} credentials file not found: {path} "
            "(run the CLI's login flow first)")


def _read_proc_self_environ_names() -> set[str]:
    """`/proc/self/environ` (このプロセスの exec 時点の初期 env) のキー名
    集合を返す (設計書 §1.4-⑤: `python-dotenv` の `load_dotenv()` は
    `os.environ` に setenv するだけで `/proc/self/environ` には現れない —
    B1 の再発防止。`monkeypatch.setenv`/`os.environ[...] = ...` もこの
    ブロックを書き換えない、Linux 前提)。"""
    with open("/proc/self/environ", "rb") as f:
        raw = f.read()
    names: set[str] = set()
    for chunk in raw.split(b"\0"):
        if not chunk:
            continue
        key, _sep, _value = chunk.partition(b"=")
        names.add(key.decode("utf-8", errors="replace"))
    return names


def _check_service_initial_env_has_no_secrets(
        settings, *, which: str = "improve", backend: str = "claude",
        read_initial_env_names=_read_proc_self_environ_names) -> None:
    """検査⑤ (設計書 §1.4、裁定 R3): サービス自身の**初期 env**
    (`/proc/self/environ` 相当。既定 seam = `_read_proc_self_environ_names`) に
    秘密名パターンがあれば起動拒否する。`.env`→`load_dotenv()` で
    `os.environ` にのみ現れるキーは対象外 (設計が明示的に許容している —
    exported shell env にだけ秘密を置くな、という検査)。`settings` の
    `service.secret_env_allowlist` は完全一致する名前だけを除外する。"""
    names = read_initial_env_names()
    allowlist = set(settings.service.secret_env_allowlist)
    # #94 (verified-round1.md 1-B): `_SECRET_ENV_PATTERNS` は大文字のみ
    # なので、照合前に `k.upper()` を掛けて小文字/混在の env 名 (`my_api_key`
    # 等) も検出する。
    def _matched_pattern(k: str) -> str | None:
        upper = k.upper()
        for pat in _SECRET_ENV_PATTERNS:
            if pat in upper:
                return pat
        return None

    matches: dict[str, str] = {}
    excluded_by_allowlist: list[str] = []
    for k in names:
        # `errors="replace"` で復号した名前 (U+FFFD を含む) は元の生バイト列を
        # 特定できないため、allowlist の完全一致対象から外す (fail-closed —
        # 通常の検査に回す)。
        if "\ufffd" not in k and k in allowlist:
            if _matched_pattern(k) is not None:
                excluded_by_allowlist.append(k)
            continue
        pat = _matched_pattern(k)
        if pat is not None:
            matches[k] = pat
    if excluded_by_allowlist:
        _log.warning(
            "secret_env_allowlist により次の名前を検査⑤から除外した: %s "
            "— 同 UID の CLI worker は /proc/<pid>/environ からこの値を"
            "読める", sorted(excluded_by_allowlist))
    if matches:
        patterns_hit = sorted(set(matches.values()))
        raise PreflightFailure(
            "secret_env_present",
            f"{which}+{backend} backend refuses to start: service initial env "
            f"contains secret-like variable name(s) {list(matches)!r} — same-UID "
            "CLI worker can read this service's /proc/<pid>/environ "
            f"(R10) (matched pattern(s) {patterns_hit!r}). Put secrets in "
            ".env, not exported shell env. If a name is NOT a secret, either "
            "unset it before starting the service, or add its exact name to "
            "service.secret_env_allowlist in settings.yaml.")


def _check_cli_backend(settings, *, which: str,
                       findings: list[Finding] | None = None,
                       verified: dict[str, list[PreflightFailure]] | None = None,
                       check_secret_env: bool = True):
    """<!-- precheck 2026-08-22: T1-M14 --> CLI backend 起動時検査 ①②③⑤
    (設計書 §1.4)。`which` は `"trade"` か `"improve"` — `getattr(settings.runner,
    which)` で対象の `RunnerChoice` を選ぶ。backend=local の環境では一切
    走らない。**④ (codex サブスク期限の起動時検査) は撤去済み**
    (test-hygiene T4、2026-09-12): 実 `~/.codex/auth.json` (codex CLI
    0.150.1) に `chatgpt_subscription_active_until` キーが存在せず、
    4 run 連続で「キーが無い」WARNING が空振りしていたため。サブスク上限・
    認証失効は codex 自身が実行時に返す stderr 文言 (`usage limit` /
    `try again at` / `401 Unauthorized`) を
    `cli_runner.CLI_STDERR_FATAL_PATTERNS` (`cli_stderr_fatal`) で検知する
    側に寄せた — 起動時検査ではなく実行時検知。

    **Minor 14 の再発防止**: 旧実装 (`_check_improve_backend`) は
    `settings.runner.improve` しか見なかったため、`runner.trade.backend=claude`
    構成では bin 解決も `--version` も認証ファイルもどれも未検査のまま
    Mission 実行時に初めて失敗していた (config は `trade.backend: claude`
    を許容する — trade+codex のみ拒否)。

    **段 0 F1 是正**: `_resolve_cli_bin` が解決した絶対パスを、検証済みの
    `settings` (`model_copy` で差し替えた新インスタンス) として呼び出し元へ
    返す — 呼び出し元 (`build_app`) はこの戻り値で自身の `settings` を
    差し替えること。旧実装は解決結果を捨てて `None` を返していたため、
    `factory.build_runner`/`mission_worker._exec_closure_for` は生の
    (相対のことがある) 設定値をそのまま使い続けていた。既定 config
    (`runner.claude.bin: "claude"`、相対) では `launcher.build_launcher_argv`
    が `ValueError` で拒否するのが Mission 実行時になって初めて判明する
    (起動時検査①②③⑤は `shutil.which` 解決後の絶対パスで通ってしまうため
    検出できない)。

    検査⑤ (`_check_service_initial_env_has_no_secrets`) は claude/codex
    共通 (backend=local を除く全 CLI backend) で 1 回だけ呼ぶ — 段 0 申し送り
    1: 旧実装は claude 分岐でしか呼んでいなかったが、improve worker は
    codex/opencode 分岐でも同 UID で `/proc/<pid>/environ`
    を読めるため脅威モデルは同一。

    **warning に分類される失敗** (bin が見つからない・認証ファイルが無い・`--version` が通らない) は起動を
    拒否しない。`findings` に積み、WARNING を 1 行書く。bin を解決できていれば
    その絶対パスは書き戻した settings を返す (認証・version が通らなくても同じ)。
    解決できなかったときは settings をそのまま返し、mission は実行時に fail closed で
    止まる。分類は `setup.preflight.is_warning` の 1 箇所。fatal は従来どおり例外。

    `verified` を渡すと (backend, which) ごとの検査結果を共有する。同じ組を再び検査する
    ときは前回の結果を使う。"""
    choice = getattr(settings.runner, which)
    backend = choice.backend
    if backend == "local":
        return settings
    key = (backend, which)
    if verified is not None and key in verified:
        for failure in verified[key]:
            _log.warning("%s+%s backend を確認できませんでした (%s): %s",
                         which, backend, failure.code, failure)
    else:
        failures: list[PreflightFailure] = []
        try:
            settings, failures = _check_cli_backend_steps(settings, backend)
        except PreflightFailure as exc:
            if not is_warning(exc.code):
                raise
            failures = [exc]
        for failure in failures:
            if not is_warning(failure.code):
                raise failure
        for failure in failures:
            _log.warning("%s+%s backend を確認できませんでした (%s): %s",
                         which, backend, failure.code, failure)
            if findings is not None:
                findings.append(Finding(failure.code, str(failure)))
        if verified is not None:
            verified[key] = failures
    if check_secret_env:
        _check_service_initial_env_has_no_secrets(settings, which=which, backend=backend)
    return settings


def _after_resolve(checks) -> list[PreflightFailure]:
    """bin の解決後に行う検査を全て走らせ、失敗を全部集めて返す (投げない)。"""
    failures: list[PreflightFailure] = []
    for check in checks:
        try:
            check()
        except PreflightFailure as exc:
            failures.append(exc)
    return failures


def _check_cli_backend_steps(settings, backend: str):
    """bin の解決 → 解決済み絶対パスの書き戻し → version / 認証ファイルの検査。

    `(settings, failures)` を返す。bin が解決できなかった失敗と opencode 未検証は
    そのまま投げる (書き戻すものが無い)。解決後の失敗は投げずに返すので、warning
    でも絶対パスは書き戻した settings が呼び出し元に届く。"""
    if backend == "claude":
        bin_path = _resolve_cli_bin(settings.runner.claude.bin, require_elf=False)
        credentials_file = settings.runner.claude.credentials_file
        settings = settings.model_copy(update={
            "runner": settings.runner.model_copy(update={
                "claude": settings.runner.claude.model_copy(
                    update={"bin": str(bin_path)})})})
        failures = _after_resolve((
            lambda: _check_cli_version(bin_path),
            lambda: _check_credentials_file(credentials_file, label="claude")))
    elif backend == "codex":
        bin_path = _resolve_cli_bin(settings.runner.codex.bin, require_elf=True)
        provider = settings.runner.codex.provider
        auth_file = settings.runner.codex.auth_file
        settings = settings.model_copy(update={
            "runner": settings.runner.model_copy(update={
                "codex": settings.runner.codex.model_copy(
                    update={"bin": str(bin_path)})})})
        checks = [lambda: _check_cli_version(bin_path)]
        if provider == "chatgpt":
            # codex のサブスク期限は起動時に検査しない (認証ファイルに期限相当の
            # キーが無い)。期限切れは codex 自身が実行時に 401 / usage limit で返すので、
            # `cli_runner.CLI_STDERR_FATAL_PATTERNS` で検知する。
            checks.append(lambda: _check_credentials_file(auth_file, label="codex"))
        failures = _after_resolve(checks)
    elif backend == "opencode":
        if not settings.improve.llama_swap_verified:
            raise PreflightFailure(
                "opencode_unverified",
                "runner.improve.backend='opencode' requires "
                "improve.llama_swap_verified=true (set only after "
                "`afx check backend --backend opencode` passes)")
        bin_path = _resolve_cli_bin(settings.runner.opencode.bin, require_elf=True)
        settings = settings.model_copy(update={"runner": settings.runner.model_copy(
            update={"opencode": settings.runner.opencode.model_copy(
                update={"bin": str(bin_path)})})})
        failures = _after_resolve((lambda: _check_opencode_version(bin_path),))
    else:
        failures = []
    return settings, failures


def _record_check(result: CheckResult) -> dict[str, str]:
    data = {"result": result.result, "at": result.at.isoformat()}
    if result.reason_code is not None:
        data["reason_code"] = result.reason_code.value
    return data


def _runner_check_result(settings, *, which: str) -> CheckResult:
    choice = getattr(settings.runner, which)
    if choice.backend == "local":
        return check_llama_swap(settings.llama_swap.base_url, choice.model,
                                fetch=__import__("httpx").get, timeout=5)
    if choice.backend == "claude":
        return check_cli_backend("claude", settings.runner.claude.bin,
                                 settings.runner.claude.credentials_file)
    if choice.backend == "codex":
        credentials = (settings.runner.codex.auth_file
                       if settings.runner.codex.provider == "chatgpt" else None)
        return check_cli_backend("codex", settings.runner.codex.bin, credentials,
                                 require_elf=True)
    return check_cli_backend("opencode", settings.runner.opencode.bin, None,
                             require_elf=True)


def _non_interactive_record(settings, price: CheckResult, trade: CheckResult,
                            improve: CheckResult, *, daemon: bool | None = None) -> SetupRecord:
    record = SetupRecord({
        "version": 1,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "mode": "non-interactive",
        "settings_schema_version": settings.schema_version,
        "price": _record_check(price),
        "llm_trade": _record_check(trade),
        "llm_improve": _record_check(improve),
        "bridge_plan": "planned",
        "history": {"source": settings.datafeed.primary},
        "indicators": {"installed": 0},
        "api": {"enabled": settings.api.enabled, "result": "unchecked"},
        "ops": {},
        "isolation": {"admitted": "unknown"},
        "linger": {"state": "not_checked"},
        "start": {"result": "skipped"},
        "unit": "not_installed",
    })
    if daemon is not None:
        record.data["daemon"] = daemon
    return record


class _NotRegularFile(Exception):
    pass


def _read_regular_file(path: Path) -> bytes:
    """symlink を辿らず、通常ファイルだけを読む (FIFO 等で塞がらない)。"""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _NotRegularFile()
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read()
    finally:
        os.close(fd)


def run_init(root: Path, *, config_file: Path | None = None) -> int:
    root = Path(root).resolve()
    cfg_dir = root / "config"
    example = cfg_dir / "settings.yaml.example"
    target = cfg_dir / "settings.yaml"
    if not root.is_dir() or not example.is_file():
        print(f"settings.yaml.example が見つかりません: {example}", file=sys.stderr)
        return 2
    if config_file is not None and target.exists():
        print(f"settings.yaml は既に存在するため上書きしません: {target}", file=sys.stderr)
        return 1
    source = Path(config_file) if config_file is not None else (target if target.exists() else example)
    try:
        if config_file is not None:
            source_text = _read_regular_file(source).decode("utf-8")
        else:
            source_text = source.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError, _NotRegularFile):
        print("設定ファイルを読めません: 通常ファイルのみ指定できます", file=sys.stderr)
        return 1
    version, reason = _schema_version(source_text)
    if reason is not None:
        print(reason, file=sys.stderr)
        return 1
    if version < CURRENT_SCHEMA_VERSION:
        print("settings の版が古いため非対話では移行しません。`afx init` (対話) で移行します",
              file=sys.stderr)
        return 1
    if version > CURRENT_SCHEMA_VERSION:
        print("settings の版が新しすぎます。afx を更新してください", file=sys.stderr)
        return 1
    try:
        settings = load_settings_text(source_text)
    except Exception as error:
        print(f"settings の検証に失敗しました: {error}", file=sys.stderr)
        return 1
    try:
        lease = acquire_setup_lease(root)
    except SetupLeaseBusy:
        print("初期設定は別の操作が実行中のため開始できません。", file=sys.stderr)
        return 2
    try:
        try:
            lease.acquire_instance_lock()
        except InstanceAlreadyRunning:
            print("サービスが稼働中のため初期設定を開始できません。", file=sys.stderr)
            return 2
        write_setup_marker(root, format_setup_marker(
            "commit", datetime.now(timezone.utc).isoformat(),
            hashlib.sha256(source_text.encode("utf-8")).hexdigest()))
        if not target.exists():
            last_good.discard_if_account_differs(root, settings)
            atomic_write_settings(target, source_text)
            print(f"作成: {target} (必要に応じて編集してください)")

        (root / "logs").mkdir(parents=True, exist_ok=True)
        setup_technical_logging(root / "logs", settings.logging.level)

    # init_db は既存 DB のスキーマが旧形式なら移行 (例: ohlcv v1→v2 の table
    # rebuild) を実行する。移行が必要な場合は init_db が自動で
    # agentic.db.bak-ohlcv-v2 を作ってから rebuild する (db._migrate_ohlcv_v2
    # 参照) が、サービスは停止した状態で実行すること (WAL 越しの同時書き込み
    # は想定していない)。
        conn = connect(root / "data" / "agentic.db")
        init_db(conn, root=root)

        clock = SystemClock()

    # 価格ソースの接続確認。**DataUnhealthy は警告に留めて init は成功させる**
    # (オフライン環境でも初期化を完了できるようにする。データ不健全時に取引を
    # 止める本防御線はサービス起動後の fail closed — 設計書 §5)。
    # ただし DataUnhealthy 以外は握り潰さない: 設定ミスや実装バグまで警告に
    # 落とすと init が「常に成功する」だけのコマンドになり、確認の意味が
    # 無くなる。この確認は state 更新より前に置いてあるので、想定外の例外で
    # 落ちた場合は未初期化のまま残り、起動ガードが引き続き止める。
        try:
            source_name = PriceProvider(conn, settings, clock, readonly=True).healthcheck(
                settings.pairs[0])   # pairs は空を config が弾く (min_length=1)
        except DataUnhealthy as e:
        # safe_error_text を再度通す (多層防御)。init の標準出力は人が見て
        # コピペする場所で、技術ログより秘密が漏れたときの帰結が重い
            print(f"警告: 価格ソースに接続できません ({safe_error_text(e)})。"
                  "サービス起動後は fail closed で保護されます。")
            price_result = CheckResult("price", "unverified", CheckReason.CONNECT_ERROR,
                                       datetime.now(timezone.utc))
        else:
        # 確認したペアを明示する。config は複数ペアを許すが healthcheck は
        # 先頭 1 ペアしか見ないため、無限定の「OK」は 2 ペア目以降が壊れて
        # いても OK に見える (レビュー指摘 Minor-3)。
            print(f"価格ソース OK ({settings.pairs[0]}, source={source_name})")
            price_result = CheckResult("price", "ok", None, datetime.now(timezone.utc))

    # llama-swap 接続確認 (プラン 5 — 上書き 2)。失敗は警告のみ (init は成功させる)。
        llama_result = _check_llama_swap(settings)
        if not isinstance(llama_result, CheckResult):
            llama_result = CheckResult("llama_swap", "unverified", CheckReason.CONNECT_ERROR,
                                       datetime.now(timezone.utc))
        trade_result = _runner_check_result(settings, which="trade")
        improve_result = _runner_check_result(settings, which="improve")

        previous = read_setup_record(root)
        kept = (previous.record.data.get("daemon") if previous.state == "ok" else None)
        write_setup_record(root, _non_interactive_record(
            settings, price_result, trade_result, improve_result,
            daemon=kept if isinstance(kept, bool) else None))
        store = _state_store(root)
        store.update(initialized=True)

        ActivityLog(root / "logs" / "activity.log").write(
            Category.SYSTEM, "init_completed", f"pairs={settings.pairs}")
        remove_setup_marker(root)
        print("初期化が完了しました。`uv run afx` でサービスを起動できます。")
        return 0
    finally:
        lease.close()


# ---- サービス本体配線 (プラン 5) -------------------------------------------


@dataclass
class App:
    conn_core: object
    conn_shell: object
    settings: object
    state: object
    activity: object
    broker: object
    executor: object
    provider: object
    econ: object
    collector: object
    rag: object
    trade_loop: object
    reflection: object
    scheduler: object
    commands: object
    registry: object
    # [indicator-consumption-wiring] T3 Step 3-2: 起動時に構築した二相
    # inventory の正本。`approved_plugins` は `inventory_result.inventory.
    # metas` と同じ list (producer/registry が実際に使う値そのもの)。
    inventory_result: object
    approved_plugins: object
    core_lock: threading.RLock
    mission_watch: MissionWatch
    notifier: object
    runner: object
    owns_runner: bool
    clock: object
    instance_lock: object
    supervisor: object
    improve_supervisor: object
    conn_supervisor: object
    stop_event: threading.Event = field(default_factory=threading.Event)
    progress: SchedulerProgress = field(default_factory=SchedulerProgress)
    health_latch: HealthLatch = field(default_factory=HealthLatch)
    watchdog_heartbeat: float = field(default_factory=time.monotonic)
    fatal_reason: str | None = None
    ingest: object | None = None
    outage: object | None = None
    # 指値の約定前の検査に使う気配の先取り (scheduler と同じもの)
    fill_quotes: object | None = None
    failure_reports: FailureBackoff = field(default_factory=FailureBackoff)
    # 操作 API と対話シェルが共有する ops 層 (conn_ops は ops レーン専用の接続)。
    ops: object | None = None
    conn_ops: object | None = None
    # 起動時回復が済んだときだけ listener を開く。
    ops_recovered: bool = False
    api: object | None = None
    # build_app が解決した root (起動時表示が記録を読むために使う)。
    root: Path | None = None
    # 設定の反映の進行役 (daemon の起動だけが付ける)
    settings_apply: object | None = None
    # 正常に動いた設定を控える役 (設定 file で起動した daemon だけが付ける)
    good_settings: object | None = None
    conn_signal: object | None = None
    # 待機上限の実測 warning の評価器が使う接続と、signal 起動に関わる観測の束
    conn_admission: object | None = None
    admission: object | None = None
    # scheduler の DB 書込み要求フラグ (worker はこれを見て新しい transaction を譲る)
    writer_admission: object | None = None
    signal_connection_failures: int = 0
    # 取引 event の observer 登録と書き込み thread (settings の notify.trade_events が真のときだけ)。
    trade_event_sink: object | None = None
    trade_event_token: object | None = None
    # slice worker と、その専用の読取接続・書込み接続 (書込みは busy_timeout 0)。
    econ_worker: object | None = None
    # 容量測定の thread (専用の読取接続はその thread が開いて閉じる)。
    econ_measurer: object | None = None
    conn_econ_read: object | None = None
    conn_econ_write: object | None = None
    econ_health: object | None = None
    econ_status_cache: object | None = None
    # 週次の確定の専用 thread (scheduler の tick が起こす)
    weekly_review_tick: object | None = None
    # 取り込み済みの足を履歴へ写す専用 thread (scheduler の tick が起こす)
    history_promote_tick: object | None = None
    # 参照銘柄の履歴を bridge から取る専用 thread (scheduler の tick が起こす)
    history_reference_tick: object | None = None
    market_map_tick: object | None = None
    # ニュースと経済指標の裏の取得。停止はこれらの終了を待つ
    fetches: tuple = ()
    # 決済だけの通貨について起動画面に出す文
    close_only_notices: tuple[str, ...] = ()
    # 起動の時点で、保護を確かめられないと分かっている通貨
    protection_unverified: tuple[str, ...] = ()

    def close(self, *, busy_resources: frozenset[str] = frozenset()) -> list[str]:
        skipped: list[str] = []
        resources = [
            # scheduler と supervisor は止まっている。observer を外してから sink を止める。
            ("trade_event_observer", lambda: transitions.unobserve(self.trade_event_token)
             if self.trade_event_token is not None else None),
            ("trade_event_sink", lambda: self.trade_event_sink.stop()
             if self.trade_event_sink is not None else None),
            ("runner", lambda: self.runner.close()
             if self.owns_runner and hasattr(self.runner, "close") else None),
            ("rag", self.rag.close),
            ("ops", lambda: self.ops.shutdown() if self.ops is not None else None),
            ("conn_ops", lambda: self.conn_ops.close()
             if self.conn_ops is not None else None),
            ("conn_supervisor", self.conn_supervisor.close),
            ("conn_signal", lambda: self.conn_signal.close()
             if self.conn_signal is not None else None),
            ("conn_admission", lambda: self.conn_admission.close()
             if self.conn_admission is not None else None),
            ("conn_econ_read", lambda: self.conn_econ_read.close()
             if self.conn_econ_read is not None else None),
            ("conn_econ_write", lambda: self.conn_econ_write.close()
             if self.conn_econ_write is not None else None),
            ("conn_core", self.conn_core.close),
            ("conn_shell", self.conn_shell.close),
            ("instance_lock", self.instance_lock.close),
        ]
        for name, closer in resources:
            if name in busy_resources:
                skipped.append(name)
                continue
            try:
                closer()
            except Exception as e:  # noqa: BLE001 — continue closing owned resources
                _log.warning("App.close: %s failed: %s", name, safe_error_text(e))
        return skipped


# service.py:get_bars の既定引数 (datafeed/price_provider.py:get_bars) と
# 同じ値。ここが乖離すると保持期間検証が実際の要求と食い違う。
_DEFAULT_LOOKBACK_DAYS = 5


def _validate_cache_retention(settings) -> None:
    """起動時ガード: datafeed.cache_retention_days が構成済み intervals の
    live_window_days 最大値を下回っていないか (設計書 D2)。

    enabled に関わらず全既知チェーン source (mt5/twelvedata/yfinance) で
    検証する — config の enabled は運用中いつでも切り替わりうるため、
    「今 enabled な source だけ」を基準にすると、後から別 source を有効化
    した瞬間にキャッシュフォールバックが黙って壊れる余地を残す。
    """
    d = settings.datafeed
    # ``cache_retention_days`` has a Pydantic default for legacy files.  A
    # new-style raw ``retention`` mapping must not be mistaken for an explicit
    # legacy setting merely because that default was populated.
    if d.retention is not None:
        return
    for interval in d.intervals:
        for source in sources.NATIVE_INTERVALS:
            try:
                needed = cache_window.live_window_days(
                    source, interval, _DEFAULT_LOOKBACK_DAYS)
            except DataUnhealthy:
                continue  # この source は interval を提供も導出もできない
            if needed > d.cache_retention_days:
                raise PreflightFailure(
                    "cache_retention_inconsistent",
                    f"datafeed.cache_retention_days={d.cache_retention_days} "
                    f"日は interval={interval!r} (source={source!r}) が要求 "
                    f"する {needed} 日を下回っています — "
                    "datafeed.cache_retention_days を "
                    f"{needed} 以上に増やすか、datafeed.intervals から "
                    f"{interval!r} を外してください")


# sqlite に渡せる整数の上限
_SQLITE_MAX_INT = 2**63 - 1


def _check_settings_only(settings) -> None:
    """型の検証を通っても、値だけで起動が落ちる項目。起動はこれを部品を作る前にも呼ぶ。"""
    try:
        validate_instrument_specs(settings.pairs)
    except DataUnhealthy as e:
        raise PreflightFailure("settings_invalid", f"pairs: {e}", "pairs") from e
    if settings.logging.level.upper() not in logging.getLevelNamesMapping():
        raise PreflightFailure(
            "settings_invalid", f"logging.level: unknown level {settings.logging.level!r}",
            "logging.level")
    try:
        timedelta(seconds=settings.datafeed.closed_bar_grace_sec)
    except OverflowError as e:
        raise PreflightFailure(
            "settings_invalid", "datafeed.closed_bar_grace_sec: 値が大きすぎます",
            "datafeed.closed_bar_grace_sec") from e
    for name in ("signal_lease_min", "signal_requeue_max"):
        if getattr(settings.plugin, name) > _SQLITE_MAX_INT:
            raise PreflightFailure("settings_invalid", f"plugin.{name}: 値が大きすぎます",
                                   f"plugin.{name}")


def _validate_startup(settings) -> None:
    """起動時ガード (上書き 4): pairs 非空 + 実使用 schema の構文検証。

    配線ミス (例: 壊れた schema 定義) を起動時の RuntimeError で殺す —
    サイレントに Mission が全滅する事態を避ける。
    """
    if not settings.pairs:
        raise PreflightFailure(
            "pairs_empty", "settings.pairs が空です (pairs に通貨ペアを 1 つ以上指定してください)")
    _check_settings_only(settings)
    schemas = (trade_intent_schema(settings.pairs), ANSWER_SCHEMA,
              reflection_cycle._SCHEMA)
    for schema in schemas:
        try:
            jsonschema.Draft202012Validator.check_schema(schema)
        except jsonschema.exceptions.SchemaError as e:
            raise PreflightFailure(
                "settings_invalid", f"invalid tool/output schema: {e}", "pairs") from e
    if settings.datafeed.primary not in ohlcv.KNOWN_OHLCV_SOURCES:
        raise PreflightFailure(
            "datafeed_primary_unknown",
            f"settings.datafeed.primary={settings.datafeed.primary!r} "
            f"is not a known source (known: {sorted(ohlcv.KNOWN_OHLCV_SOURCES)})")
    _validate_cache_retention(settings)


def _startup_plugin_dispositions(settings, plugins, activity):
    """Reject impossible core windows and remove impossible optional plugins."""
    registry = build_registry(settings, plugins)
    planner = RequirementPlanner()
    source = settings.datafeed.primary
    storage_source = "mt5-live" if source == "mt5" else source
    legacy_days = (None if settings.datafeed.retention is not None
                   else settings.datafeed.cache_retention_days)
    retention = ohlcv.build_retention_plan(
        settings.datafeed.retention, legacy_days=legacy_days,
        required_intervals=registry.required_intervals)
    disabled: set[str] = set()
    for requirement in registry.entries:
        native = "1h" if requirement.interval in {"4h", "1d", "1wk"} else requirement.interval
        result = planner.plan(source, native, requirement.required_closed_bars,
                              consumer=requirement.consumer_id)
        disposition = startup_disposition(requirement, result)
        if disposition == "enabled":
            cutoff = retention.cutoffs.get((storage_source, native))
            required_days = result.days
            retained_days = (0 if cutoff is None else
                             (datetime.now(timezone.utc) - cutoff).total_seconds() / 86400)
            if cutoff is None or retained_days < required_days:
                disposition = "reject_startup" if requirement.hard else "disabled"
                detail = (f"retention_days={retained_days:g} required_days={required_days}")
                reason = (f"{requirement.consumer_id}: {requirement.reason}; "
                          f"source={source} interval={native} {detail}")
                if disposition == "reject_startup":
                    raise PreflightFailure(
                        "plugin_retention_short",
                        "core closed-bar requirement is structurally unavailable: " + reason)
                disabled.add(requirement.consumer_id)
                activity.write(Category.SYSTEM, "plugin_closed_bars_disabled",
                               f"{reason} (retention structurally unavailable)",
                               ref_id=requirement.consumer_id)
                continue
        if disposition == "enabled":
            continue
        detail = result.insufficient
        reason = (f"{requirement.consumer_id}: {requirement.reason}; "
                  f"source={source} interval={native} "
                  f"required={requirement.required_closed_bars} "
                  f"capability_days={detail.capability if detail else None}")
        if disposition == "reject_startup":
            raise PreflightFailure(
                "plugin_retention_short",
                f"core closed-bar requirement is structurally unavailable: {reason}")
        disabled.add(requirement.consumer_id)
        activity.write(Category.SYSTEM, "plugin_closed_bars_disabled",
                       f"{reason} (structurally unavailable)",
                       ref_id=requirement.consumer_id)
    return [plugin for plugin in plugins
            if getattr(plugin, "name", None) not in disabled]


def _warn_strategy_timeframe_mismatches(settings, plugins) -> None:
    decision_timeframe = settings.datafeed.decision_timeframe
    for plugin in plugins:
        if (getattr(plugin, "kind", None) == "strategy"
                and plugin.timeframe != decision_timeframe):
            _log.warning(
                "strategy timeframe %s differs from decision timeframe %s "
                "(plugin=%s); signal は strategy の足でしか更新されず、"
                "get_signals は status を問わず 24h 分を返す。"
                "consumed / abandoned の行は再提案しない",
                plugin.timeframe, decision_timeframe, plugin.name)


# mission 実行中の commit-pre 相 (claim 直後、consume 直前) で行う quote/
# spec 取得等のネットワーク呼出し分の余白。worker 1 回の上限 Cw だけを
# signal_lease_min の下限にすると、lease が Cw ちょうど過ぎた直後の
# commit-pre で切れて reclaim_expired に先を越され、consume の CAS が
# 不一致で判断が捨てられる窓が Cw と signal_lease_min の間に残ったまま
# になる。
LEASE_COMMIT_MARGIN_SEC = 60.0


def _check_mission_ceilings(settings, activity) -> None:
    """判断足幅と mission 上限を突き合わせる。

    worker 1 回の上限 Cw が判断足幅以上なら 1 確定足に 1 回の判断が構造的に
    成立しないので起動を拒否する。dispatch 全体の上限 Cd が足幅以上でも
    起動は妨げず WARNING を 1 回書く (実際の見送り・合流は稼働中の
    cron_mission_deferred / cron_mission_coalesced で観測する)。
    """
    timeframe = settings.datafeed.decision_timeframe
    width_sec = settings.datafeed.decision_timeframe_width.total_seconds()
    cw = mission_ceiling.worker_ceiling(settings)
    if cw.total >= width_sec:
        raise PreflightFailure(
            "mission_ceiling_violation",
            f"判断足 {timeframe} ({width_sec:.0f} 秒) に対し worker 1 回の上限 "
            f"Cw {cw.total:.0f} 秒 ({cw.breakdown_text()}) が足幅以上です。"
            "1 確定足に 1 回の判断が成立しません。判断足を 15m 以上にするか "
            "llama_swap.timeout_sec を下げてください",
            "datafeed.decision_timeframes llama_swap.timeout_sec")
    lease_min = settings.plugin.signal_lease_min
    lease_sec = lease_min * 60
    lease_threshold = cw.total + LEASE_COMMIT_MARGIN_SEC
    if lease_sec <= lease_threshold:
        suggested_min = int(lease_threshold // 60) + 1
        raise PreflightFailure(
            "mission_ceiling_violation",
            f"signal_lease_min {lease_min} 分 ({lease_sec} 秒) が mission の"
            f"上限 {cw.total:.0f} 秒 + commit-pre のネットワーク呼出し分の"
            f"余白 {LEASE_COMMIT_MARGIN_SEC:.0f} 秒 = {lease_threshold:.0f} "
            "秒以下です。lease 切れで判断が捨てられるので signal_lease_min を"
            f" {suggested_min} 分以上にしてください",
            "plugin.signal_lease_min")
    cd = mission_ceiling.dispatch_ceiling_sec(settings)
    explicit = settings.worker.dispatch_ceiling_sec
    if explicit is not None and explicit < cd:
        raise PreflightFailure(
            "mission_ceiling_violation",
            f"worker.dispatch_ceiling_sec={explicit:g} は dispatch 全体の上限 "
            f"Cd {cd:.0f} 秒未満です。正常な dispatch の途中で watchdog が"
            f"サービスを止め得るため、{cd:.0f} 以上にするか未設定 (自動導出) に"
            "してください",
            "worker.dispatch_ceiling_sec")
    if cd >= width_sec:
        activity.write(
            Category.SYSTEM, "mission_ceiling_dispatch_warning",
            f"判断足 {timeframe} ({width_sec:.0f} 秒) に対し dispatch 全体の上限 "
            f"Cd {cd:.0f} 秒 (trade 1 + reflection 最大 "
            f"{mission_ceiling.REFLECTIONS_PER_DISPATCH}、Cw {cw.total:.0f} 秒) が"
            "足幅以上です。起動は続けます。見送り・合流は cron_mission_deferred / "
            "cron_mission_coalesced で確認できます")


def _read_state_mode(state) -> str | None:
    """起動時に 1 回だけ state を読めるか確かめる。読めなければ event の state_mode は None。"""
    try:
        state.load()
    except Exception:  # noqa: BLE001 — 読めなければ event の state_mode は None
        return None
    return "learning"


def _start_trade_events(root: Path, conn_core, settings, state, clock):
    """sink を起こし、conn_core に observer を登録する (登録はここ 1 か所だけ)。

    scheduler / supervisor / ops listener の起動前に呼ぶ。失敗した場合は呼び出し側が
    daemon を起動しない。
    """
    sink = TradeEventSink(root / "data" / "agentic.db", wall_clock=clock.now,
                          busy_retry_sec=BUSY_RETRY_SEC)
    sink.start()
    try:
        emitter = TradeEventEmitter(conn_core, sink, state_mode=_read_state_mode(state),
                                    ccy=settings.account_currency)
        token = transitions.observe(conn_core, emitter)
    except BaseException:
        sink.stop()
        raise
    return sink, token


@dataclass
class StartupContext:
    """起動前検査の各段が共有する入出力。

    `plugins` は承認済み plugin の一覧で、retention を満たせない任意 plugin は検査の中で
    取り除かれる。`findings` には起動を止めない失敗が積まれる。`cli_ok` は検査を通った
    CLI backend の `which`、`cli_verified` は (backend, which) ごとの失敗一覧の共有先。
    `check_secret_env` が偽のとき、サービスの初期 env の検査 (秘密らしい変数名) を行わない。"""
    activity: Any
    plugins: list = field(default_factory=list)
    findings: list[Finding] | None = None
    cli_ok: set[str] = field(default_factory=set)
    cli_verified: dict[tuple[str, str], list[PreflightFailure]] = field(default_factory=dict)
    check_secret_env: bool = True
    bridge_fetch: Any = None
    bridge_api_key: str | None = None
    query_bridge: bool = False


def _startup_settings_valid(settings, ctx: StartupContext):
    _validate_startup(settings)
    note = region_name_warning(settings.display_timezone)
    if note is not None:
        _log.warning("%s", note)
    return settings


def _startup_plugin_retention(settings, ctx: StartupContext):
    try:
        ctx.plugins = _startup_plugin_dispositions(settings, ctx.plugins, ctx.activity)
    except ValueError as exc:
        raise PreflightFailure("settings_invalid", str(exc).splitlines()[0] if str(exc) else
                               "retention の設定が不正です", "datafeed.retention") from exc
    return settings


def _startup_mission_ceilings(settings, ctx: StartupContext):
    _check_mission_ceilings(settings, ctx.activity)
    return settings


def _startup_signal_capacity(settings, ctx: StartupContext):
    """`econ.signal_capacity_daily_max` が承認済み strategy から導く日次上限
    `S_producer` を下回る設定は起動を拒否する (上書きは上げる方向にだけ使える)。"""
    try:
        CapacityMonitor(settings, lambda: ctx.plugins).check_startup()
    except ohlcv_slices.CapacityOverrideBelowProducer as exc:
        raise PreflightFailure("signal_capacity_override_below_producer", str(exc)) from exc
    return settings


def _startup_cli_backend(which: str):
    def check(settings, ctx: StartupContext):
        before = len(ctx.findings or ())
        try:
            settings = _check_cli_backend(settings, which=which, findings=ctx.findings,
                                          verified=ctx.cli_verified,
                                          check_secret_env=ctx.check_secret_env)
        except PreflightFailure as exc:
            exc.field = exc.field or f"runner.{which}"
            raise
        if ctx.findings is not None:
            ctx.findings[before:] = [dataclasses.replace(f, field=f"runner.{which}")
                                     for f in ctx.findings[before:]]
        if getattr(settings.runner, which).backend != "local":
            if not ctx.cli_verified.get((getattr(settings.runner, which).backend, which)):
                ctx.cli_ok.add(which)
        return settings
    check.__name__ = f"_startup_cli_backend_{which}"
    return check


def _startup_watch_symbols(settings, ctx: StartupContext):
    """bridge の銘柄一覧と突き合わせ、一覧に無い参照銘柄を warning にする (起動は止めない)。

    問い合わせるのは `afx check` (`ctx.query_bridge`) だけ。daemon の起動経路では bridge を呼ばず、
    取得の失敗は ingest が記録する。参照銘柄が無い、または価格源が MT5 でないときも何も呼ばない。
    bridge に届かないときは「未確認」とだけ言い、unknown とは言わない。"""
    watch = list(getattr(settings.datafeed, "watch_symbols", ()) or ())
    if (not ctx.query_bridge or not watch or settings.datafeed.primary != "mt5"
            or ctx.findings is None):
        return settings
    from agentic_fx.setup import checks

    key = ctx.bridge_api_key
    listing = checks.list_bridge_symbols(
        settings.datafeed.mt5.bridge_url or "", fetch=ctx.bridge_fetch or bridge_observe.bridge_get, timeout=5,
        headers={"X-Bridge-Api-Key": key} if key else {})
    if listing.result != "ok":
        ctx.findings.append(Finding("watch_symbols_unchecked", listing.reason_code.value
                                    if listing.reason_code else ""))
        return settings
    known = set(listing.params.get("symbols", ()))
    unknown = [name for name in watch if name not in known]
    if unknown:
        ctx.findings.append(Finding("watch_symbol_unknown", ", ".join(unknown[:8])))
    return settings


# サービスの起動前検査と `afx check` が同じ順で回す一覧。各段は (settings, ctx) を受けて
# 解決済みの settings を返す。検査を足すときはここに足す。
STARTUP_CHECKS: tuple = (
    _startup_settings_valid,
    _startup_plugin_retention,
    _startup_mission_ceilings,
    _startup_signal_capacity,
    _startup_cli_backend("trade"),
    _startup_cli_backend("improve"),
    _startup_watch_symbols,
)

def run_startup_checks(settings, ctx: StartupContext):
    """`STARTUP_CHECKS` を順に呼び、解決済みの settings を返す。"""
    for check in STARTUP_CHECKS:
        settings = check(settings, ctx)
    return settings


def _assert_tools_registered(registry: ToolRegistry, names: list[str]) -> None:
    """配線ミスの即時検出 (上書き 5): 必要なツールが登録されていることを確認する。"""
    missing = set(names) - set(registry.names())
    if missing:
        raise RuntimeError(f"tools not registered: {sorted(missing)}")


class _SupervisorAsk:
    """ask を supervisor 経由で実行する薄いラッパー (`_LockedAsk` の後継 —
    設計書 §3.3「ask の統一」。core_lock を直接掴まない)。"""

    _POLL_SEC = 0.2

    def __init__(self, supervisor: MissionSupervisor,
                wait_timeout_sec: float,
                stop_event: threading.Event | None = None) -> None:
        self._supervisor = supervisor
        self._wait_timeout_sec = wait_timeout_sec
        self._stop_event = stop_event

    def ask_once(self, question: str) -> str:
        submitted = self._supervisor.try_submit("ask", question=question)
        if not submitted.accepted:
            return ("(現在 Mission 実行中のため質問を受け付けられません。"
                    "しばらくして再試行してください)")
        future = submitted.future
        # 停止要求を短い間隔で見て待ちを抜ける。Future と Mission は cancel しない
        # (走っている Mission の後始末は停止処理が行う)。完了していれば停止中でも
        # その回答を返す。待ちの時間切れは future.done() で判定し、Future 自身が
        # 持つ TimeoutError と取り違えない。
        deadline = time.monotonic() + self._wait_timeout_sec
        while not future.done():
            if self._stop_event is not None and self._stop_event.is_set():
                return "(停止要求のため回答を待たずに終えます)"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "(Mission 失敗: ask がタイムアウトしました)"
            futures_wait([future], timeout=min(self._POLL_SEC, remaining))
        try:
            return future.result(timeout=0)
        except TimeoutError:
            return "(Mission 失敗: ask がタイムアウトしました)"
        except Exception as e:  # noqa: BLE001 — 元の ask_once の service
            # boundary (trade_loop.ask_once 内) が normalize 済みの文字列を
            # 返す設計だが、supervisor 経由の Future.exception() 化で
            # 二重に例外化され得るため、ここでも最終防波堤を置く。
            return f"(Mission 失敗: {e})"


def _run_signal_maintenance(*, conn, signal_producer, approved, settings,
                            now: datetime, resolved_by_identity, activity=None,
                            plugins_root=None, on_terminal=None,
                            write_scope=None) -> None:
    """`on_signal_maintenance` の実体 (裁定書 F-16/IM-10 — module レベル
    関数として抽出し、`build_app()` 全体を構築せずに単体テスト可能に
    する)。

    Task 7 申し送り → プラン 8 B 束で順序入替 (codex M⑤): lease 切れの
    claimed 行を先に reclaim_expired で pending へ戻し、その後に
    expire_stale で鮮度切れの pending を abandoned 化する。この順序により、
    reclaim で pending に戻った行が鮮度切れなら同じ tick 内で abandoned
    という終端状態に落ちる。旧順序 (expire → reclaim) では、その行は
    expire の時点でまだ claimed のため対象外となり、鮮度切れで claim され得
    ない pending のまま次の maintenance まで居残った。なお鮮度ゲート有効時
    (`freshness_bars is not None`) は `claim_oldest` の WHERE が
    `_FRESH_CONDITION` を含むため、stale な pending が mission に拾われる
    ことはない — 本順序の利得は「無駄な mission の実行の回避」ではなく、
    終端状態への即時収束と `expire_stale` の戻り値 (呼び出し側が通知件数に
    使う) の正確さである。呼び出し元 (Scheduler._run_data_hook) が
    fail-open で包む。

    `on_terminal(signal_id, kind)` は、鮮度系 (freshness_expired /
    requeued_expired) の abandoned が commit された pass で 1 回だけ呼ぶ。
    実測 warning の評価境界で、core_lock の外 (この関数の呼び出し元) で走る。
    評価の失敗はこの pass を止めない。

    `write_scope` は scheduler の書込み要求フラグを立てる context manager の
    factory。`conn` が transaction を開く reclaim / expire / producer の範囲だけを
    覆い、評価境界 (`on_terminal`) と activity の書込みは覆わない。
    """
    scope = write_scope if write_scope is not None else nullcontext
    with scope():
        signals.reclaim_expired(conn, now=now,
                                lease_min=settings.plugin.signal_lease_min,
                                max_requeue=settings.plugin.signal_requeue_max)
        expired = signals.expire_stale(
            conn, now=now, freshness_bars=settings.plugin.signal_freshness_bars)
    if on_terminal is not None:
        # 鮮度系の終端が確定した (commit 済み) ので、実測 warning の評価境界へ 1 回渡す。
        freshness = [row for row in expired.terminal
                     if row.reason in FRESHNESS_ABANDON_REASONS]
        if freshness:
            try:
                on_terminal(freshness[0].id, TERMINAL_FRESHNESS_ABANDONED)
            except Exception:  # noqa: BLE001 — 評価の失敗で maintenance を止めない
                _log.exception("wait budget evaluation failed")
    if activity is not None:
        for row in expired.invalid_timeframe:
            activity.write(
                Category.TRADE, "signal_abandoned_invalid_timeframe",
                f"signal #{row.id} ({row.plugin}) "
                f"timeframe={row.timeframe!r} — invalid_timeframe",
                ref_id=str(row.id))
    # producer はライブ cache を読む。保存名は primary と異なり得る (mt5 → mt5-live)。
    source = "mt5-live" if settings.datafeed.primary == "mt5" else settings.datafeed.primary
    with scope():
        signal_producer.evaluate_due_plugins(
            conn=conn, plugins=approved, now=now,
            source=source, settings=settings,
            resolved_by_identity=resolved_by_identity, activity=activity,
            plugins_root=plugins_root)


def _raise_if_start_marker_present(root: Path) -> None:
    """Refuse startup in the fixed priority order without reading marker contents."""
    if enroll_marker_present(root):
        raise EnrollInProgress(ENROLL_IN_PROGRESS)
    if setup_marker_present(root):
        raise SetupInProgress(SETUP_IN_PROGRESS)


def _acquire_lock_unless_enrolling(root: Path):
    """enroll または setup の handoff 中は manifest に触れる前に起動を断る。

    marker を flock より先に見る。確認と取得の間に enable が marker を置いて flock を
    握ることもあるので、取得の失敗時と成功直後にも marker を見直す。
    """
    _raise_if_start_marker_present(root)
    try:
        lock = acquire_instance_lock(root / "data")
    except InstanceAlreadyRunning:
        try:
            _raise_if_start_marker_present(root)
        except (EnrollInProgress, SetupInProgress):
            raise
        raise
    try:
        _raise_if_start_marker_present(root)
    except (EnrollInProgress, SetupInProgress):
        lock.close()
        raise
    return lock


def _assumed_spread_pips(settings, pair: str) -> float:
    rule = settings.risk.pair_rules.get(pair)
    return rule.assumed_spread_pips if rule else 0.0


def _settle_kill_switch(state, activity, dd_policy: DDPolicy) -> None:
    """起動時の kill switch の状態を方針に合わせて整える。

    RECORD_ONLY (paper) は DD でラッチしないので、旧版が残したラッチと
    解除途中の印を片付ける (読取・保存・marker 削除の失敗は起動エラー)。
    LATCH は、解除の途中で止まった印が残っていればラッチ側で確定して印を消す
    (解除側には倒さない。読取・保存・印の削除の失敗は起動エラー)。
    """
    if dd_policy is DDPolicy.RECORD_ONLY:
        was_latched, had_marker = state.clear_for_record_only()
        if was_latched or had_marker:
            activity.write(
                Category.SYSTEM, "paper_dd_legacy_latch_cleared",
                "paper の DD は記録のみ — 旧版のラッチを解除しました "
                f"(ラッチ: {'有' if was_latched else '無'}、"
                f"解除途中の印: {'有' if had_marker else '無'})")
    elif state.reconcile_marker() is not None:
        settled = state.confirm_latched()
        try:
            activity.write(
                Category.SYSTEM, "kill_switch_marker_settled",
                "解除の途中で止まった印をラッチ側で確定して消しました "
                f"(世代: {settled.kill_switch_generation})")
        except Exception:  # noqa: BLE001 — 確定は済んでいる。記録の失敗で起動を止めない
            _log.warning("kill_switch_marker_settled activity not written")


def build_app(root: Path, *, settings, runner: AgentRunner | None = None,
              clock: Clock | None = None, quote_fn=None, spec_fn=None,
              bars_fn=None, embedding_fn=None,
              provider: PriceProvider | None = None,
              stop_event: threading.Event | None = None,
              core_lock_factory=threading.RLock,
              settings_differ: Callable[[], bool] | None = None) -> App:
    """全部品を配線して `App` を返す。

    quote_fn / spec_fn / bars_fn / embedding_fn は E2E テストの注入点 (None なら
    各部品の実装を使う — build 後の patch では bound 済みクロージャに届かないため
    注入で解決する)。

    `provider` (プラン 8 park 返済): 非 None の場合、`PriceProvider` の内部構築と
    `quote_fn`/`spec_fn`/`bars_fn` の bound-method 差し替えを丸ごとスキップし、
    渡されたインスタンスをそのまま使う。`quote_fn`/`spec_fn`/`bars_fn` と併用した
    場合は `ValueError` を送出して排他を強制する (provider が全挙動を握る seam
    のため、併用は static な設定ミスとして即座に検出する)。

    **注入対象外**: `healthcheck()` は個別関数注入 (`quote_fn`/`spec_fn`/`bars_fn`)
    では到達不能である (fix round 1 F2)。`PriceProvider.healthcheck` は
    `self.get_quote(...)` に加えて `self.get_bars(...)` を呼ぶが、`get_bars`
    は quote_fn/spec_fn/bars_fn のどれにもマップされていない。

    一方 mission registry のツールは以下の 2 つの経路で provider を束縛する:
    (a) `provider=` 注入した場合: 同じインスタンスが registry に透通される
    ため、mission registry のツールも注入 provider を使う。
    (b) `provider=` 注入しない場合: registry が内部で新規構築した
    PriceProvider インスタンスを束縛する。

    `quote_fn`/`spec_fn`/`bars_fn` (個別関数注入) は (a)(b) いずれの場合でも
    mission registry のツールに到達しない。決定論的な E2E テストで mission
    registry のツール挙動を注入制御する場合、`provider=` パラメータで
    カスタム PriceProvider を渡すこと (本 E2E テスト `tests/test_e2e_phase1.py`
    参照)。

    `settings_differ` は控えの設定で起動したときだけ渡す。真を返す間は建玉の保護だけを行う。
    """
    root = Path(root).resolve()
    _raise_if_start_marker_present(root)
    _check_settings_only(settings)
    supplied_provider = provider is not None
    # 注入された quote_fn / provider は期限の検査を受ける口を持たない
    supplied_quote_source = supplied_provider or quote_fn is not None
    clock = clock or SystemClock()
    stop_event = stop_event if stop_event is not None else threading.Event()
    # 稼働中は状態ファイルが無いことを「未初期化」にせず、故障として扱う。
    state = _state_store(root, must_exist=True)
    health_latch = HealthLatch()
    activity = ActivityLog(
        root / "logs" / "activity.log",
        on_write_failure=lambda e: health_latch.record_failure(
            f"activity write failed: {safe_error_text(e)}"))

    def _note_app_state(old: str, new: str, detail: str) -> None:
        activity.write(Category.SYSTEM, "app_state_health_changed",
                       f"状態ファイルの観測: {old} -> {new}"
                       + (f" ({detail})" if detail else ""))

    app_state_health = AppStateHealth(state, note=_note_app_state,
                                      settings_differ=settings_differ)
    # 状態ファイルを読めている間だけデータ状態に従う。scheduler と executor へ同じ
    # 関数を渡し、判断起動・指値約定・新規発注・signal の消費が一度に止まる。
    # `outage` は後で構築されるので、呼び出し時に引く。
    gate_state_fn = app_state_health.gate(lambda: outage.state)
    watchdog_heartbeat = time.monotonic()

    # FC-2 (裁定書): recover_interrupted は起動時に status='running' の
    # 全 mission を無条件に interrupted 化する。二重起動があると、後発
    # プロセスが先発の稼働中 Mission を誤って終端し claim 済み signal を
    # 横取り requeue しかねないため、DB 接続・回収より**前**にプロセス
    # 排他 flock を取得する。取得できなければ起動を中止する (fail
    # closed — InstanceAlreadyRunning は呼び出し元の run_service/CLI
    # エントリまで伝播させ、非ゼロ終了させる)。
    instance_lock = _acquire_lock_unless_enrolling(root)
    # 失敗時に閉じるため、ops 層の資源は try の外で名前を用意しておく。
    conn_ops = None
    conn_signal = None
    conn_admission = None
    conn_econ_read = None
    conn_econ_write = None
    ops_service = None
    trade_sink = None
    trade_token = None

    try:
        conn_core = connect(root / "data" / "agentic.db")
        init_db(conn_core, root=root)
        pending_scores = signal_rescore.pending_count(conn_core, with_bars=True)
        if pending_scores:
            _log.warning("前の版の規則の採点が %d 件あり、成績と週次の判定に入りません。停止して "
                         "`afx history rescore --yes` でやり直してください", pending_scores)
        # broker の種類から DD の方針を 1 回だけ決める (以後の配線はこの値を渡す)。
        broker = PaperBroker(conn_core, settings, clock)
        dd_policy = dd_policy_for(broker)
        core_lock = core_lock_factory()
        paper_dd_health = (PaperDDHealth(core_lock)
                           if dd_policy is DDPolicy.RECORD_ONLY else None)
        _settle_kill_switch(state, activity, dd_policy)
        # instance lock を持ったまま、最初の tick より前に時刻規則の切替を判定する。
        time_cutover.ensure_cutover(
            conn_core, now=clock.now(), activity=activity,
            before_fn=lambda pair: day_close_before(settings.risk.pair_rules.get(pair)))
        conn_signal = connect(root / "data" / "agentic.db")
        # 待機上限の実測 warning の評価器だけが使う書込み接続 (評価は mission の
        # thread からも呼ばれるので、core / signal の接続は共有しない)
        conn_admission = connect(root / "data" / "agentic.db")
        # BEGIN が他の writer を待たない (BUSY は即 rollback して次の機会に取り直す)
        conn_admission.execute("PRAGMA busy_timeout=0")
        # slice worker の接続。読取は mode=ro、書込みは他の writer を待たない。
        conn_econ_read = connect_readonly(root / "data" / "agentic.db")
        conn_econ_write = connect(root / "data" / "agentic.db")
        conn_econ_write.execute("PRAGMA busy_timeout=0")
        if settings.notify.trade_events is True:
            # scheduler / supervisor / ops listener の起動前。失敗したら build_app ごと失敗させる。
            trade_sink, trade_token = _start_trade_events(root, conn_core, settings, state, clock)
        # プラン 8 (codex C-5): 前回停止時に running のまま残った mission と、
        # それが claim していた signal を同一トランザクションで回収する。
        # 既存の signals.reclaim_expired (403-407 行付近、lease ベースの
        # 一般的な回収) より前に置く — running mission の signal は claimed_at
        # が直近であり得るため lease ベースでは長時間拾われない。
        # プラン 10 Task 9 (9.8 Step 5, M-d): `missions.recover_interrupted`
        # は `missions.loop` を問わず status='running' の行を対象にするため、
        # improve レーン (`loop='improve'`) の起動時回収 (§3.1 手順⑦: 再起動
        # 後は再開しない — claimed/running は failed、reserved かつ
        # mission_id IS NULL のスロットも failed) も trade Mission の回収と
        # **同一トランザクション**で行われる。改善レーン専用の別呼び出しは
        # 存在しない (存在させると trade/improve の回収が非アトミックになる)。
        missions.recover_interrupted(
            conn_core, now=clock.now(),
            max_requeue=settings.plugin.signal_requeue_max)
        # 終わらなかった指示の回を中断にする。失敗しても起動は続ける (終わっていない回が
        # ある間、関所は次の回を始めない)
        try:
            improve_directives.recover(conn_core, clock.now())
        except Exception as exc:  # noqa: BLE001
            _log.exception("improve directive recovery failed")
            activity.write(Category.IMPROVE, "improve_directive_recovery_failed",
                           safe_error_text(exc))
        conn_shell = connect(root / "data" / "agentic.db")

        # プラン 8 (Task 13, レビュー反映1回目 IM-1/P8-02): commit-pre 相
        # (lock 外) が使う読取専用の lock 外接続。core_lock は取らない
        # (Task 15 で使用開始)。Global Constraints「読取専用接続」の性質を
        # connect_readonly (URI mode=ro) で構造的に強制する — query_only
        # PRAGMA は使わない (プロセス内の別接続からは無効化されうるため)。
        conn_supervisor = connect_readonly(root / "data" / "agentic.db")

        # spec は定義表を引くだけなので、provider を作る前でも使える
        close_only = resolve_close_only(
            conn_core, settings, activity,
            lambda pair: PriceProvider.spec(provider, pair).pip_size)

        if provider is not None:
            # provider と quote_fn/spec_fn/bars_fn は排他的: provider が指定されたら
            # 他の注入点は併用不可 (fail closed: 混合による silent の誤動作を防止)。
            if any([quote_fn is not None, spec_fn is not None, bars_fn is not None]):
                raise ValueError(
                    "provider と quote_fn/spec_fn/bars_fn は併用不可 — "
                    "provider が全挙動を握る seam であり、個別関数との混合は "
                    "設定ミス (provider 側の挙動が一部無視される)。"
                    "provider を使わない場合のみ個別関数を指定してください。")
            # プラン 8 park 返済: 呼び出し側が provider の全挙動を握る
            # (quote_fn/spec_fn/bars_fn の bound-method 差し替えは行わない)。
            # 上の ValueError で併用を弾いた後なので 3 つとも必ず None —
            # 無条件に provider の束縛メソッドを採る (`x if x is not None else`
            # の形は到達しない分岐を残し「併用可能」と誤読させる)。
            quote_fn = provider.get_quote
            spec_fn = provider.spec
            bars_fn = provider.latest_1m_bar
        else:
            provider = PriceProvider(conn_core, settings, clock, activity=activity,
                                     close_only_pairs=close_only.priced)
            # 注入された quote_fn/spec_fn/bars_fn は provider 自身の束縛メソッドにも
            # 反映する (Task 8 E2E で実測)。実際に内部 self-call が存在するのは
            # `self.get_quote` だけ (`PriceProvider._rate_of` および `healthcheck`
            # から呼ばれる — `to_account_rate` の換算レート解決がここを経由する)。
            # `self.spec` / `self.latest_1m_bar` は現時点で provider 内部からは
            # 一切呼ばれていない (呼び出し元は Executor/Scheduler にローカル変数
            # 経由で渡した spec_fn/bars_fn のみ) — 以下 2 行は今の挙動には効いて
            # いない。それでも残しているのは予防的措置 (fix round 1 F1): 将来
            # provider 内部に `self.spec(...)` / `self.latest_1m_bar(...)` の
            # 自己呼び出しが追加されたとき、ここが無いと `get_quote` と同じ
            # 「注入がローカル変数にしか反映されず内部呼び出しをすり抜ける」バグを
            # 無音で再発させる (quote_fn 側の実例がまさにそれだった)。
            # 注意: `self.get_bars(...)` (`latest_1m_bar`/`healthcheck` から既に
            # 呼ばれている) はこの 2 行では捕捉できない — 別メソッド名なので
            # `provider.latest_1m_bar = bars_fn` は届かない。恒久的に注入対象外
            # (docstring の fix round 1 F2 注記を参照)。
            if quote_fn is not None:
                provider.get_quote = quote_fn
            else:
                quote_fn = provider.get_quote
            if spec_fn is not None:
                provider.spec = spec_fn
            else:
                spec_fn = provider.spec
            if bars_fn is not None:
                provider.latest_1m_bar = bars_fn
            else:
                bars_fn = provider.latest_1m_bar

        quote_fn = close_only.spreads.watch(quote_fn)
        if not supplied_provider:
            provider.get_quote = quote_fn

        def rate_fn(ccy: str, account_ccy: str, now: datetime, *,
                    deadline_check: Callable[[str], None] | None = None):
            return provider.to_account_rate(
                ccy, account_ccy, reference_ts=now,
                max_skew_min=settings.datafeed.conversion_skew_max_min,
                deadline_check=deadline_check)

        # 注入された spec_fn ではなく定義表そのものを引く
        pair_currencies = currencies_by_pair(
            settings.pairs, lambda pair: PriceProvider.spec(provider, pair))
        pip_size_fn = lambda pair: PriceProvider.spec(provider, pair).pip_size
        econ_window_settings = WindowSettings.from_config(settings.econ.window)
        econ = EconCalendar(
            conn_core, activity, clock,
            timeout_sec=settings.worker.data_hook_timeout_sec,
            window=econ_window_settings, pair_currencies=pair_currencies)
        rag = Rag(root / "data" / "rag", embedding_function=embedding_fn,
                 lock_timeout_sec=settings.worker.rpc_timeout_sec)
        writer_admission = WriterAdmission()
        collector = NewsCollector(
            lambda: connect(root / "data" / "agentic.db"), rag, activity, clock,
            timeout_sec=settings.worker.data_hook_timeout_sec,
            stop_event=stop_event, write_scope=writer_admission.deferred_write,
            record_freshness=news_freshness_notices.record)
        notifier = Notifier(enabled=settings.discord.enabled,
                            webhook_url=os.environ.get("DISCORD_WEBHOOK_URL"))
        # `outage` (OutageStateMachine) はこの後で構築される (hard_keys が
        # RequirementRegistry に依存するため) — このクロージャは呼び出し
        # 時点 (最初の `_open` 呼び出しはサービス起動が一通り終わった後) に
        # しか評価されないので、後方参照で構わない。
        executor = Executor(conn=conn_core, broker=broker, settings=settings,
                            state_store=state, activity=activity,
                            notifier=notifier, clock=clock,
                            dd_policy=dd_policy,
                            paper_dd_health=paper_dd_health,
                            quote_fn=quote_fn, spec_fn=spec_fn, rate_fn=rate_fn,
                            state_fn=gate_state_fn,
                            last_spread_fn=close_only.spreads.get)

        plugins_dir = root / "plugins"

        # 起動時 deploy reconcile → switch journal reconcile → 孤児掃除
        # (sweep-last) → 期限切れ承認処理 (B-7: 裁定1の唯一の呼び出し元)。
        # `missions.recover_interrupted` (上記) より後・`approved_plugins()`
        # (直後) より前に配線する — reconcile 未実行のまま approved_plugins
        # を呼ぶと、復旧した承認 (switched→decided で完了したもの) がその
        # 起動ではロードされない (crash matrix、§8.1-34)。reconcile/sweep/
        # expire のいずれかが例外を出してもサービス起動は止めない (§5.3 —
        # plugin 承認だけが成立せず取引は動く)。
        #
        # 検収 m10 是正: 旧稿は 3 呼び出しを単一 try で括っていたため、
        # reconcile が 1 行で落ちると同じ起動で sweep も expire も走らない
        # (毎起動で再現し、人間が該当ジャーナル行を手で片付けるまで恒久的に
        # 続く欠陥)。§5.1-1 の収束規則は「どちらでもない → ERROR で人間待ち」
        # を行ごとの規則として書いており、reconcile 自身の per-row 分離
        # (switch.py 側で実施済み) と対で、各呼び出しも互いに独立させる。
        try:
            deploy_reconcile.reconcile_deploy_ops(
                conn_core, plugins_dir, now=clock.now(), settings=settings,
                activity=activity,
                lock_timeout_sec=settings.worker.reconcile_lock_timeout_sec,
                stop_event=stop_event)
        except Exception as exc:
            activity.write(Category.APPROVAL, "plugin_deploy_reconcile_failed",
                           safe_error_text(exc))
        # 実行中のまま残った依頼は、収束させた配備操作の記録から結果を決める (やり直さない)
        try:
            _recover_requests(conn_core, clock.now)
        except Exception as exc:  # noqa: BLE001
            activity.write(Category.APPROVAL, "request_recovery_failed",
                           safe_error_text(exc))
        try:
            switch.reconcile_switch_journals(
                conn_core, plugins_root=plugins_dir, now=clock.now(),
                settings=settings, activity=activity)
        except Exception as exc:
            activity.write(Category.APPROVAL, "plugin_reconcile_failed",
                           safe_error_text(exc))
            # サービス起動は止めない (§5.3 — plugin 承認だけが成立せず取引は動く)
        try:
            switch.sweep_orphans(
                conn_core, plugins_root=plugins_dir, now=clock.now(),
                activity=activity)
        except Exception as exc:
            activity.write(Category.APPROVAL, "plugin_sweep_failed",
                           safe_error_text(exc))
        # 異常終了で残った評価用の一時 file を消す (使用中のものは lock で残る)
        try:
            eval_input.sweep_orphans(root / "data")
        except OSError as exc:
            activity.write(Category.APPROVAL, "eval_tmp_sweep_failed",
                           safe_error_text(exc))
        # 起動時に数えた archive の総量。稼働中は数え直さず、status に出す。
        # 掃除の成否に左右されないよう別の try で数える。
        archive_usage: list[switch.ArchiveUsage] = []
        try:
            usage = switch.report_archive_usage(
                plugins_dir, now=clock.now(), activity=activity,
                archive_max_bytes=settings.improve.archive_max_bytes)
            if usage is not None:
                archive_usage.append(usage)
        except Exception as exc:
            activity.write(Category.APPROVAL, "archive_measure_failed",
                           safe_error_text(exc))
            archive_usage.append(switch.ArchiveUsage(
                total_bytes=0, finals=0, missions=0, measure_failures=1,
                measured_at=clock.now(),
                threshold_bytes=settings.improve.archive_max_bytes))
        try:
            switch.process_expired_approvals(  # B-7: 唯一の呼び出し元だった裁定1が本番で1度も動かない欠落を解消
                conn_core, plugins_root=plugins_dir, now=clock.now(),
                activity=activity, wait=False)
        except Exception as exc:
            activity.write(Category.APPROVAL, "plugin_expire_failed",
                           safe_error_text(exc))

        # プラン 7 Task 3: plugins/ 直下の承認済み plugin をロードする。反映は
        # 次回起動時のみ (hot reload しない — YAGNI)。plugins/ が存在しない環境
        # (未使用のデフォルト) でも approved_plugins は [] を返し起動を妨げない。
        inventory_result = plugin_loader.approved_plugins(
            conn_core, plugins_dir, settings=settings)
        approved = list(inventory_result.inventory.metas)
        # 設定・plugin の retention・mission の上限・CLI backend の起動前検査。
        # CLI の戻り値 (bin を解決済み絶対パスへ書き戻した settings) で差し替える。
        # この後に構築する WorkerRunner/registry が絶対パスの settings を受け取る
        # ようにするため、必ず WorkerRunner 構築より前に置く。
        startup = StartupContext(activity, approved, [])
        settings = run_startup_checks(settings, startup)
        approved = startup.plugins
        for finding in startup.findings or []:
            activity.write(Category.SYSTEM, "startup_warning", finding.code)
        _warn_strategy_timeframe_mismatches(settings, approved)

        # プラン 7 Task 8: signal producer (承認済み signal/strategy plugin の
        # 評価 → signals キュー投入)。producer は評価 cursor をメモリに持つ
        # ため App 寿命で 1 個だけ生成する (再生成 = cursor 喪失)。
        signal_producer = SignalProducer(clock=clock.now)

        # プラン 8 worker 基盤: 親 (ここ) と子 (mission_worker.py) が同一関数
        # (build_mission_registry) でツール配線を組み立てる。親は注入された provider
        # (あるいは内部構築した provider) を registry に渡し、同じインスタンスを
        # registry のツールが束縛する (テスト注入 seam)。子は provider を渡さず、
        # readonly=True で内部構築する。
        registry = build_mission_registry(
            "trade", conn_core, settings, clock, rag, activity=activity,
            indicator_plugins=approved, provider=provider)
        _assert_tools_registered(registry, _TRADE_TOOLS)

        owns_runner = runner is None
        def _on_rpc_leak() -> None:
            reason = "RAG RPC dispatcher leaked past rpc_timeout_sec"
            health_latch.record_failure(reason)
            # 非 0 で終わらないと、systemd が再起動せず建玉の保護が止まったままになる
            _record_fatal(app, stop_event, reason)
        if runner is None:
            runner = WorkerRunner(root=root, settings=settings, clock=clock,
                                  rag=rag, worker_profile="trade",
                                  stop_event=stop_event,
                                  on_rpc_leak=_on_rpc_leak)

        policy = Policy(directives_path(root))
        # 上書き 3: MissionWatch は 1 インスタンスを trade_loop / reflection に共有注入
        mission_watch = MissionWatch()


        # プラン 8 (Task 15, レビュー反映1回目 裁定書 F-6/CR-5): TradeLoop の
        # provider は healthcheck 専用 (lock 外で呼ばれる) — 書込可能な
        # conn_core 版を渡すと healthcheck 内の get_bars が無保護で conn_core
        # を書き込む (Global Constraints 違反)。conn_supervisor (RO) +
        # readonly=True で構築した専用インスタンスを**常に**渡す (レビュー
        # 3 周目 codex E1 — レビュー2周目 codex D2 の「注入時は provider を
        # そのまま流用する」は RO 制約を打ち消しており指揮者の指示ミスだった:
        # quote_fn/spec_fn/bars_fn だけを注入し provider= は注入しない
        # 呼び出し元では、392 行の else 分岐で書込可能な conn_core 版
        # provider が構築されるため、それを healthcheck_provider として
        # そのまま使うと F-6/CR-5 が塞いだ違反が supervisor スレッドから
        # core_lock 非保持で再発する)。
        # 注意: readonly=True のため healthcheck はもう ohlcv キャッシュを
        # 温めない (get_bars/derive の upsert_cache_bars がスキップされる) —
        # これは意図した挙動であり退行ではない。CR-4 と同じ理由でキャッシュの
        # 一次的な書き手は scheduler tick (mark-to-market 等、既存の conn_core
        # 版 provider) であり続けるため、healthcheck が書かなくてもキャッシュ
        # 鮮度は保たれる。
        # scheduler tick の processed-bar marking が書き込み可能 provider 経由で
        # 1m cache を継続的に温める。1h は live 1h が検証を通れば直接保存され、
        # 通らない場合は保存済み 1m から cache(1m→1h derived) として復元される。
        # readonly Mission provider はこの二段構えの書き手ではない。
        healthcheck_provider = PriceProvider(conn_supervisor, settings,
                                             clock, readonly=True,
                                             close_only_pairs=close_only.priced)
        # RO と stub 尊重を両立させる: `provider` (388-420 行) に適用した
        # のと同じ注入バインドを healthcheck_provider にも適用する。この
        # 時点で quote_fn/spec_fn/bars_fn は (注入されていれば呼び出し元の
        # 関数、されていなければ `provider` の束縛メソッド) のいずれかで
        # 必ず非 None。`get_bars` はどの注入点にもマップされない (docstring
        # 313-318 行、fix round 1 F2) ため意図的に上書きしない —
        # healthcheck_provider 自身の (readonly=True・conn_supervisor 版)
        # get_bars がそのまま使われ、F-6/CR-5 の保護は保たれる。
        healthcheck_provider.get_quote = quote_fn
        healthcheck_provider.spec = spec_fn
        healthcheck_provider.latest_1m_bar = bars_fn
        trade_loop = TradeLoop(conn=conn_core, runner=runner, settings=settings,
                               executor=executor, provider=healthcheck_provider,
                               econ=econ, policy=policy, activity=activity,
                               notifier=notifier, clock=clock,
                               core_lock=core_lock, conn_supervisor=conn_supervisor,
                               watch=mission_watch, plugins_root=plugins_dir,
                               resolved_by_identity=dict(inventory_result.resolved))
        reflection = ReflectionCycle(conn=conn_core, runner=runner, rag=rag,
                                     settings=settings, activity=activity,
                                     clock=clock, core_lock=core_lock,
                                     watch=mission_watch)

        def _trade_fn(trigger: str, decision_bars=None, signal_max_id=None):
            # プラン 8 (Task 15): TradeLoop 自身が prepare/commit-core で
            # core_lock を保持する五相構造になったため、ここでは lock を
            # 掴まない (二重取得は RLock で技術的には安全だが、run 相の
            # 間ずっと lock を保持したままになり Task 15 の目的を無効化する)。
            return trade_loop.run_once(
                trigger, decision_bars=decision_bars,
                signal_max_id=signal_max_id)

        def _reflection_fn():
            # プラン 8 (Task 16): ReflectionCycle 自身が prepare/commit-core で
            # core_lock を保持する三相構造になったため、ここでは lock を掴まない。
            return reflection.run_pending()

        def _ask_fn(question: str) -> str:
            # プラン 8 (Task 15): TradeLoop.ask_once も三相構造になったため
            # ここでは lock を掴まない。
            return trade_loop.ask_once(question)

        supervisor = MissionSupervisor(
            trade_fn=_trade_fn, reflection_fn=_reflection_fn, ask_fn=_ask_fn)

        from agentic_fx.core.improve_supervisor import ImproveSupervisor
        improve_supervisor = ImproveSupervisor(
            capacity=settings.improve.parallel, root=root, settings=settings,
            clock=clock, db_path=root / "data" / "agentic.db",
            stop_event=stop_event, activity=activity,
            emit_events=settings.notify.improve_events)
        # プラン10 Task10-12 Step1: ImproveLoop を構築し
        # `improve_supervisor._improve_loop` へ注入する (R-i2 — Tx-0 の
        # slot claim は ImproveLoop.prepare の責務、ImproveSupervisor は
        # 自分で claim_slot しない)。rag は上で構築済みの単一インスタンス
        # をそのまま渡す (T10-B10 — ここで new しない)。**この位置を
        # `plugins_dir` 直後 (switch reconcile/sweep/expire と同じ並び) へ
        # 前倒ししない** — ここで使う `settings` は `_check_cli_backend`
        # (段 0 F1 是正、上記 857/858 行) が `bin` を絶対パスへ解決した
        # **戻り値の新インスタンス** (`model_copy`) であり、前倒しすると
        # `improve_loop._settings` が未解決 (相対 bin) のまま固定され、
        # 実 backend (claude/codex) で `_build_worker_runner` が起動時検査
        # 済みの絶対パスでなく生の設定値を使う退行になる (advisor 指摘、
        # 検収 task12 F-1 是正の 2 回目レビューで発見)。
        # Scheduler.on_improve_tick / Commands.improve_supervisor への値渡し
        # (「有効化配線」) は Task 10 完了後、Task 12 が build_app の当該
        # 箇所で行う (統合裁定 R-i9/R-i2、レビュー1周目 C1) — 本 task は
        # ここまで、Scheduler/Commands の構築呼び出しには一切手を入れない。
        from agentic_fx.loops.improve_loop import ImproveLoop
        improve_loop = ImproveLoop(
            root=root, settings=settings, clock=clock,
            db_write_conn_factory=lambda: connect(
                root / "data" / "agentic.db"),
            db_readonly_conn_factory=lambda: connect_readonly(
                root / "data" / "agentic.db"),
            activity=activity, rag=rag, stop_event=stop_event)
        improve_supervisor._improve_loop = improve_loop

        # F-1 是正 (検収 task12、§7.1-6): 改善レーンの report outbox 版
        # reconcile。plugin switch の reconcile/sweep/expire (`plugins_dir`
        # 直後、上記) と同じ「起動時に published ⇔ 最終存在へ収束させ
        # 孤児を消す」役割を、report outbox (`improvement_runs.report_state`)
        # についても果たす — これが無いと crash で `prepared` のまま
        # 残った run や `.tmp/*.part` 孤児が永久に残る (§7.1-6)。switch の
        # 3 呼び出しと隣接させず、`improve_loop` (解決済み settings で構築
        # 済み) の直後・`Scheduler`/`run_service` のスレッド起動より前に
        # 置く — reconcile は report outbox の整合だけが目的で
        # `approved_plugins()` の読込順序とは無関係 (switch reconcile の
        # 隣接要件はそちらの pin 済み担保。ここは「改善レーンが新しい run
        # を作る前に済ませる」ことだけが要件)。他の 3 呼び出しと同じく
        # 独立 try で包み、例外が出てもサービス起動は止めない (§5.3 と
        # 同じ規約 — 改善レーンの report 整合だけが成立せず取引は動く)。
        # reports_dir は `_publish_report`/`_finalize_*` が実際に書き込む先
        # (`data/improve_reports`、F-3 で統一) と一致させる。
        try:
            improve_loop.reconcile_report_outbox(
                conn_core, reports_dir=root / "data" / "improve_reports",
                now=clock.now())
        except Exception as exc:
            activity.write(Category.IMPROVE, "improve_report_reconcile_failed",
                           safe_error_text(exc))

        def on_trade_mission(trigger: str, *, decision_bars) -> SubmitResult:
            # trigger は scheduler._trade_mission_due() が返した起動理由。
            # decision_bars はその tick に前進した (pair, 判断足) の確定足。
            # 受理/拒否と拒否理由をそのまま scheduler へ返す。
            row = conn_core.execute("SELECT COALESCE(MAX(id), 0) FROM signals").fetchone()
            return supervisor.try_submit(
                "trade", trigger=trigger, decision_bars=decision_bars,
                signal_max_id=row[0])

        # プラン 7 Task 8: signal 起動の判定・保守処理を Scheduler へ配線する。

        def on_signal_maintenance(now: datetime) -> None:
            # 運用日境界の通過と承認 strategy 集合の変更で、実測 warning を再評価する
            # 観測機能の例外で、後続の reclaim / expire / producer を止めない
            try:
                deployed.refresh(now)
            except Exception:  # noqa: BLE001
                _log.exception("deployed strategies refresh failed")
            try:
                wait_budget.tick(now)
            except Exception:  # noqa: BLE001
                _log.exception("wait budget tick failed")
            if not _repair_signal_connection(app):
                return
            # codex plan r2 束2 Critical: キーは `InventoryBuildResult.
            # resolved` と同じ `(name, content_hash)` のまま渡す —
            # `content_hash` だけへ潰すと、同一 content_hash・別名の 2
            # strategy が存在するとき、どちらか一方の `ResolvedIndicatorSet`
            # が失われる。
            try:
                # ここは core_lock の外。scheduler の接続で読むと、別 thread の書込みの
                # transaction に読取りが混ざり、その書込みが待たずに失敗しうる。
                if scheduler.unlocked_state_fn() == "ready":
                    _run_signal_maintenance(
                        conn=app.conn_signal, signal_producer=signal_producer,
                        approved=approved, settings=settings, now=now,
                        resolved_by_identity=dict(inventory_result.resolved),
                        activity=activity, plugins_root=plugins_dir,
                        on_terminal=wait_budget.on_signal_terminal,
                        write_scope=writer_admission.scheduler_write)
            except Exception:  # noqa: BLE001
                _log.exception("signal maintenance failed")
            finally:
                _repair_signal_connection(app)

        # 実行中の S と評価器が見る配備済み strategy 集合。起動時は承認集合そのもの。
        # 運用日境界と deploy op の表の変化で、既存の inventory 読みから取り直す
        # (起動時の retention 検査で外した plugin は取り直しでも外す)。
        startup_removed = {getattr(m, "name", None)
                           for m in inventory_result.inventory.metas} - {
            getattr(m, "name", None) for m in approved}

        def _load_deployed() -> list:
            if not plugins_dir.is_dir():
                return []
            conn = connect_readonly(root / "data" / "agentic.db")
            try:
                metas = plugin_loader.approved_plugins(
                    conn, plugins_dir, settings=settings).inventory.metas
            finally:
                conn.close()
            return [m for m in metas if m.name not in startup_removed]

        def _deploy_ops_version() -> tuple:
            conn = connect_readonly(root / "data" / "agentic.db")
            try:
                row = conn.execute(
                    "SELECT COALESCE(MAX(op_id), 0), COALESCE(MAX(updated_at), '') "
                    "FROM plugin_deploy_ops").fetchone()
            finally:
                conn.close()
            return (row[0], row[1])

        deployed = DeployedStrategies(
            approved, load_fn=_load_deployed, version_fn=_deploy_ops_version)
        capacity_monitor = CapacityMonitor(settings, deployed.current)
        wait_budget = WaitBudgetEvaluator(
            conn=conn_admission, settings=settings, strategies_fn=deployed.current,
            activity=activity, now_fn=clock.now, writer_admission=writer_admission)
        trade_loop.signal_terminal = wait_budget.on_signal_terminal
        calendar_notice = CalendarFreshnessNotice(
            conn=conn_core, freshness_fn=econ.freshness, activity=activity)
        admission = SignalAdmission(
            settings=settings, strategies_fn=deployed.current,
            pair_currencies=pair_currencies, capacity=capacity_monitor,
            wait_budget=wait_budget, calendar_notice=calendar_notice,
            suppressed_limits_fn=lambda: scheduler.suppressed_limit_count)

        ingest = Ingest(settings, approved, read_conn=conn_supervisor,
                        close_only_pairs=close_only.priced)
        # 取得と監視の対象が食い違わないよう、同じものを使う
        requirement_registry = ingest.registry
        # scheduler thread が書く不変 snapshot を、同じ thread の producer が読む
        signal_producer.reference_state = (
            lambda key: ingest.reference_fetch_state.get(key))

        # hard 必須 key (paper/mtm/hwm の 1m、health の判断足) だけを
        # OutageStateMachine の観測対象にする。`RequirementRegistry.entries`
        # の `hard=True` がそのまま核となる価格取得要求の定義 — strategy/
        # indicator (hard=False) は欠けても資金保護に直結しないので対象外。
        hard_keys = requirement_registry.hard_keys()
        outage_interval_widths = {
            interval: timedelta(minutes=sources.INTERVAL_MIN[interval])
            for _, interval in hard_keys}
        outage = OutageStateMachine(
            conn_core, hard_keys=hard_keys,
            interval_widths=outage_interval_widths,
            grace=timedelta(seconds=settings.datafeed.closed_bar_grace_sec),
            storage_source=ingest.storage_source, activity=activity,
            protection_behind=lambda: executor.protection_behind,
            # ingest と組んで動く構成だけ、最初の開場 observe の commit まで新規リスクを待たせる
            startup_recovery=True)

        def db_latest_1m_bar(pair: str):
            source = "mt5-live" if settings.datafeed.primary == "mt5" else settings.datafeed.primary
            return ohlcv.load_latest_cache_bar(conn_core, pair, "1m", source=source)

        def db_bars_from(pair: str, start: datetime, now: datetime, limit: int):
            source = "mt5-live" if settings.datafeed.primary == "mt5" else settings.datafeed.primary
            confirmed = now - timedelta(
                minutes=1, seconds=settings.datafeed.closed_bar_grace_sec)
            return ohlcv.load_cache_bars(conn_core, pair, "1m", source=source, since=start,
                                         until=confirmed, limit=limit)

        def db_healthcheck(pair: str, now: datetime | None = None) -> str:
            # `now` は呼び出し元 (TradeLoop) が単一の `clock.now()` から
            # 渡す — ここでは独自に読み直さない。単一 arg 呼び出し (既存
            # テスト・起動時チェック) との互換のため、省略時だけこの場で
            # 読む。
            if now is None:
                now = clock.now()
            # core_lock の外 (判断 thread) から呼ばれるので、scheduler の接続では読まない
            data_state = outage.state_from(conn_supervisor)
            if data_state != "ready":
                raise DataUnhealthy(
                    f"data state {data_state} for {pair} (outage in progress)")
            source = "mt5-live" if settings.datafeed.primary == "mt5" else settings.datafeed.primary
            for interval in settings.datafeed.primary_intervals:
                latest = ohlcv.load_latest_cache_bar(conn_supervisor, pair, interval,
                                                     source=source)
                # DB には確定足しか無い。最新の確定足 (開始 T) の次の足が確定するのは
                # T + 2×足幅 (+ 猶予) で、それまで DB は更新されないのが正常。だから
                # 「開始から 2×足幅 + 猶予 + freshness」以内なら健全とみなす。開始時刻に
                # freshness だけを当てると 1h 足は毎時 20 分以降ずっと不健全になり、判断
                # Mission が止まる (2026-09-22 の再起動直後に実機で観測)
                allowed = timedelta(
                    minutes=settings.datafeed.freshness_max_min
                    + 2 * sources.INTERVAL_MIN[interval]
                    + settings.datafeed.closed_bar_grace_sec / 60)
                if latest is None or now - latest.ts > allowed:
                    raise DataUnhealthy(f"closed DB bars unhealthy for {pair} {interval}")
            return settings.datafeed.primary

        healthcheck_provider.healthcheck = db_healthcheck

        def on_cache_maintenance(now: datetime) -> None:
            # 基準は毎回作り直す (起動時の基準のままだと、動かすほど足が貯まる)。
            # 普段の 1 回で消えるのは数本
            plan = ohlcv.build_retention_plan(
                settings.datafeed.retention,
                legacy_days=(None if settings.datafeed.retention is not None
                             else settings.datafeed.cache_retention_days),
                required_intervals=requirement_registry.required_intervals,
                now=now)
            ohlcv.prune_cache_anchored(conn_core, plan=plan, now=now)

        def signal_due_fn(now: datetime) -> bool:
            # eligible な pending が鮮度内にあり rate 内なら、建玉の有無によらず起動する
            return signal_due(conn_core, settings, now)

        # 通知は tick の中の通知と同じく、core_lock を抜けてから送る
        clock_sync_monitor = ClockSyncMonitor(
            conn=conn_core, activity=activity, notify=executor._notify)
        def fetch_fill_quote(pair: str, check) -> object:
            if supplied_quote_source:
                return executor.quote_fn(pair)
            return provider.get_quote(pair, deadline_check=check)

        # 指値の約定前の検査に使う気配。tick が core_lock の外で先に取る
        fill_quotes = PrefetchedQuotes(
            read_conn=conn_supervisor, fetch=fetch_fill_quote,
            deadline_factory=lambda: executor._make_deadline_checker(
                settings.worker.snapshot_max_age_sec),
            clock=clock, monotonic_fn=lambda: executor.monotonic_fn())
        progress = SchedulerProgress()
        signal_producer.progress = progress.mark
        news_fetching = BackgroundFetch("news", collector.collect, clock=clock)
        econ_fetching = BackgroundFetch(
            "econ", lambda: fetch_calendar(timeout_sec=econ.timeout_sec,
                                           cancelled=stop_event.is_set),
            clock=clock)
        scheduler = Scheduler(conn=conn_core, executor=executor,
                              settings=settings, state_store=state,
                              activity=activity, dd_policy=dd_policy,
                              paper_dd_health=paper_dd_health,
                              bars_fn=bars_fn if supplied_provider else db_latest_1m_bar,
                              bars_from_fn=None if supplied_provider else db_bars_from,
                              late_bars_fn=lambda: [
                                  bar for bar, _at in outage_facts.list_late_bars(
                                      conn_core, outage.storage_source)],
                              on_trade_mission=on_trade_mission,
                              on_news_cycle=news_fetching,
                              on_econ_cycle=econ_fetching,
                              on_econ_result=econ.apply,
                              fill_quotes=fill_quotes,
                              on_signal_maintenance=on_signal_maintenance,
                              on_cache_maintenance=on_cache_maintenance,
                              on_improve_tick=improve_supervisor.tick,
                              on_calendar_observe=calendar_notice.observe,
                              on_clock_observe=clock_sync_monitor.observe,
                              signal_due_fn=signal_due_fn,
                              stop_event=stop_event,
                              state_fn=gate_state_fn,
                              app_state_health=app_state_health,
                              econ_window=econ_window_settings,
                              pair_currencies=pair_currencies,
                              writer_admission=writer_admission,
                              progress=progress,
                              strategy_standing=functools.partial(
                                  deployment_standing, conn_core, plugins_dir),
                              indicator_deps=functools.partial(indicator_names, conn_core),
                              close_only_pairs=close_only.pairs)
        scheduler.unlocked_state_fn = app_state_health.gate(
            lambda: outage.state_from(app.conn_signal))

        # 判断の対象から外れた通貨に、新しい建玉を作らせない
        scheduler.cancel_close_only_limits()

        # 起動時の補完: 対象 event × pair の set 台帳を保存済みの event に揃える。
        # 失敗しても取引は止めない。
        try:
            econ.sync_sets()
        except Exception as exc:  # noqa: BLE001
            activity.write(Category.NEWS, "econ_refresh_failed",
                           f"sets: {safe_error_text(exc)}")

        # 起動時 reclaim 1 回 (コントローラ裁定): 前回停止時に claimed のまま
        # 残った signal を、次の tick を待たずに起動直後から回収対象にする。
        signals.reclaim_expired(conn_core, now=clock.now(),
                                lease_min=settings.plugin.signal_lease_min,
                                max_requeue=settings.plugin.signal_requeue_max)

        # Commands は conn_shell 束縛の broker を持つ (conn_core をシェルスレッドから触らない)
        shell_broker = PaperBroker(conn_shell, settings, clock)
        ask_wait_timeout_sec = (settings.llama_swap.timeout_sec
                                + settings.worker.worker_grace_sec
                                + settings.worker.worker_terminate_grace_sec + 10.0)
        commands = Commands(conn=conn_shell, state_store=state,
                            broker=shell_broker,
                            trade_loop=_SupervisorAsk(supervisor, ask_wait_timeout_sec,
                                                   stop_event),
                            activity=activity, log_dir=root / "logs", clock=clock,
                            health_latch=health_latch,
                            improve_supervisor=improve_supervisor,
                            policy_path=directives_path(root),
                            plugins_root=plugins_dir, settings=settings,
                            outage=outage)
        commands.limit_fill_hold_source = lambda: scheduler.limit_fill_hold_reason
        commands.clock_sync_source = clock_sync_monitor.status
        # ops 層は reconcile → sweep → expire (上) の後に作り、対話シェルにも同じ
        # レーンを使わせる。回復は listener を開く前 (run_service) に済ませる。
        conn_ops = connect(root / "data" / "agentic.db")
        econ_health = econ_signal_report.WorkerHealth()
        capacity_reader = econ_signal_report.CapacityReader(
            capacity_monitor.plan, root / "data" / "agentic.db", clock=clock.now)
        econ_status_cache = econ_signal_report.EconStatusCache(
            lambda: _compute_econ_signal(root, clock, capacity_reader, econ_health,
                                         pair_currencies))
        ops_service = _build_ops_service(
            root, settings, clock, conn_ops=conn_ops, state=state, activity=activity,
            health_latch=health_latch, supervisor=supervisor,
            improve_supervisor=improve_supervisor, plugins_dir=plugins_dir, outage=outage,
            trade_event_sink=trade_sink, ingest=ingest, admission=admission,
            econ_health=econ_health, capacity_reader=capacity_reader,
            econ_status_cache=econ_status_cache,
            strategy_evaluation=StrategyEvaluation(
                signal_producer.evaluation_status,
                loaded={(m.name, m.content_hash): m.pairs for m in approved
                        if getattr(m, "kind", None) == "strategy"},
                excluded={
                    **{(r.name, r.content_hash): "indicator_unresolved"
                       for r in inventory_result.rejected_strategies},
                    **{(m.name, m.content_hash): "closed_bars_unavailable"
                       for m in inventory_result.inventory.metas
                       if getattr(m, "name", None) in startup_removed
                       and getattr(m, "kind", None) == "strategy"}}),
            archive_usage=archive_usage, paper_dd_health=paper_dd_health,
            app_state_health=app_state_health,
            limit_fill_hold_source=lambda: scheduler.limit_fill_hold_reason,
            clock_sync_source=clock_sync_monitor.status)
        # 親専有の日次 report。市場の当日 close 後に 1 回、起動時は当日分が無ければ 1 回
        # (scheduler が呼ぶ。生成側が取引日で一意にする)。
        scheduler.register_daily_report(econ_signal_report.make_daily_report_callback(
            reports_dir=root / "data" / "improve_reports" / econ_signal_report.REPORT_DIR_NAME,
            anchor=root,
            open_conn=lambda: connect_readonly(root / "data" / "agentic.db"),
            capacity=capacity_reader, worker=econ_health,
            admission_status=admission.status, pair_currencies=pair_currencies,
            forward_targets=read_model_inputs.forward_targets_reader(plugins_dir)))
        # 週次の確定は日次 report とは別の専用 thread で動かす (scheduler は毎 tick 起こすだけ)。
        weekly_reports_dir = (root / "data" / "improve_reports"
                              / weekly_review_report.REPORT_DIR_NAME)
        weekly_history_wait = weekly_review.HistoryWait()
        weekly_tick = WeeklyReviewTick(
            open_conn=lambda: connect(root / "data" / "agentic.db"),
            propose=lambda conn: weekly_review_stops.propose_stops(
                conn, plugins_root=plugins_dir,
                read_inputs=lambda c: read_model_inputs.collect_inputs(
                    plugins_dir, c, raise_retryable=True),
                clock=clock.now, write_scope=writer_admission.deferred_write),
            finalize=lambda conn, label, close_at, now: weekly_review.finalize_week(
                conn, conn, label, close_at, now=now,
                read_inputs=lambda c: read_model_inputs.collect_inputs(
                    plugins_dir, c, raise_retryable=True),
                settings=settings, write_scope=writer_admission.deferred_write,
                clock=clock.now, history_wait=weekly_history_wait),
            report=lambda conn, label: weekly_review_report.ensure_report(
                conn, label, reports_dir=weekly_reports_dir, anchor=root),
            tidy=lambda conn, scope: strategy_proposals.prune(conn, plugins_dir, scope),
            write_scope=writer_admission.deferred_write, stop_event=stop_event,
            clock=clock.now)
        scheduler.register_weekly_review(weekly_tick.poll)
        # 取引 pair の取り込み済みの 1 分足を評価用の履歴へ写す (条件を満たす構成だけ)
        promote_tick = None
        if history_promote_eligible(settings):
            promote_tick = HistoryPromoteTick(
                open_conn=lambda: connect(root / "data" / "agentic.db"),
                pairs=list(settings.pairs),
                base_interval=settings.backtest.base_interval,
                reconcile=reconcile_interval(settings.backtest.base_interval,
                                             settings.datafeed.primary_intervals),
                admission=writer_admission, write_scope=writer_admission.deferred_write,
                activity=activity, stop_event=stop_event, clock=clock.now)
            scheduler.register_history_promote(promote_tick.poll)
        # 参照銘柄 (watch_symbols) と換算だけに要る銘柄の評価用履歴を bridge から取る
        # (条件を満たす構成だけ)
        reference_tick = None
        if history_reference_eligible(settings):
            reference_tick = HistoryReferenceTick(
                open_conn=lambda: connect(root / "data" / "agentic.db"),
                symbols=reference_symbols(settings),
                base_interval=settings.backtest.base_interval,
                base_url=settings.datafeed.mt5.bridge_url,
                state_fn=outage.state_from,
                admission=writer_admission, write_scope=writer_admission.deferred_write,
                stop_event=stop_event, clock=clock.now, fetch_lock_dir=root / "data")
            scheduler.register_history_reference(reference_tick.poll)
        # 相場の見取り図の足と気配を専用の表に取る (銘柄を設定した構成だけ)
        market_map_tick = None
        if market_map_eligible(settings):
            market_map_tick = MarketMapFetchTick(
                open_conn=lambda: connect(root / "data" / "agentic.db"),
                symbols=list(settings.market_map.symbols.values()),
                base_url=settings.datafeed.mt5.bridge_url,
                state_fn=outage.state_from,
                grace=timedelta(seconds=settings.datafeed.closed_bar_grace_sec),
                write_scope=writer_admission.deferred_write,
                stop_event=stop_event, clock=clock.now, fetch_lock_dir=root / "data",
                after_fetch=functools.partial(
                    build_market_map, currencies=dict(settings.market_map.symbols),
                    pairs=list(settings.pairs), watch_symbols=list(settings.datafeed.watch_symbols),
                    base_interval=settings.backtest.base_interval, pip_size_fn=pip_size_fn,
                    write_scope=writer_admission.deferred_write, stop_event=stop_event,
                    clock=clock.now))
            scheduler.register_market_map(market_map_tick.poll)
        # 取りこぼした改善通知と kill switch 遷移の event を、listener を開く前・
        # supervisor の開始前に出す。失敗は固定語で保留し、起動は続ける。
        ops_service.emit_pending_notices(improve_enabled=settings.notify.improve_events)
        commands.use_ops_service(ops_service)
        commands.use_econ_status_source(econ_status_cache.get)
        ops_recovered = _recover_ops(ops_service, conn_ops, activity)
        reaction_cursor = ReactionCursor()
        econ_worker = EconSliceWorker(
            read_conn=conn_econ_read, write_conn=conn_econ_write,
            core_lock=core_lock, admission=writer_admission,
            quote_fn=lambda pair: executor.quote_fn(pair),
            pip_size_fn=pip_size_fn,
            assumed_spread_pips_fn=lambda pair: _assumed_spread_pips(settings, pair),
            day_close_before_fn=lambda pair: day_close_before(settings.risk.pair_rules.get(pair)),
            now_fn=clock.now,
            after_cycle=lambda context: run_econ_reaction_pass(
                read=context.read, write=context.write, stopped=context.stopped,
                pair_currencies=pair_currencies,
                pip_size_fn=pip_size_fn,
                now=context.now, cursor=reaction_cursor))
        econ_measurer = CapacityMeasurer(
            open_conn=lambda: connect_readonly(root / "data" / "agentic.db"),
            measure_fn=econ_signal_report.slice_related_bytes, now_fn=clock.now)
        capacity_reader.attach_bytes_source(lambda: econ_measurer.measurement)
        capacity_reader.attach_measure_info_source(econ_measurer.info)
        app = App(conn_core=conn_core, conn_shell=conn_shell, settings=settings,
                   state=state, activity=activity, broker=broker,
                   executor=executor, provider=provider, econ=econ,
                   collector=collector, rag=rag, trade_loop=trade_loop,
                   reflection=reflection, scheduler=scheduler, commands=commands,
                   registry=registry, inventory_result=inventory_result,
                   approved_plugins=approved, core_lock=core_lock,
                   mission_watch=mission_watch, notifier=notifier,
                   runner=runner, owns_runner=owns_runner, clock=clock,
                   instance_lock=instance_lock, supervisor=supervisor,
                   improve_supervisor=improve_supervisor,
                   conn_supervisor=conn_supervisor, stop_event=stop_event,
                   progress=progress, fill_quotes=fill_quotes,
                   health_latch=health_latch,
                   watchdog_heartbeat=watchdog_heartbeat,
                   fatal_reason=None, ingest=ingest, outage=outage,
                   ops=ops_service, conn_ops=conn_ops, ops_recovered=ops_recovered,
                   root=root, conn_signal=conn_signal,
                   conn_admission=conn_admission, admission=admission,
                   writer_admission=writer_admission,
                   trade_event_sink=trade_sink, trade_event_token=trade_token,
                   econ_worker=econ_worker, econ_measurer=econ_measurer,
                   conn_econ_read=conn_econ_read,
                   conn_econ_write=conn_econ_write, econ_health=econ_health,
                   econ_status_cache=econ_status_cache, weekly_review_tick=weekly_tick,
                   history_promote_tick=promote_tick,
                   history_reference_tick=reference_tick,
                   market_map_tick=market_map_tick,
                   fetches=(news_fetching, econ_fetching),
                   close_only_notices=close_only.notices,
                   protection_unverified=close_only.unverified)
        wait_budget.evaluate_wait_budget(clock.now(), trigger="startup")
        return app
    except BaseException:
        # 2 周目レビュー (sonnet Minor / KAT-Coder Critical): 素の
        # `instance_lock.close()` だと close 自身が送出した例外が伝播し、
        # **元の失敗原因が呼び出し元から見えなくなる** (元の例外は __context__
        # に退避されるだけで、except 節やエントリの終了コード判定は新しい例外を
        # 見る)。解放の失敗より原因の伝播を優先する — ロックは fd なので
        # プロセス終了時に OS が回収する。
        # ops 層の接続 (ops レーンと決定用) は fd と WAL handle を持つので、
        # 元の例外を隠さない形で閉じる。
        if ops_service is not None:
            try:
                ops_service.shutdown(join_timeout=0.0)
            except Exception:  # noqa: BLE001
                pass
        if trade_token is not None:
            try:
                transitions.unobserve(trade_token)
            except Exception:  # noqa: BLE001
                pass
        if trade_sink is not None:
            try:
                trade_sink.stop()
            except Exception:  # noqa: BLE001
                pass
        if conn_ops is not None:
            try:
                conn_ops.close()
            except Exception:  # noqa: BLE001
                pass
        if conn_signal is not None:
            try:
                conn_signal.close()
            except Exception:  # noqa: BLE001
                pass
        if conn_admission is not None:
            try:
                conn_admission.close()
            except Exception:  # noqa: BLE001
                pass
        for econ_conn in (conn_econ_read, conn_econ_write):
            if econ_conn is not None:
                try:
                    econ_conn.close()
                except Exception:  # noqa: BLE001
                    pass
        try:
            instance_lock.close()
        except Exception:  # noqa: BLE001 — 元の例外を握り潰さないための抑制
            pass
        raise


# ---- 操作 API (ops 層・鍵・UDS listener) ---------------------------------------

_OPS_FLUSH_INTERVAL_SEC = 30.0


def _ops_limits(settings) -> OpsLimits:
    api = settings.api
    return OpsLimits(request_deadline_seconds=api.request_deadline_sec,
                     ops_lock_wait_seconds=api.ops_lock_wait_sec,
                     decision_deadline_seconds=api.decision_deadline_sec,
                     plugin_lock_wait_seconds=api.plugin_lock_wait_sec,
                     ask_deadline_seconds=api.ask_deadline_sec,
                     improve_start_deadline_seconds=api.improve_start_deadline_sec,
                     shutdown_join_seconds=api.shutdown_join_sec,
                     max_connections=api.max_connections)


def _api_limits(settings) -> ApiLimits:
    api = settings.api
    return ApiLimits(max_connections=api.max_connections,
                     max_body_bytes=api.max_body_bytes,
                     request_deadline_seconds=api.request_deadline_sec)


_STATUS_SETUP_CODES = frozenset({
    "setup_record_missing", "llm_unverified", "opencode_unverified",
    "bridge_not_connected", "env_key_missing", "indicators_missing", "no_strategy",
    "history_missing", "history_source_unconfigured", "approval_stalled",
    "landlock_unavailable", "yfinance_weekend_gap", "ops_incomplete", "ops_not_ready",
    "isolation_not_admitted", "start_pending", "linger_off",
    "improve_isolation_unavailable",
    "news_source_failing", "news_source_failing_more",
})


def _status_setup_value(kind: str, value, fallback):
    return sanitize_param(kind, value, fallback)


def _status_observed_at(value: datetime) -> str:
    if not isinstance(value, datetime):
        value = datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _serialize_status_setup(facts) -> dict:
    record_state = facts.record_state if facts.record_state in {"ok", "missing", "corrupt"} else "unknown"
    items = []
    for step in pending_steps(facts, for_status=True):
        if step.code not in _STATUS_SETUP_CODES:
            continue
        schema = STEP_PARAMS.get(step.code, {})
        params = {key: _status_setup_value(kind, step.params.get(key), fallback)
                  for key, (kind, fallback) in schema.items()}
        items.append({"code": step.code,
                      "severity": step.severity if step.severity in {"info", "warn", "action"} else "info",
                      "observed_at": _status_observed_at(step.observed_at), "params": params})
        if len(items) == 32:
            break
    return {"record_state": record_state, "pending_steps": items}


def _reference_status_rows(conn, ingest, now: datetime, settings) -> list[dict] | None:
    """strategy が参照する symbol (取引 pair と watch_symbols) の状態を返す。失敗しても status は止めない。"""
    try:
        return reference_rows(conn, ingest, now, symbols=readable_symbols(settings),
                              storage_source=ingest.storage_source)
    except Exception as exc:  # noqa: BLE001 — optional display must not break status
        _log.warning("status references unavailable: %s", type(exc).__name__)
        return None


def _compute_econ_signal(root: Path, clock, capacity_reader, econ_health,
                         pair_currencies=None) -> dict:
    """status 用の econ 集計。専用の短命な読取接続で、他の lock を持たずに計算する。"""
    conn = connect_readonly(root / "data" / "agentic.db")
    try:
        return econ_signal_report.econ_signal_status(
            conn, now=clock.now(), capacity=capacity_reader, worker=econ_health,
            pair_currencies=pair_currencies)
    finally:
        conn.close()


class _GuardNoticeProbe:
    """status 用に、現世代の kill switch event の欠けを読取接続で照合する。

    補助表示なので失敗しても status を止めない。失敗の warning は正常から失敗へ移ったときの
    1 行だけにし、status を頻繁に読まれても log を埋めない。
    """

    def __init__(self) -> None:
        self._failing = False

    def __call__(self, conn, state):
        try:
            shown = state.load(deadline=time.monotonic() + 2.0)
            pending_state, pending_generation, _ = plan_kill_switch_notice(conn, shown)
        except Exception as exc:  # noqa: BLE001 — 補助表示は status を止めない
            if not self._failing:
                self._failing = True
                _log.warning("status guard notice unavailable: %s", type(exc).__name__)
            return None
        self._failing = False
        return (pending_state is not None,
                pending_generation if pending_state is not None else None)


def _data_guidance(outage, conn, now) -> dict:
    """status の data に足す案内の値。読めなければ unknown (ready にも件数ゼロにも倒さない)。"""
    try:
        return dict(outage.guidance_snapshot(now, conn=conn))
    except Exception as exc:  # noqa: BLE001 — 補助表示は status を止めない
        _log.warning("data guidance unavailable: %s", type(exc).__name__)
        return unknown_guidance()


def _build_ops_service(root: Path, settings, clock, *, conn_ops, state, activity,
                       health_latch, supervisor, improve_supervisor, plugins_dir,
                       outage, trade_event_sink=None, ingest=None,
                       admission=None, econ_health=None,
                       capacity_reader=None, econ_status_cache=None,
                       paper_dd_health=None, app_state_health=None,
                       limit_fill_hold_source=None, clock_sync_source=None,
                       strategy_evaluation=None,
                       archive_usage: "list[switch.ArchiveUsage] | None" = None) -> OpsService:
    db_path = root / "data" / "agentic.db"
    status_lock = threading.Lock()
    landlock_cache: list[bool] = []

    def landlock_state() -> bool | None:
        # 表示専用。最初の status で 1 回だけ算出し、失敗は不明 (None) として扱う。
        if not landlock_cache:
            try:
                landlock_cache.append(bool(landlock.is_available()))
            except Exception:  # noqa: BLE001
                return None
        return landlock_cache[0]

    guard_notice_probe = _GuardNoticeProbe()

    def status_provider(wait_seconds: float | None = None) -> dict:
        # API thread から呼ばれる。core_lock も scheduler / ops の接続も使わず、
        # 読み取り専用の短命な接続だけで読む (outage の状態もその接続で読む)。
        # ``wait_seconds`` を渡す呼び出しは、DB の busy と lock の待ちをその時間で打ち切る
        until = None if wait_seconds is None else time.monotonic() + wait_seconds
        conn = connect_readonly(db_path)
        try:
            if not status_lock.acquire(
                    timeout=-1 if wait_seconds is None else wait_seconds):
                raise OpsError(ErrorCode.REQUEST_TIMEOUT)
            try:
                if until is not None:
                    # lock を待った分を引いた残りで busy を区切る
                    left = until - time.monotonic()
                    if left <= 0:
                        raise OpsError(ErrorCode.REQUEST_TIMEOUT)
                    conn.execute(f"PRAGMA busy_timeout={int(left * 1000)}")
                balance, equity = PaperBroker(conn, settings, clock).equity()
                active = orders.list_by_status(conn, "open", "pending_fill",
                                               "protection_pending")
                recent = missions.recent(conn, 1)
                uncertain_orders = order_uncertainties.count_since(
                    conn, clock.now() - timedelta(days=7))
                data_state = str(outage.state_from(conn))
                data_guidance = _data_guidance(outage, conn, clock.now())
                # カードの state も案内と同じ 1 回の読取りから作る。読めなければ自分の読みに戻す
                card_state = str(data_guidance.pop("state", data_state))
                references = (
                    _reference_status_rows(conn, ingest, clock.now(), settings)
                    if ingest is not None else None)
                admission_status = (admission.status(conn, clock.now())
                                    if admission is not None else None)
            finally:
                status_lock.release()
            guard_notice = guard_notice_probe(conn, state)
            try:
                landlock_ok = landlock_state()
                # 配備先が無いときは approved_plugins の存在しない旨の log を出さない。
                deployed = () if not plugins_dir.is_dir() else plugin_loader.approved_plugins(
                    conn, plugins_dir, settings=settings).inventory.metas
                facts = collect_pending_facts(
                    root, settings, conn, deployed_plugins=deployed,
                    clock=clock, landlock_available=landlock_ok)
                setup = _serialize_status_setup(facts)
            except Exception as exc:  # noqa: BLE001 — optional setup guidance must not break status
                _log.warning("status setup facts unavailable: %s", type(exc).__name__)
                setup = {"record_state": "unknown", "pending_steps": []}
        finally:
            conn.close()
        # 重い集計は status_lock の外で、共有 cache から読む。
        econ_signal = None
        if econ_status_cache is not None:
            try:
                econ_signal = econ_status_cache.get()
            except Exception as exc:  # noqa: BLE001 — 補助表示は status を止めない
                _log.warning("econ signal status unavailable: %s", type(exc).__name__)
        mission = None
        if recent:
            mission = {"loop": recent[0]["loop"], "status": recent[0]["status"],
                       "started_at": recent[0]["started_at"]}
        status = {"balance": balance, "equity": equity,
                  "orders": {"active": len(active)}, "mission": mission,
                  "uncertain_orders": uncertain_orders,
                  "health": {"latched": health_latch.is_latched(),
                             "failures": len(health_latch.summary())},
                  "data": {**data_guidance, "state": card_state}, "setup": setup}
        hold_reason = limit_fill_hold_source() if limit_fill_hold_source is not None else None
        if hold_reason and any(r["status"] == "pending_fill" for r in active):
            status["limit_fill_hold_reason"] = hold_reason
        clock_sync = clock_sync_source() if clock_sync_source is not None else None
        if clock_sync is not None:
            status["clock_sync"] = dict(clock_sync)
        if references:
            status["references"] = references
        if ingest is not None and references is None:
            status["references_unavailable"] = True  # 対象なし (空) とは別
        if archive_usage:  # 起動時の集計 (稼働中は数え直さない)
            measured = archive_usage[0]
            status["archive"] = {
                "total_bytes": measured.total_bytes, "finals": measured.finals,
                "missions": measured.missions,
                "threshold_bytes": measured.threshold_bytes, "over": measured.over,
                "measured_at": measured.measured_at.isoformat(),
                "measure_failures": measured.measure_failures}
        if guard_notice is not None:
            status["guard_notice_pending"], status["guard_notice_generation"] = guard_notice
        if admission_status is not None:
            status.update(admission_status)
        if econ_signal is not None:
            status["econ_signal"] = econ_signal
        if trade_event_sink is not None:
            # 理由別の件数だけ。理由の文言や event の中身は載せない
            status["trade_events"] = trade_event_sink.counters()
        # bot の health は検査済みの非機密値だけ。読めなくても status を落とさず unknown
        status["bot_health"] = bot_health.collect(root, clock.now().timestamp())
        return status

    def ask_submitter(question: str):
        submitted = supervisor.try_submit("ask", question=question)
        return submitted.future if submitted.accepted else None

    service = OpsService(
        conn_ops, wall_clock=clock.now, limits=_ops_limits(settings),
        policy_path=directives_path(root), state_store=state,
        status_provider=status_provider, log_path=root / "logs" / "agentic.log",
        activity_path=root / "logs" / "activity.log",
        datafeed_notices=True, paper_dd_health=paper_dd_health,
        app_state_health=app_state_health,
        ask_submitter=ask_submitter, improve_supervisor=improve_supervisor,
        plugins_root=plugins_dir, settings=settings, activity_log=activity,
        improve_reports_dir=root / "data" / "improve_reports",
        strategy_evaluation=strategy_evaluation)
    return service


def _recover_requests(conn, now) -> None:
    events = EventStore(conn, wall_clock=now)
    for request_id in change_requests.recover(conn, now()):
        change_requests.emit_state(conn, events, request_id)


def _recover_ops(ops: OpsService, conn_ops, activity) -> bool:
    """起動時回復 (plugin 切替 journal の reconcile の後)。失敗したら listener を開かない。"""
    try:
        ops.recover_after_journal()
    except Exception as exc:  # noqa: BLE001 — 取引と資金保護は止めない
        _log.exception("ops startup recovery failed")
        activity.write(Category.SYSTEM, "ops_recover_failed", safe_error_text(exc))
        return False
    try:
        ops.regenerate_policy()
    except Exception as exc:  # noqa: BLE001 — policy 投影の失敗は listener を止めない
        _log.exception("policy startup reconciliation failed")
        activity.write(Category.SYSTEM, "policy_reconcile_failed", safe_error_text(exc))
    return True


@dataclass
class ApiRuntime:
    server: ApiServer
    flush_stop: threading.Event
    flush_thread: threading.Thread


def _api_start_failed(app: App, code: str) -> None:
    """listener を開けなくても daemon と tick は続ける。health / activity / notifier へ。"""
    app.health_latch.record_failure(f"api_start_failed: {code}")
    try:
        app.activity.write(Category.SYSTEM, "api_start_failed", code)
    except Exception:  # noqa: BLE001
        _log.exception("api_start_failed activity write failed")
    try:
        app.notifier.send(f"[agentic-fx] 操作 API を起動できません ({code})。取引と資金保護は継続します")
    except Exception:  # noqa: BLE001
        _log.exception("api_start_failed notify failed")


def start_ops_api(app: App, root: Path) -> None:
    """鍵を読み、UDS listener を開く。失敗しても例外は出さない (I-8)。"""
    settings = app.settings
    if app.ops is None:
        return
    # bool の True だけを有効とみなす (設定以外の値で鍵を作り listener を開かない)。
    if settings.api.enabled is not True:
        # 利用者が明示的に無効にした場合。daemon の起動は拒否しない。
        _log.warning("operations API is disabled (api.enabled=false); listener not opened")
        app.activity.write(Category.SYSTEM, "api_disabled",
                           "api.enabled=false のため操作 API の listener を開きません")
        return
    if app.ops_recovered is not True:
        _api_start_failed(app, "ops_recovery_failed")
        return
    directory = ops_keys.key_dir(root)
    try:
        ops_keys.check_token_dir(directory, root=root)
        ops_keys.ensure_initialized(directory, root=root)
        keyset = ops_keys.load_keyset(directory)
        server = ApiServer(app.ops, keyset, Path(root) / settings.api.socket_path,
                           limits=_api_limits(settings), wall_clock=app.clock.now,
                           notifier=app.notifier,
                           display_timezone=settings.display_timezone)
        server.start()
    except (ops_keys.KeySetError, ApiStartError) as exc:
        _api_start_failed(app, exc.code)
        return
    except Exception:  # noqa: BLE001 — API の失敗で daemon を止めない
        _log.exception("operations API start failed")
        _api_start_failed(app, "api_start_failed")
        return
    flush_stop = threading.Event()

    def flush_loop() -> None:
        # 認証失敗等の抑止件数を 30 秒周期で書き出す (分境界の後 30 秒以内)。
        while not flush_stop.wait(_OPS_FLUSH_INTERVAL_SEC):
            try:
                server.flush_rejections()
            except Exception:  # noqa: BLE001
                _log.exception("api rejection flush failed")

    flush_thread = threading.Thread(target=flush_loop, name="afx-api-flush", daemon=True)
    flush_thread.start()
    app.api = ApiRuntime(server, flush_stop, flush_thread)
    app.activity.write(Category.SYSTEM, "api_started", f"socket={server.socket_path}")


def stop_ops_api(app: App) -> None:
    """停止順序: (1) listener を閉じる → (2) queued を shutdown 終端 → (3) running に
    停止合図 → (4) API thread・決定 worker・improve thread を bounded join。"""
    budget = getattr(getattr(app.settings, "api", None), "shutdown_join_sec", 5.0)
    if not isinstance(budget, (int, float)):
        budget = 5.0
    deadline = time.monotonic() + budget
    api = app.api if isinstance(app.api, ApiRuntime) else None
    if api is not None:
        api.server.close_listener()
    if app.ops is not None:
        try:
            app.ops.shutdown(join_timeout=max(0.0, deadline - time.monotonic()))
        except Exception:  # noqa: BLE001 — 停止シーケンスは最後まで走らせる
            _log.exception("ops shutdown failed")
    if api is not None:
        api.flush_stop.set()
        api.server.join(max(0.0, deadline - time.monotonic()))
        api.flush_thread.join(max(0.0, deadline - time.monotonic()))


def _splash_setup_section(app: App) -> str:
    """起動スプラッシュの「未完の手順」。算出に失敗しても起動は止めない。

    splash は起動直後の表示なので、その時点で非終端の journal 行は中断したもの。
    """
    try:
        setup_steps = pending_steps(collect_pending_facts(
            app.root, app.settings, app.conn_shell,
            deployed_plugins=app.approved_plugins, clock=app.clock))
        if not setup_steps:
            return ""
        shown = "\n".join(f"- {render_pending_step(step)}" for step in setup_steps[:3])
        return f"\n未完の手順 ({len(setup_steps)} 件)\n{shown}\n"
    except Exception as exc:  # noqa: BLE001 — 表示だけの情報で起動を止めない
        _log.warning("startup splash pending steps unavailable: %s", type(exc).__name__)
        return "\n未完の手順を算出できません (afx check を実行してください)\n"


def build_splash(app: App) -> str:
    """起動スプラッシュ。項目は最小でよい (運用しながら調整 — 設計書 §8)。

    transcript_json は機微データなので出さない (grep で自己確認済み)。
    """
    failure: str | None = None
    s = None
    try:
        s = app.state.load()
    except Exception as exc:  # noqa: BLE001 — 分類は共通の関数に任せる
        failure = state_error_view.failure_kind(exc)
        if failure is None:
            raise
    balance, equity = app.commands.broker.equity()  # conn_shell 側
    pending = len(approvals.pending(app.conn_shell))
    limits = len(orders.list_by_status(app.conn_shell, "pending_fill"))
    setup_section = _splash_setup_section(app)
    record_only = app.commands.record_only
    if failure is not None:
        kill_switch_word = state_error_view.headline(failure)
    elif record_only:
        kill_switch_word = paper_dd_view.KILL_SWITCH_WORD
    else:
        kill_switch_word = "LATCHED" if s.kill_switch_latched else "ok"
    marker_line = (MARKER_PENDING_NOTICE + "\n"
                   if failure is None and not record_only
                   and app.state.reconcile_marker() is not None else "")
    failure_lines = "".join(line + "\n" for line in state_error_view.detail_lines(failure))
    close_only_lines = "".join(line + "\n"
                               for line in getattr(app, "close_only_notices", ()))
    return (
        "=== agentic-fx ===\n"
        f"kill switch: {kill_switch_word}\n"
        f"{failure_lines}"
        f"{marker_line}"
        f"pairs: {', '.join(app.settings.pairs)}\n"
        f"{close_only_lines}"
        f"runner: {app.settings.runner.trade.backend}"
        f" ({app.settings.runner.trade.model})\n"
        f"risk: {app.settings.risk.risk_per_trade_pct}%/trade,"
        f" DD kill {app.settings.risk.drawdown_kill_pct}%,"
        f" daily {app.settings.risk.daily_loss_limit_pct}%\n"
        f"残高: {balance:,.0f} / 承認待ち: {pending} / 未約定指値: {limits}"
        + setup_section.rstrip("\n"))


def splash_footer(app: App, *, daemon: bool) -> str:
    """起動画面の最後の行。操作 API の listener を開いた後に、その結果を見て選ぶ。

    API が使えないと承認と保護の回復の手段が無いので、どちらの起動でも `afx ctl` は
    案内せず、直す先を示す。"""
    if not isinstance(app.api, ApiRuntime):
        text = ("操作 API は使えません。承認と保護の回復はできません。"
                "`api.enabled` か logs/activity.log の理由を直して再起動してください")
        return text if daemon else text + "。終了は Ctrl-C"
    if daemon:
        return "操作は `afx ctl`、停止・起動は systemctl --user"
    return "help で一覧。終了は Ctrl-C"


def _all_hard_keys_failed(app: App, exc: Exception) -> IngestTickReport:
    """取得を完了できなかった tick を、全 hard key が失敗した報告として表す。"""
    keys = app.outage.hard_keys
    return IngestTickReport(
        attempted=frozenset(keys), succeeded=frozenset(),
        failed=frozenset((key, safe_error_text(exc)) for key in keys),
        deferred=frozenset(), empty=frozenset())


def _report_tick_failure(app, now: datetime, event: str, exc: Exception) -> None:
    if not app.failure_reports.due(event, now, type(exc).__name__):
        return
    text = safe_error_text(exc)
    _log.warning("%s: %s", event, text)
    try:
        app.activity.write(Category.SYSTEM, event, text)
    except Exception:
        _log.exception("failed to record %s", event)


def _scheduler_tick_once(app: App) -> None:
    """`_scheduler_tick_body` を tick の観測印で覆う (単体テスト用シーム)。

    scheduler の DB 書込み要求フラグは、ここでは立てない。フラグは `conn_core` /
    `conn_signal` が実際に write transaction を開く範囲 (ingest の commit、
    `Scheduler.tick` の本体、signal maintenance の書込み) だけを、それぞれの場所で
    覆う。ingest の取得 (network)、日次 report の callback、improve の発火、
    deferred な通知はフラグの外で走る。
    """
    writer = getattr(app, "writer_admission", None)
    with bridge_observe.caller_scope("tick"):
        if writer is None:
            _scheduler_tick_body(app)
            return
        writer.tick_started()
        try:
            _scheduler_tick_body(app)
        finally:
            writer.tick_finished()


def _writer_scope(app: App):
    """scheduler の書込み要求フラグを立てる範囲。writer_admission が無ければ何もしない。"""
    writer = getattr(app, "writer_admission", None)
    return nullcontext() if writer is None else writer.scheduler_write()


def _scheduler_tick_body(app: App) -> None:
    """scheduler_thread の 1 tick 分 (抽出 — 単体テスト用シーム)。

    app.clock.now() を読んで scheduler に渡すことを固定する。

    tick 冒頭で `now` を 1 回だけ採り、`prepare`/`commit`/`observe`/`tick`
    の全ステップへ同じ値を渡す — tick の途中で時刻源を再度読むと、
    prepare が見た「不通の瞬間」と observe/tick が見る時刻がずれ得る。

    検収 B2 (2026-08-22): `Scheduler.tick()` は core_lock 保持下では
    improve tick の発火判定のみを行い、実際の呼び出しは遅延 callable の
    リストとして返す (`on_improve_tick` が sqlite write + thread spawn を
    伴うため core_lock 下では実行できない)。`with app.core_lock:` ブロック
    を抜けた**後**にそれらを順に実行する。
    """
    now = app.clock.now()
    ingest_result = None
    prepare_failed = False
    if app.outage is not None and app.ingest is None:
        # 価格取得を持たない構成は観測が来ない。最初の観測を待つ起動待ちは掛けない
        app.outage.release_startup_wait()
    if app.ingest is not None:
        try:
            _, report = app.ingest.prepare(now)
            ingest_result = report
            app.failure_reports.recovered("ingest_prepare_failed")
        except Exception as exc:  # noqa: BLE001 -- protection must still tick
            prepare_failed = True
            if app.outage is not None:
                ingest_result = _all_hard_keys_failed(app, exc)
            _report_tick_failure(app, now, "ingest_prepare_failed", exc)
        _mark_progress(app)
    fill_quotes = getattr(app, "fill_quotes", None)
    if fill_quotes is not None:
        # 約定待ちの指値の気配は core_lock の外で取る。同じ tick で約定の判定に使う
        # 1 分足の取得に失敗した pair は要求しない (他の足の失敗では見送らない)
        failed = () if ingest_result is None else ingest_result.failed
        fill_quotes.prefetch(
            skip_pairs={pair for (pair, interval), _error in failed
                        if interval == "1m"},
            skip_all=prepare_failed and ingest_result is None)
        _mark_progress(app)
    pending = []
    deferred: list = []
    tick_error: Exception | None = None
    try:
        with app.core_lock:
            # 未確定の書込みが残っていれば、観測より先に片付ける。
            settle = getattr(app.scheduler, "settle_residual", None)
            connection_clean = settle is None or settle(now)
            if (connection_clean and app.ingest is not None
                    and ingest_result is not None):
                # prepare() が例外を投げた tick は、全 hard key が失敗した
                # report に置き換えて observe まで進める (取得できなかった
                # tick を「観測なし」で流すと、停止の判定が 1 tick 遅れる)。
                # commit が例外を出した tick も同じ扱いにする。
                try:
                    if not prepare_failed:
                        with _writer_scope(app):
                            app.ingest.commit(app.conn_core)
                        app.failure_reports.recovered("ingest_commit_failed")
                except Exception as exc:  # noqa: BLE001 -- protection must still tick
                    if app.outage is not None:
                        ingest_result = _all_hard_keys_failed(app, exc)
                    _report_tick_failure(app, now, "ingest_commit_failed", exc)
                _mark_progress(app)
                try:
                    if app.outage is not None:
                        app.outage.observe(now, ingest_result)
                        app.failure_reports.recovered("outage_observe_failed")
                except Exception as exc:  # noqa: BLE001 -- protection must still tick
                    _report_tick_failure(app, now, "outage_observe_failed", exc)
            with app.executor.defer_notifications() as deferred:
                pending = app.scheduler.tick(now)
    except Exception as exc:  # noqa: BLE001 — maintenance を走らせた後で再送出する
        tick_error = exc
    finally:
        for text in deferred:
            try:
                app.executor.notifier.send(text)
            except Exception:  # noqa: BLE001 — 通知失敗で tick/hook を止めない
                _log.exception("deferred scheduler notification failed")
            _mark_progress(app)
    if tick_error is not None:
        # tick が例外で抜けると遅延 callable は失われる。signal の接続修復を
        # 含む maintenance は core_lock 解放後にここで 1 回だけ実行する。
        app.scheduler.run_signal_maintenance(now)
        raise tick_error
    for hook in pending:
        hook()
        _mark_progress(app)


def _mark_progress(app: App) -> None:
    progress = getattr(app, "progress", None)
    if progress is not None:
        progress.mark()


def _sweep_improve_notices(app: App) -> None:
    """終端 snapshot があるのに `finished` event が無い改善 mission と、kill switch の
    遷移 event を、tick ごとに拾う (起動時の回収と同じ関数)。失敗は tick を止めない。
    kill switch 側は改善通知の設定にかかわらず回る。"""
    if app.ops is None:
        return
    try:
        app.ops.emit_pending_notices(improve_enabled=app.settings.notify.improve_events)
    except Exception:  # noqa: BLE001
        _log.warning("improve_notice_skipped reason=sweep_failed")


def _watchdog_tick(app: App) -> None:
    """1 回分の watchdog 監視 (上書き 3)。activity/notifier の失敗はスレッドを
    殺さない — 呼び出し元 (watchdog スレッド) 側も広い try で包む。

    missions 行には書かない (finalize の所有者は
    `agentic_fx.loops.mission_finalize.finalize_mission` のみ — TradeLoop /
    ReflectionCycle の commit-core 相と、各ループの外側 `finally` の
    fail-closed 経路から呼ばれる。二重終端は CAS が防ぐ)。
    **`_run_recorded` はプラン 8 Task 15/16 で廃止済み** — 旧名で grep しても
    見つからない (レビュー 2 周目の指摘)。
    """
    entry = app.mission_watch.breached(grace_sec=60)
    if entry is None:
        return
    elapsed = app.mission_watch.time_fn() - entry.started
    try:
        app.activity.write(
            Category.SYSTEM, "mission_watchdog_breach",
            f"mission_id={entry.mission_id} loop={entry.loop} "
            f"elapsed={elapsed:.0f}s (timeout={entry.timeout_sec:.0f}s)")
    except Exception:  # noqa: BLE001
        _log.exception("watchdog activity write failed")
    try:
        app.notifier.send(
            f"[agentic-fx] Mission #{entry.mission_id} ({entry.loop}) が"
            f" 想定時間 ({entry.timeout_sec:.0f}s) を超過しています"
            f" (経過 {elapsed:.0f}s)")
    except Exception:  # noqa: BLE001
        _log.exception("watchdog notifier send failed")
    try:
        # Mission あたり 1 回だけ通知する (breached() は notified=True 以降 None を返す)
        app.mission_watch.mark_notified(entry.mission_id)
    except Exception:  # noqa: BLE001
        _log.exception("watchdog mark_notified failed")


def _thread_has_died(thread_obj) -> bool:
    """**起動前**と**死亡後**を区別する (レビュー2周目 codex Important)。

    `is_alive()` は「まだ start していないスレッド」でも `False` を返すため、
    起動順に依存した誤検出が起きる — 実測で両方向が発生した:
    ①`wd.start()` が先だと watchdog が未起動の scheduler を死亡と誤判定
    ②`th.start()` が先だと scheduler の初回 tick (`last = 0.0` なので待ち
    無しで走る) が未起動の watchdog を死亡と誤判定。**起動順を入れ替える
    だけでは原理的に片方しか塞げない。**

    `Thread.ident` は start 前は `None`、start 後は**死亡後も値が残る**ので、
    「ident が付いていて、かつ生きていない」= 本当に死んだ、と判定できる。
    """
    return getattr(thread_obj, "ident", 1) is not None and not thread_obj.is_alive()


def _repair_signal_connection(app: App) -> bool:
    """signal maintenance 専用接続を使える状態にする。使えれば True。

    接続が無い、transaction が残り rollback できない、rollback 後も
    transaction が残る、のいずれかなら旧接続を捨てて `connect()` で
    作り直し `App.conn_signal` を差し替える。作り直しに失敗したら
    `signal_conn_unavailable` を記録して False を返し、連続 3 回で fatal に乗せる。"""
    conn = app.conn_signal
    broken = conn is None
    if conn is not None:
        try:
            if conn.in_transaction:
                conn.rollback()
                broken = bool(conn.in_transaction)
        except Exception:  # noqa: BLE001
            broken = True
    if not broken:
        app.signal_connection_failures = 0
        return True
    if conn is not None:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        app.conn_signal = None
    try:
        app.conn_signal = connect(app.root / "data" / "agentic.db")
    except Exception as exc:  # noqa: BLE001
        app.signal_connection_failures += 1
        app.health_latch.record_failure(
            "signal_conn_unavailable: " + safe_error_text(exc))
        if app.signal_connection_failures >= 3:
            _record_fatal(app, app.stop_event, "signal connection unavailable")
        return False
    app.signal_connection_failures = 0
    return True


def _record_fatal(app: App, stop_event: threading.Event, reason: str) -> None:
    if app.fatal_reason is None:
        app.fatal_reason = reason
    # レビュー1周目 C-1: 記録・通知の**どちらの失敗でも** stop_event.set()
    # へ到達させる。ここが無防備だと、呼び出し元 (watchdog/scheduler) は
    # `except Exception` で握って周期的に同じ経路を再実行し、毎回同じ行で
    # 落ちるため**停止が永久にトリガーされない** (fatal_reason だけが立つ)。
    try:
        app.activity.write(Category.SYSTEM, "fatal_thread_death", reason)
    except Exception:  # noqa: BLE001
        _log.exception("failed to record fatal_thread_death")
    try:
        app.notifier.send(f"[agentic-fx] 致命的エラー: {reason} — 停止します")
    except Exception:  # noqa: BLE001
        _log.exception("failed to notify fatal_thread_death")
    stop_event.set()


_WATCHDOG_INTERVAL_SEC = 30.0
_SCHEDULER_JOIN_TIMEOUT_SEC = 30.0
#: scheduler の処理がこの秒数進まなければ固まったとみなす (下限)
_SCHEDULER_STALL_LIMIT_SEC = 600.0
#: 停滞を見つけてから process を必ず終わらせるまでの秒数。停止処理の通常の待ちより長い
_STALL_EXIT_DEADLINE_SEC = 120.0


def _default_dispatch_ceiling_sec(app: App) -> float:
    return mission_ceiling.watchdog_ceiling_sec(app.settings)


def _scheduler_stall_limit_sec(settings) -> float:
    """scheduler が進まないと判断する秒数。

    1 段の正当な待ちが設定で伸びる処理は、その設定に合わせて閾値も伸ばす。
    """
    worker = settings.worker
    # plugin: 起動 30 秒 + 呼び出し・close の待ち 3 回分 + name lock。余裕を足す
    plugin = (180.0 + 3 * settings.plugin.sandbox_timeout_sec
              + worker.plugin_lock_timeout_sec)
    # 足の取得は、満額の試行とその他の足の延長で、予算の 2.5 倍まで続く
    network = 2 * worker.data_hook_timeout_sec + 3 * settings.datafeed.ingest_budget_sec
    return max(_SCHEDULER_STALL_LIMIT_SEC, plugin, network)


def _arm_stall_exit() -> None:
    """固まった thread や lock を main が待ち続けても、期限で非 0 終了させる。

    C の thread が終了させるので、GIL を握ったまま固まっていても働く。stderr には
    全 thread の stack が出る。仕掛けられなければ Python の thread で代える。
    """
    try:
        faulthandler.dump_traceback_later(_STALL_EXIT_DEADLINE_SEC, exit=True,
                                          file=sys.__stderr__)
    except Exception:  # noqa: BLE001 — log や lock が固まっていても終われるようにする
        try:
            threading.Thread(target=_exit_after, args=(_STALL_EXIT_DEADLINE_SEC,),
                             daemon=True, name="stall-exit").start()
        except Exception:  # noqa: BLE001 — 期限を置けないなら今すぐ終わる
            os._exit(1)


def _exit_after(seconds: float) -> None:
    time.sleep(seconds)
    os._exit(1)


class _SettingsRestart:
    """設定の反映による停止。先に始まった別の停止を、反映の停止と言わない。

    理由は最初の 1 つだけが残る。signal の handler は main thread の途中に割り込むので、
    lock でなく、割り込まれない 1 回の `dict.setdefault` で決める。"""

    def __init__(self, stop_event: threading.Event) -> None:
        self._stop_event = stop_event
        self._first: dict[str, tuple[str, object]] = {}

    def _decide(self, reason: str) -> bool:
        mark = (reason, object())
        return self._first.setdefault("reason", mark) is mark

    @property
    def claimed(self) -> bool:
        return self._first.get("reason", ("",))[0] == "settings"

    def ordinary_stop(self) -> None:
        """利用者の停止。先に決まっていれば、その理由のままにする。"""
        self._decide("ordinary")

    def request(self) -> None:
        if self._stop_event.is_set() or not self._decide("settings"):
            return
        # 自分から止まるときは systemd の停止の上限が働かない。固まっても必ず終わらせる
        try:
            _arm_stall_exit()
        finally:
            self._stop_event.set()


def _attach_settings(app: App, root: Path, running: RunningSettings,
                     restart: _SettingsRestart, stop_event: threading.Event) -> SettingsView | None:
    """設定の反映の部品を ops に付ける。付けられなくても取引と資金保護は続ける。"""
    if not isinstance(app.ops, OpsService):
        return None

    def open_conn():
        return connect(root / "data" / "agentic.db")

    settings = running.settings
    parts = settings_apply.Parts(
        try_improve_model=lambda candidate, stop: model_trial.improve_trial(
            root, candidate, clock=app.clock, stop_event=stop),
        try_trade_model=lambda candidate, stop: model_trial.trade_trial(
            root, candidate, clock=app.clock, stop_event=stop),
        request_restart=restart.request,
        improve_wait_sec=mission_ceiling.improve_ceiling_sec(settings),
        trade_wait_sec=mission_ceiling.dispatch_ceiling_sec(settings))
    apply = settings_apply.SettingsApply(
        root, running, improve=app.improve_supervisor, trade=app.supervisor,
        connect=open_conn, clock=app.clock.now, stop_event=stop_event, parts=parts,
        activity=app.activity)
    view = SettingsView(root, running, connect=open_conn, clock=app.clock.now)
    try:
        app.ops.attach_settings(apply, view)
    except Exception as exc:  # noqa: BLE001 — 前の反映の後始末は、定期の処理がやり直す
        _log.warning("settings apply recovery deferred: %s", type(exc).__name__)
    app.settings_apply = apply
    return view


class _GoodSettings:
    """設定 file の設定で正常に 1 周を終えたら、その全文を控える。控えたら見ない。"""

    def __init__(self, root: Path, running: RunningSettings) -> None:
        self._root, self._text = root, running.text
        self.done = False

    def consider(self, app: App) -> None:
        """誤りなく終わった周の直後に、scheduler の thread が呼ぶ。"""
        try:
            if app.scheduler.snapshot_in_tick is True and self._healthy(app):
                self.done = last_good.note_good(self._root, self._text, app.clock.now())
        except Exception as exc:  # noqa: BLE001 — 控えの都合で取引を止めない
            _log.warning("last good settings were not considered: %s", type(exc).__name__)

    @staticmethod
    def _healthy(app: App) -> bool:
        with app.core_lock:
            if app.scheduler.state_fn() != "ready":
                return False
            # 稼働中に届いた気配で spread が分かれば、保護を確かめられる
            unknown = {pair for pair in app.protection_unverified
                       if app.executor.last_spread_fn(pair) is None}
            return not unknown or not any_may_hold(app.conn_core, unknown)


def _tick_noting_first(app: App) -> None:
    """1 周を回す。起動後の最初の周は、保護が働いたかを設定の反映に渡す。

    設定を控えるまでは、誤りなく終わった周のたびに、控えてよいかも見る。"""
    apply = getattr(app, "settings_apply", None)
    good = getattr(app, "good_settings", None)
    first = apply is not None and not apply.cycle_noted
    if not first and (good is None or good.done):
        _scheduler_tick_once(app)
        return
    finished = False
    with app.activity.recording() as events:
        try:
            _scheduler_tick_once(app)
            finished = True
        finally:
            if first:
                apply.note_cycle(
                    ok=(finished and not app.protection_unverified
                        and not events & settings_apply.PROTECTION_FAULTS),
                    marked=app.scheduler.snapshot_recorded)
    if good is not None and not good.done and not events & settings_apply.PROTECTION_FAULTS:
        good.consider(app)


def _start_model_check(view: SettingsView | None) -> None:
    """一覧の取得は CLI と通信を使う。起動も停止も待たせない。"""
    if view is None:
        return
    try:
        threading.Thread(target=view.check_after_start, daemon=True,
                         name="afx-model-check").start()
    except RuntimeError as exc:
        _log.warning("model check could not start: %s", exc)


def _watchdog_check(app: App, scheduler_thread_obj: threading.Thread,
                    stop_event: threading.Event, *,
                    heartbeat_grace_sec: float = 30.0,
                    dispatch_ceiling_sec: float | None = None,
                    progress: SchedulerProgress | None = None,
                    stall_limit_sec: float | None = None,
                    on_stall: Callable[[], None] | None = None) -> None:
    # レビュー1周目 I-3 に伴う追加: **停止シーケンスが始まっていたら何も
    # 判定しない。** 停止中は main が supervisor を shutdown しスレッドが
    # 順に終了していくため、その終了を「死亡」と誤認して fatal をラッチ
    # すると graceful な停止が終了コード 1 になる。停止の実行主体は常に
    # main であり、停止中の監視は不要 (scheduler→watchdog 方向にも同じ
    # ガードが既にある)。
    if stop_event.is_set():
        return
    if _thread_has_died(scheduler_thread_obj):
        _record_fatal(app, stop_event, "scheduler thread is dead")
        return
    idle = None if progress is None else progress.idle_sec()
    limit = _SCHEDULER_STALL_LIMIT_SEC if stall_limit_sec is None else stall_limit_sec
    if idle is not None and idle > limit:
        # 記録や通知が固まっても終われるように、先に期限を仕掛ける
        if on_stall is not None:
            try:
                on_stall()
            except Exception:  # noqa: BLE001 — 期限を仕掛けられなくても停止へ進む
                _log.exception("failed to arm stall exit deadline")
        _record_fatal(app, stop_event, "scheduler thread is stalled")
        return
    if not app.supervisor.is_alive():
        _record_fatal(app, stop_event, "supervisor thread is dead")
        app.supervisor.fail_pending(exc=RuntimeError("supervisor thread died"))
        return
    if time.monotonic() - app.supervisor.heartbeat > heartbeat_grace_sec:
        _record_fatal(app, stop_event, "supervisor heartbeat stale")
        return
    ceiling = (dispatch_ceiling_sec if dispatch_ceiling_sec is not None
               else _default_dispatch_ceiling_sec(app))
    busy_since = app.supervisor.busy_since
    if busy_since is not None and time.monotonic() - busy_since > ceiling:
        _record_fatal(app, stop_event,
                      f"supervisor dispatch exceeded ceiling ({ceiling:.0f}s)")
        app.supervisor.fail_pending(exc=RuntimeError("supervisor dispatch hung"))
        return
    _watchdog_tick(app)


def _check_watchdog_health(app: App, watchdog_thread_obj: threading.Thread,
                           stop_event: threading.Event, *,
                           wd_heartbeat_grace_sec: float = 90.0) -> None:
    # レビュー3周目 F0: `_watchdog_check` (watchdog→scheduler 方向) と**対称**
    # にする。1周目 I-3 のガードは片方向にしか転写されておらず、こちらは
    # 呼び出し元 (`scheduler_thread`) の外側ガードだけに頼っていた。外側
    # ガードは check-then-act であり、通過した直後に main が
    # `stop_event.set()` すると、graceful に終了した watchdog を「死亡」と
    # 誤認して fatal をラッチし、正常停止が終了コード 1 になる。停止の実行
    # 主体は常に main なので、停止中の監視はどちらの方向にも不要。
    if stop_event.is_set():
        return
    if _thread_has_died(watchdog_thread_obj):
        _record_fatal(app, stop_event, "watchdog thread is dead")
        return
    if time.monotonic() - app.watchdog_heartbeat > wd_heartbeat_grace_sec:
        _record_fatal(app, stop_event, "watchdog heartbeat stale")


def _busy_resources_after_join(scheduler_still_busy: bool,
                               supervisor_still_busy: bool,
                               improve_still_busy: bool = False,
                               report_still_busy: bool = False,
                               econ_still_busy: bool = False,
                               fetch_still_busy: bool = False) -> frozenset[str]:
    busy: set[str] = set()
    if fetch_still_busy:
        # 残った取得は記事を保存しうる。単一起動の所有権も離さない。
        busy.add("rag")
        busy.add("instance_lock")
    if econ_still_busy:
        busy.add("conn_econ_read")
        busy.add("conn_econ_write")
        # 残った worker は旧 App の DB に書ける。単一起動の所有権は離さない。
        busy.add("instance_lock")
    if (scheduler_still_busy or supervisor_still_busy or improve_still_busy
            or report_still_busy):
        busy.add("conn_core")
        busy.add("conn_signal")
        busy.add("conn_admission")
        # 残った thread が遷移を起こし得る間は observer と sink を外さない (event を無記録にしない)。
        busy.add("trade_event_observer")
        busy.add("trade_event_sink")
        # レビュー2周目 codex Critical: `instance_lock` は単なる close 対象
        # ではなく**残存 App 全体の単一起動所有権**を表す。残存スレッドが
        # 旧 App の DB/broker/runner を使っているのに flock を解放すると、
        # 別プロセス (または同一プロセスの再 build_app) が起動でき、後発の
        # `recover_interrupted` が**旧 supervisor がまだ処理している
        # `running` mission を `interrupted` に書き換える**。設計書 §5.6 の
        # 「使用中資源は閉じず leak を選ぶ」はこの資源にも適用される。
        #
        # (レビュー3周目 F1) **この leak は現実的にはプロセス終了でしか
        # 回収されない。** flock は open file description に紐づくので、
        # 解放されるのは lock を保持する file object が close された時
        # (明示 close または参照喪失) — だが busy skip した以上その file
        # object は残存 App が握ったままであり、close される契機が無い。
        # 同一プロセス内で `run_service` を再度呼ぶ経路を将来足すと、
        # **別の file object で開き直しても競合し** (これは同一プロセス内でも
        # 成立する。`store/instance_lock.py` のテストが前提にしている挙動)、
        # 以降ずっと `InstanceAlreadyRunning` になる。
        # 現状の本番エントリ (console_script / `__main__`) はどちらも
        # `run_service` の戻り値を終了コードにしてプロセスを終えるため成立
        # している。**「run_service は 1 プロセスにつき 1 回」が契約である。**
        busy.add("instance_lock")
    if supervisor_still_busy:
        busy.add("conn_supervisor")
    return frozenset(busy)


def _receive_econ_on_stop(app: App) -> None:
    """失敗しても停止は続ける (予定は次の取得で入る)。"""
    receive = getattr(app.scheduler, "receive_econ_on_stop", None)
    if receive is None:
        return
    if not app.core_lock.acquire(timeout=5.0):
        _log.warning("econ result was not stored on stop: core_lock is busy")
        return
    try:
        receive(app.scheduler.executor.clock.now())
    except Exception:  # noqa: BLE001
        _log.exception("econ result was not stored on stop")
    finally:
        app.core_lock.release()


def _exit_code(app: App, scheduler_alive: bool,
               supervisor_alive: bool, improve_alive: bool = False,
               report_alive: bool = False, econ_alive: bool = False,
               fetch_alive: bool = False) -> int:
    if app.fatal_reason is not None:
        return 1
    return 1 if (scheduler_alive or supervisor_alive or improve_alive
                 or report_alive or econ_alive or fetch_alive) else 0


#: 起動時診断 thread の shutdown 時の join 上限。通常は即座に終わる。集合外で自己試験が
#: 長引いても shutdown をこれ以上は待たせない (daemon thread なので process 終了で片付く)
_SANDBOX_DIAG_JOIN_TIMEOUT_SEC = 10.0
_IMPROVE_HOST_START_TIMEOUT_SEC = 10.0
_IMPROVE_HOST_START_POLL_SEC = 0.05


def _log_plugin_sandbox_diagnostics() -> None:
    """plugin worker を隔離できるか (共通 admission) と seccomp の kernel log を
    読めるかを起動時に eager に測り、1 行ずつ技術ログに出す。

    失敗しても service は起動する (隔離できない間は、plugin の評価ごとに
    `sandbox_unavailable` で fail closed する)。admission の結果は process 内に
    残るので、以後の評価は測り直さない。"""
    try:
        lines = startup_diagnostics()
    except Exception:  # noqa: BLE001  診断の失敗で起動を止めない
        _log.exception("plugin sandbox startup diagnostics failed")
        return
    for line in lines:
        degraded = (": unavailable" in line or "check_failed" in line
                    or ("kernel log:" in line and "kernel_log_readable" not in line))
        (_log.warning if degraded else _log.info)("%s", line)


def _log_improve_isolation_diagnostics(settings: object, root: Path,
                                       stop_event: threading.Event | None = None) -> None:
    """改善 mission の CLI 隔離の起動時の処理と、その結果の 1 行 (技術ログ)。

    有効化の定数が真なら mission cgroup host を 1 回起こし (unit の admission、afx の
    `supervisor/` への自己移動、前回の `m-*` の回収) 設定の backend を判定する。偽なら afx の
    cgroup を動かさず、unit admission と kernel の probe の結果を読むだけ。失敗しても起動は
    止めない (隔離できない間、隔離の経路は mission ごとに fail closed する)。"""
    from agentic_fx.core import improve_admission

    try:
        line = improve_admission.startup(settings, root,
                                         deadline=time.monotonic() + 10.0,
                                         stop_event=stop_event,
                                         technical_log=lambda detail: _log.info("%s", detail))
    except Exception:  # noqa: BLE001  診断の失敗で起動を止めない
        _log.exception("improve isolation startup failed")
        return
    _log.info("%s", line)


def _wait_for_improve_host_start(isolation_thread: threading.Thread) -> None:
    from agentic_fx.core import improve_admission

    deadline = time.monotonic() + _IMPROVE_HOST_START_TIMEOUT_SEC
    while (improve_admission.current_host() is None
           and isolation_thread.is_alive()):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _log.warning("improve isolation: host start did not finish within 10s; continuing")
            return
        isolation_thread.join(timeout=min(_IMPROVE_HOST_START_POLL_SEC, remaining))


#: slice worker の thread の shutdown 時の join 上限。worker は 1 本の短い transaction
#: ごとに、また quote を取りに行く前に停止要求を見る。待つ可能性があるのは取得中の
#: quote 1 回だけで、これは止められない。quote の source 連鎖は最大 3 つ (mt5 /
#: twelvedata / yfinance) で各 10 秒の timeout なので最悪 30 秒、余白を足して 45 秒。
_ECON_WORKER_JOIN_TIMEOUT_SEC = 45.0
#: ニュースと経済指標の取得 thread を、2 つ合わせて停止で待つ上限
_FETCH_JOIN_TIMEOUT_SEC = 45.0


def _run_econ_slice_worker(app: App, stop_event: threading.Event) -> None:
    """停止まで worker を回す。set 台帳の起動時補完は `build_app` が scheduler の
    起動前に済ませている。worker が例外で抜けても daemon は止めない。
    """
    try:
        app.econ_worker.run(stop_event)
    except Exception:  # noqa: BLE001
        _log.exception("econ slice worker stopped")


def _run_econ_capacity_measurer(app: App, stop_event: threading.Event) -> None:
    """停止まで容量を定期に測る。例外で抜けても daemon は止めない。"""
    try:
        app.econ_measurer.run(stop_event)
    except Exception:  # noqa: BLE001
        _log.exception("econ capacity measurer stopped")


STOPPING_NOTICE = ("停止しています (実行中の処理を片付けています。"
                   "待てないときは Ctrl-\\。後始末を飛ばします)")


def _mark_run_started(app: App, root: Path, run_id: str) -> int | None:
    """実行中の印を書く。異常終了の知らせを出すなら間の回数。失敗は起動を止めない。"""
    try:
        conn = connect(root / "data" / "agentic.db")
        try:
            return run_marker.mark_started(conn, app.clock.now(), run_id)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        _log.warning("service run marker not written: %s", safe_error_text(exc))
        return None


def _mark_run_clean(app: App, root: Path, run_id: str) -> None:
    try:
        conn = connect(root / "data" / "agentic.db")
        try:
            run_marker.mark_clean(conn, app.clock.now(), run_id)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        _log.warning("service run marker not cleared: %s", safe_error_text(exc))


def _notify_resumed(app: App, suppressed: int) -> None:
    extra = f" (前の知らせの後にも {suppressed} 回)" if suppressed else ""
    text = f"[agentic-fx] 異常終了の後に再開しました{extra}。{ALERT_ASK_TEXT}"
    try:
        app.activity.write(Category.SYSTEM, "resumed_after_abnormal_exit",
                           f"suppressed={suppressed}")
        app.notifier.send(text)
    except Exception:  # noqa: BLE001
        _log.warning("resume notice failed")


def _notify_fallback(app: App, root: Path, running: RunningSettings) -> None:
    """控えの設定で起動したことを知らせる。設定の値は出さない。"""
    fallback = running.fallback
    try:
        when = convert_or_raw(fallback.recorded_at, app.settings.display_timezone,
                              utc_fallback=True)
        if _settings_file(root, running).differs():
            what = f"最後に動いた設定 ({when}) で保護だけを続けています。新しい取引は止めています"
            ask = "file を直して「反映して」と頼んでください"
        else:
            what = f"最後に動いた設定 ({when}) で起動しました"
            ask = "file は動いている設定と同じ内容に戻っているので、取引も続けます"
        text = (f"設定 file で起動できず、{what}。"
                f"理由: {last_good.reason_text(fallback.reasons)}。{ask}")
        app.activity.write(Category.SYSTEM, "settings_fallback_started", text)
        app.notifier.send(f"[agentic-fx] {text}")
    except Exception as exc:  # noqa: BLE001 — 知らせの失敗で保護を止めない
        _log.warning("settings fallback notice failed: %s", type(exc).__name__)


def _settings_file(root: Path, running: RunningSettings) -> settings_requests.FileComparison:
    return settings_requests.FileComparison(settings_requests.settings_path(root), running)


def run_service(root: Path, *, daemon: bool = False,
               _stop_event: threading.Event | None = None) -> int:
    """`_stop_event` はテスト用のシーム (fix round 1 F4)。省略時は内部で
    `threading.Event()` を生成する (本番挙動は不変)。テストは事前に `.set()`
    済みのイベントや、`.wait()` から `KeyboardInterrupt` を送出するカスタム
    実装を注入することで、実スリープ・実シグナルなしに shutdown 経路を検証
    できる。"""
    root = Path(root).resolve()
    try:
        _raise_if_start_marker_present(root)
    except EnrollInProgress:
        print(f"afx: {ENROLL_IN_PROGRESS}", file=sys.stderr)
        return EXIT_ENROLL_IN_PROGRESS
    except SetupInProgress:
        print(f"afx: {SETUP_IN_PROGRESS}", file=sys.stderr)
        return EXIT_SETUP_IN_PROGRESS
    ensure_initialized(root)
    # 設定の検証は環境を変えないので、.env はここ (daemon 起動の top-level) で
    # 明示的に読む。build_app 以降の env 参照より前に置く。
    load_env_file(root / ".env")
    start = last_good.choose(root)
    if start.running is None:
        print(start.error, file=sys.stderr)
        return 78
    running = start.running
    settings = running.settings
    if running.fallback is not None:
        # 使えなかった file の誤りの文は値を含みうるので、ここでは語だけを出す
        print("afx: settings_fallback: 設定 file で起動できないため、最後に動いた設定で起動します: "
              + last_good.reason_text(running.fallback.reasons), file=sys.stderr)
    setup_technical_logging(root / "logs", settings.logging.level,
                            daemon=daemon)
    warn_surplus_pair_rules(settings)
    stop_event = _stop_event if _stop_event is not None else threading.Event()
    protecting = threading.Event()
    try:
        return _serve(root, running, daemon=daemon, stop_event=stop_event,
                      protecting=protecting)
    except Exception as exc:
        if not protecting.is_set():
            last_good.note_failed_start(root, running, exc, unit_admission.check_restart)
        raise


def _serve(root: Path, running: RunningSettings, *, daemon: bool,
           stop_event: threading.Event, protecting: threading.Event) -> int:
    """組み立てから停止まで。`protecting` は、保護の thread を起こし終えたら立てる。"""
    settings = running.settings
    # 控えで起動したときだけ渡す
    hold = ({} if running.fallback is None else
            {"settings_differ": _settings_file(root, running).differs})
    try:
        app = build_app(root, settings=settings, stop_event=stop_event, **hold)
    except EnrollInProgress:
        # systemd が RestartPreventExitStatus で再起動しないよう、専用の終了コードで返す。
        print(f"afx: {ENROLL_IN_PROGRESS}", file=sys.stderr)
        return EXIT_ENROLL_IN_PROGRESS
    except SetupInProgress:
        print(f"afx: {SETUP_IN_PROGRESS}", file=sys.stderr)
        return EXIT_SETUP_IN_PROGRESS
    except PreflightFailure as exc:
        print(f"afx: {exc.code}: {exc}", file=sys.stderr)
        last_good.note_failed_start(root, running, exc, unit_admission.check_restart)
        # marker 欠落は手で直すまで直らないので、専用の終了コードで再起動を止める。
        return time_cutover.EXIT_MARKER_MISSING if exc.code == time_cutover.MARKER_MISSING else 1

    # 停止要求のシグナルは build_app の成功の直後 (起動画面・診断 thread・各 thread より前) に
    # 登録する。後ろにあると、その間に届いた SIGTERM は即時終了、SIGINT は KeyboardInterrupt
    # になり、停止処理 (停止・join・close・記録) を飛ばしてしまう。SIGINT は daemon でも
    # 対話でも同じく停止要求で、停止処理の途中の 2 回目は無視して後始末を最後まで行う。
    # 利用者が止めたか。内部の故障でも stop_event は立つので、別に持つ。
    requested = threading.Event()
    restart = _SettingsRestart(stop_event)

    def request_stop(*_args) -> None:
        restart.ordinary_stop()
        requested.set()
        stop_event.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    if running.fallback is not None:
        # 前の反映の結果を決める前に残す。決めた後に止まっても、次の起動が同じ結果にできる
        last_good.note_fallback(root, running.fallback)
    settings_view = _attach_settings(app, root, running, restart, stop_event)
    if running.fallback is None:
        app.good_settings = _GoodSettings(root, running)

    warning = Policy(directives_path(root)).size_warning()
    if warning:
        print(warning)
    print(build_splash(app))
    # 改善 CLI の隔離: 有効化の定数が真なら mission cgroup host の起動と admission、偽なら
    # 読むだけの診断を別 thread で行う。host の準備中に plugin 診断が worker を起こして
    # unit root の topology を変えないよう、host が入るか thread が終わるまでだけ待つ。
    isolation_thread = threading.Thread(
        target=_log_improve_isolation_diagnostics, args=(settings, root, stop_event),
        daemon=True,
        name="improve-isolation-diag")
    isolation_thread.start()
    _wait_for_improve_host_start(isolation_thread)
    # 診断は起動の同期経路から外す。admission の canary (90 秒) と自己試験
    # mission (最大 600 秒) を同期で走らせると service_started と scheduler
    # (資金保護) の起動がそのぶん遅れる。別 daemon thread で走らせ、結果は
    # 非同期にログへ出す。shutdown では 10 秒だけ join する (下の finally)
    diag_thread = threading.Thread(
        target=_log_plugin_sandbox_diagnostics, daemon=True, name="sandbox-diag")
    diag_thread.start()
    app.activity.write(Category.SYSTEM, "service_started",
                       f"daemon={daemon} "
                       f"decision_timeframe={settings.datafeed.decision_timeframe} "
                       f"context_timeframes={settings.datafeed.context_timeframes} "
                       "context_daily_call_budget="
                       f"{settings.datafeed.context_daily_call_budget} "
                       "(UTC 日, プロセス内) "
                       "プロセス再起動で当日カウンタは 0 に戻る")

    def scheduler_thread() -> None:
        last = 0.0
        app.progress.bind()
        while not stop_event.is_set():
            app.progress.mark()
            if time.monotonic() - last >= TICK_INTERVAL_SEC:
                last = time.monotonic()
                if stop_event.is_set():
                    break  # 停止フェーズ: 新しい tick を開始しない
                try:
                    _tick_noting_first(app)
                except Exception:  # noqa: BLE001
                    _log.exception("tick failed")
                finally:
                    writer = getattr(app, "writer_admission", None)
                    if writer is not None:
                        writer.note_next_tick(last + TICK_INTERVAL_SEC)
                app.progress.mark()
                if not stop_event.is_set():
                    _sweep_improve_notices(app)
                app.progress.mark()
                if not stop_event.is_set():
                    try:
                        _check_watchdog_health(app, wd, stop_event)
                    except Exception:  # noqa: BLE001
                        _log.exception("watchdog health check failed")
            stop_event.wait(1)

    # レビュー1周目 I-3: dispatch ceiling は**ここで 1 度だけ**求め、
    # watchdog のチェックと supervisor.join の budget が同じ値を共有する
    # 構造にする。両者が独立に同じ関数を呼ぶ形だと、片方だけを書き換える
    # 変異 (実測で全件緑のまま生存) を構造的に防げない。**join budget が
    # ceiling より小さいと main が先に join を諦め、watchdog の
    # `busy_since` 軸が構造的に到達不能になり `fatal_reason` がその経路で
    # 永久にラッチしない** (裁定 B の決め手)。
    dispatch_ceiling_sec = _default_dispatch_ceiling_sec(app)
    stall_limit_sec = _scheduler_stall_limit_sec(settings)

    def watchdog_thread() -> None:
        # レビュー1周目 I-3: **チェックを待ちより先に行う。** 以前は
        # `wait(30)` が先だったため、起動直後 30 秒はスレッド死亡を一切
        # 検出できない盲窓があった (資金保護が止まっていても気付けない)。
        while not stop_event.is_set():
            app.watchdog_heartbeat = time.monotonic()
            try:
                _watchdog_check(app, th, stop_event,
                                dispatch_ceiling_sec=dispatch_ceiling_sec,
                                progress=app.progress,
                                stall_limit_sec=stall_limit_sec,
                                on_stall=_arm_stall_exit)
            except Exception:  # noqa: BLE001 — スレッドを殺さない
                _log.exception("watchdog tick failed")
            stop_event.wait(_WATCHDOG_INTERVAL_SEC)

    run_id = uuid.uuid4().hex
    resumed = _mark_run_started(app, root, run_id)
    # 待ちが例外なく終わったか (例外で抜ける停止は、印を戻さない)
    waited = False
    app.supervisor.start()
    # **起動順に依存しない。** 監視側は `_thread_has_died` (ident で
    # 起動前/死亡後を区別) を使うため、どちらを先に起動しても
    # 「構築済みだが未起動」を死亡と誤判定しない。1 周目で起動順の
    # 入れ替えを試みたが、それでは逆方向のレース (scheduler の初回 tick が
    # 未起動の watchdog を見る) が開くだけだった (レビュー2周目 codex)。
    # 構築を両方先に済ませるのは `scheduler_thread` が参照する `wd` を
    # 束縛しておくため。
    th = threading.Thread(target=scheduler_thread, daemon=True, name="scheduler")
    wd = threading.Thread(target=watchdog_thread, daemon=True, name="watchdog")
    th.start()
    wd.start()
    protecting.set()
    # 送信は最大 10 秒待つので、資金保護を起こした後に出す
    if running.fallback is not None:
        _notify_fallback(app, root, running)
    if resumed is not None:
        _notify_resumed(app, resumed)
    # 資金保護の scheduler と watchdog の後に起こす (worker の起動時補完は資金保護を
    # 待たせない)。起動時回復と schema の初期化は build_app で済んでいる。
    econ_thread: threading.Thread | None = None
    econ_still_busy = False
    measure_thread: threading.Thread | None = None

    try:
        if app.econ_measurer is not None:
            try:
                measure_thread = threading.Thread(
                    target=_run_econ_capacity_measurer, args=(app, stop_event),
                    daemon=True, name="afx-econ-capacity")
                measure_thread.start()
            except Exception:  # noqa: BLE001 — 測れなくてもサービスは続ける
                if measure_thread is not None and measure_thread.ident is None:
                    measure_thread = None
                _log.exception("econ capacity measurer could not start")
        try:
            econ_thread = threading.Thread(
                target=_run_econ_slice_worker, args=(app, stop_event),
                daemon=True, name="afx-econ-slices")
            app.econ_health.attach(econ_thread)
            econ_thread.start()
        except Exception as exc:  # noqa: BLE001 — worker を起こせなくてもサービスは続ける
            started = econ_thread is not None and econ_thread.ident is not None
            _log.exception("econ slice worker could not start")
            if not started:
                econ_thread = None
                app.econ_health.mark_start_failed()
            app.activity.write(Category.SYSTEM, "econ_slice_worker_start_failed",
                               safe_error_text(exc))
        # 起動時回復 (build_app 内) の後に listener を開く。tick の起動は待たせない。
        start_ops_api(app, root)
        _start_model_check(settings_view)
        print(splash_footer(app, daemon=daemon), flush=True)
        if daemon:
            while not stop_event.is_set():
                try:
                    stop_event.wait(1)
                except KeyboardInterrupt:
                    # F2: シグナルハンドラを経ずに KeyboardInterrupt が
                    # 素通りすると graceful shutdown 経路 (finally) を丸ごと
                    # 飛ばして例外がそのまま伝播していた。ここで捕捉して
                    # stop_event を立てるだけにし、後続の finally に処理を
                    # 委ねる。
                    request_stop()
        else:
            from agentic_fx.shell import run_shell
            if run_shell(app.commands, stop_event):
                restart.ordinary_stop()
                requested.set()
            if stop_event.is_set() and app.fatal_reason is not None:
                print("警告: システムスレッドの異常を検出したため停止します。")
            print(STOPPING_NOTICE, flush=True)
        waited = True
    finally:
        # F2: 待機部で想定外の例外 (KeyboardInterrupt 含む) が起きても、
        # shutdown 手順 (stop・join・close・記録) は必ず実行する。ここでは
        # 例外を握りつぶさない (return を置かない) — 記録後、元の例外があれば
        # そのまま再送出される。
        stop_event.set()
        # 操作 API は新規受付を先に止めてから ops の job を収束させる (§5 の停止順序)。
        stop_ops_api(app)
        # **(レビュー 3 周目 codex E3)** supervisor.shutdown() を
        # th.join() より前に呼ぶ — stop_event.set() の時点で既に走って
        # いた scheduler tick は on_trade_mission → supervisor.try_submit
        # まで到達しうる。shutdown() (新規受付停止) が後回しだと、停止
        # 処理の最中に新しい trade+reflection Mission が受理されてしまう。
        # shutdown() 自体はブロックしない (queue 内の未着手ジョブを
        # fail_pending するだけ) ので、位置を早めても th.join() の意味は
        # 変わらない。
        # レビュー1周目 (指揮者所見): `shutdown` → `fail_pending` は
        # `if not future.done()` の直後に `future.set_exception()` を呼ぶ
        # ため、supervisor スレッドが間で完了させると `InvalidStateError`
        # が伝播する。裸で呼ぶと **th.join / app.close / 記録が全て飛ぶ**
        # (資源リーク + 元の例外が置き換わる)。同ファイルの
        # `instance_lock.close()` と同じ扱いに揃える。
        try:
            app.supervisor.shutdown(
                drain_exc=RuntimeError("service shutting down"))
        except Exception:  # noqa: BLE001 — 停止シーケンスは必ず最後まで走らせる
            _log.exception("supervisor.shutdown() failed during shutdown")
        try:
            app.improve_supervisor.shutdown()
        except Exception:  # noqa: BLE001
            _log.exception("improve_supervisor.shutdown() failed during shutdown")
        # scheduler スレッドの終了を確認する。
        # **(レビュー 2 周目 codex D1 — この task が壊した前提の修復)**
        # 旧コメント「tick は core_lock 下で走るため join 完了 = 実行中
        # Mission も完了」はプラン8 Task 15 (五相再構成) でもう成立しない
        # — run 相 (WorkerRunner.run) と commit-pre/commit-post は
        # core_lock を保持しないため、scheduler スレッドは Mission が
        # supervisor スレッドで実行中でも即座に tick を終えて th.join が
        # 成功しうる。実際に Mission (commit-core 含む) を実行しているのは
        # supervisor スレッドなので、以下で supervisor の join も判定に
        # 加える (完全な停止状態機械は Task 19 の担当 — ここでは
        # 「join 完了 = 実行中 Mission も完了」という壊れた不変条件の
        # 最小修復に留める)。
        # 起動時診断の daemon thread を bounded に join する。新規受付を閉じる
        # shutdown() より後に置く (前に置くと待つ間に tick が mission を投入できる)。
        # 通常は 1 秒未満で終わり即座に返る。集合外で自己試験が長引く host でも
        # _SANDBOX_DIAG_JOIN_TIMEOUT_SEC で打ち切る (daemon なので process 終了で片付く)
        diag_thread.join(timeout=_SANDBOX_DIAG_JOIN_TIMEOUT_SEC)
        isolation_thread.join(timeout=_SANDBOX_DIAG_JOIN_TIMEOUT_SEC)
        th.join(timeout=_SCHEDULER_JOIN_TIMEOUT_SEC)
        # tick の外 (通知の回収など) で固まっていても、接続は閉じない
        scheduler_still_busy = th.is_alive()
        # 停止時の supervisor の join の上限は、`_default_dispatch_ceiling_sec`
        # (trade 1 回 + reflection 最大 3 件の連鎖を含む) から導出し、
        # watchdog の dispatch ceiling と **同じローカル変数を共有する**。join budget がそれより小さいと
        # main が先に join を諦め、watchdog の `busy_since` 軸が構造的に
        # 到達不能になり `fatal_reason` がその経路で永久にラッチしない。
        supervisor_join_timeout_sec = dispatch_ceiling_sec
        # 検収 B5 (2026-08-22): プラン 9.8-7 の指定位置 (`th.join(timeout=30)`
        # と `app.supervisor.join(...)` の間) へ戻す。
        app.improve_supervisor.join(timeout=supervisor_join_timeout_sec)
        app.supervisor.join(timeout=supervisor_join_timeout_sec)
        supervisor_still_busy = app.supervisor.is_alive()
        improve_still_busy = app.improve_supervisor.is_alive()
        # 日次 report の thread。scheduler thread が止まった後は新しく積まれない
        join_report = getattr(app.scheduler, "join_daily_report", None)
        report_still_busy = (join_report is not None
                             and not join_report(timeout=supervisor_join_timeout_sec))
        weekly_tick = getattr(app, "weekly_review_tick", None)
        if weekly_tick is not None and not weekly_tick.join(
                timeout=_ECON_WORKER_JOIN_TIMEOUT_SEC):
            # 週次の thread は DB に書ける。日次 report の thread と同じく、残っている間は
            # 使う資源を閉じない (保存は 1 transaction で、process 終了時の書きかけは残らない)。
            _log.warning("weekly review thread did not stop within %.0fs",
                         _ECON_WORKER_JOIN_TIMEOUT_SEC)
            report_still_busy = True
        promote_tick = getattr(app, "history_promote_tick", None)
        if promote_tick is not None and not promote_tick.join(
                timeout=_ECON_WORKER_JOIN_TIMEOUT_SEC):
            # 履歴へ写す thread も DB に書ける。残っている間は使う資源を閉じない。
            _log.warning("history promote thread did not stop within %.0fs",
                         _ECON_WORKER_JOIN_TIMEOUT_SEC)
            report_still_busy = True
        reference_tick = getattr(app, "history_reference_tick", None)
        if reference_tick is not None and not reference_tick.join(
                timeout=_ECON_WORKER_JOIN_TIMEOUT_SEC):
            # 参照銘柄の履歴を取る thread も DB に書ける。残っている間は使う資源を閉じない。
            _log.warning("history reference thread did not stop within %.0fs",
                         _ECON_WORKER_JOIN_TIMEOUT_SEC)
            report_still_busy = True
        market_map_tick = getattr(app, "market_map_tick", None)
        if market_map_tick is not None and not market_map_tick.join(
                timeout=_ECON_WORKER_JOIN_TIMEOUT_SEC):
            # 見取り図の取得の thread も DB に書ける。残っている間は使う資源を閉じない。
            _log.warning("market map fetch thread did not stop within %.0fs",
                         _ECON_WORKER_JOIN_TIMEOUT_SEC)
            report_still_busy = True
        # ニュースと経済指標の取得。待ちの上限は 2 つの合計
        fetch_deadline = time.monotonic() + _FETCH_JOIN_TIMEOUT_SEC
        fetch_still_busy = False
        for fetch in getattr(app, "fetches", ()):
            if not fetch.join(timeout=max(0.0, fetch_deadline - time.monotonic())):
                _log.warning("%s fetch thread did not stop within %.0fs",
                             fetch.kind, _FETCH_JOIN_TIMEOUT_SEC)
                fetch_still_busy = True
        # conn_core を使う thread が残っていれば触らない
        if not (scheduler_still_busy or supervisor_still_busy or improve_still_busy):
            _receive_econ_on_stop(app)
        # F3 (fix round 1): watchdog の join を service_stopped 記録より前に
        # 行う。notifier は最大 10 秒ブロックしうるため、記録を先にすると
        # 「graceful」記録の後に watchdog がまだ activity へ書き込める窓が
        # 生じる。判定権威は th.join(30) + supervisor.join(...) — wd は
        # ここで待つだけで graceful/timeout の判定には関与しない。
        wd.join(timeout=15)
        if econ_thread is not None:
            econ_thread.join(timeout=_ECON_WORKER_JOIN_TIMEOUT_SEC)
            econ_still_busy = econ_thread.is_alive()
        if measure_thread is not None:
            # 測定 thread は自分の読取接続だけを持ち自分で閉じる。止まらなくても
            # worker の接続・単一起動 lock は閉じてよく、終了コードにも数えない。
            measure_thread.join(timeout=_ECON_WORKER_JOIN_TIMEOUT_SEC)
            if measure_thread.is_alive():
                _log.warning("econ capacity measurer did not stop within %.0fs",
                             _ECON_WORKER_JOIN_TIMEOUT_SEC)
        # タイムアウトでも runner.close() は呼ぶ — 子プロセス/接続の leak は
        # 停止の目的に反する
        # (以前は join 成功時のみ close していた「上書き 7」の判断を、
        # leak 防止を優先する形に変更する)。close 自体の失敗で shutdown
        # シーケンスを止めない。
        # 終了コードと印は instance lock を放す前に決める。放した後は次の起動が印を書く。
        exit_code = _exit_code(app, th.is_alive(), app.supervisor.is_alive(),
                               app.improve_supervisor.is_alive(), report_still_busy,
                               econ_still_busy, fetch_still_busy)
        # 利用者か設定の反映が止めて致命的エラーが無ければ、待ちの時間切れは異常終了と知らせない
        if waited and (exit_code == 0
                       or ((requested.is_set() or restart.claimed)
                           and app.fatal_reason is None)):
            _mark_run_clean(app, root, run_id)
        skipped = app.close(busy_resources=_busy_resources_after_join(
            scheduler_still_busy, supervisor_still_busy,
            improve_still_busy, report_still_busy, econ_still_busy, fetch_still_busy))
        try:
            reap_orphans()
        except Exception:
            _log.exception("plugin orphan reap failed during shutdown")
        if skipped:
            app.activity.write(Category.SYSTEM, "close_skipped_resources",
                               f"{skipped} (join timeout — used-in-flight)")
        if (th.is_alive() or app.supervisor.is_alive()
                or app.improve_supervisor.is_alive() or report_still_busy
                or econ_still_busy or fetch_still_busy):
            app.activity.write(Category.SYSTEM, "service_stopped",
                               "shutdown_timeout (Mission 継続中の可能性)")
        else:
            app.activity.write(Category.SYSTEM, "service_stopped", "graceful")

    if exit_code:
        print("警告: 停止タイムアウト。実行中の処理が残っている可能性があります。")
        return 1
    print("停止しました。")
    return unit_admission.EXIT_SETTINGS_RESTART if restart.claimed else 0
