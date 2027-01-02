"""HTTP adapter と対話シェルが共有する ops の入口 (シェルが呼べるのは ``SHELL_SCOPES`` の操作だけ)。

このクラスは listener・鍵・socket を所有しない。listener は認証後にここへ
principal と request deadline (monotonic) を渡し、返値を JSON 応答へ、
:class:`OpsError` を固定 code の失敗応答へ変換する。

配線 (service 側の担当) の入口:

- 構築: ``OpsService(ops_conn, decide_conn=..., wall_clock=..., ...)``。ops 用と
  決定用に別の SQLite 接続を渡す (省略時は ops 接続と同じ DB file を別接続で開く)。
- 起動: plugin 切替 journal の reconcile (reconcile → sweep → expire) を済ませた
  後、listener を開く前に :meth:`recover_after_journal` を呼ぶ。policy file を
  canonical record に揃えるなら続けて :meth:`regenerate_policy` を呼ぶ。
- 対話シェル: ``Commands.use_ops_service(ops)`` で同じレーンを使わせる (決定と保護の回復は含まない)。
- 周期: 30 秒ごとに :meth:`flush_rejections` を呼ぶ (認証失敗等の集約 flush)。
- 停止: listener を閉じた後に :meth:`shutdown` を呼ぶ。
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import functools
import json
import logging
import math
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Callable


from agentic_fx.core.app_state_health import (
    MISSING, OK as APP_STATE_OK, UNOBSERVED, UNREADABLE, classify_state_failure)
from agentic_fx.core import improve_repeat as ir
from agentic_fx.core import improve_choice
from agentic_fx.core import market_hours
from agentic_fx.backtest.timeframes import TF_MINUTES
from agentic_fx.core.display_time import resolve_zone
from agentic_fx.core.market_map_fetch import eligible as market_map_eligible
from agentic_fx.core.improve_gate import DirectiveGate
from agentic_fx.loops.econ_signal_report import (ABANDON_REASONS, KNOWN_MISSION_TERMINALS,
                                                  OTHER_KIND)
from agentic_fx.plugin import base_identity, deploy_ops, history_reasons, switch
from agentic_fx.store import improve_directives, supervise_requests
from agentic_fx.store import plugin_deploy_ops as deploy_store
from agentic_fx.store import signal_decisions as _sig_dec
from agentic_fx.store import signal_forward as _sig_forward
from agentic_fx.store import signal_shadow as _sig_shadow
from agentic_fx.policy_projection import (POLICY_TEXT_LIMIT, MigrationRecordUnknown, insert_policy,
                                          inspect_policy_file, reconcile_policy_file,
                                          regenerate_policy_file, unmanaged_policy_lines)

from . import base_view, evaluated_until_view, redactor
from . import approval_warnings, excess_view, past_verdict_view
from agentic_fx import overlap_view
from . import change_requests, settings_requests
from .change_requests import has_secret as _has_secret
from . import decision_notices
from . import datafeed_notices as notice_sweep
from . import order_uncertainty_notices
from .activity import SuppressedActivity
from .audit import AcceptedRequest, AuditStore, IdempotencyReplay
from .contracts import (ACTOR_PRINCIPALS, IMPROVE_RUNS_DEFAULT_LIMIT,
                        IMPROVE_RUNS_MAX_LIMIT, PRINCIPAL_SCOPES, Caller, ErrorCode, OpsError,
                        Principal, Scope, ShellCaller, assert_authorized,
                        validate_asserted_actor)
from . import events as events_mod
from .events import EventSchemaError, EventStore
from . import market_map_view, paper_dd_view, performance_view, supervise_view
from .jobs import Job, JobRegistry, JobState, new_job_id
from .tail import activity_filter, tail_lines

_log = logging.getLogger(__name__)

#: 引数が渡されなかったことの印 (None は「渡された null」として断る)。
_UNSET = object()


@dataclass(frozen=True, slots=True)
class OpsLimits:
    """待機と job の上限。V-4 の実測で確定した既定値。"""
    request_deadline_seconds: float = 5.0
    ops_lock_wait_seconds: float = 10.0
    decision_deadline_seconds: float = 35.0
    plugin_lock_wait_seconds: float = 30.0
    ask_deadline_seconds: float = 900.0
    improve_start_deadline_seconds: float = 35.0
    shutdown_join_seconds: float = 5.0
    # 副作用の後に終端を書く待ち。要求 deadline が尽きていても終端を落とさないための独立の予算。
    terminal_write_seconds: float = 2.0
    poll_interval_seconds: float = 0.01
    max_connections: int = 4  # API が同時に受ける接続の数


@dataclass(frozen=True, slots=True)
class Endpoint:
    code: str
    route: str
    scope: Scope
    mutating: bool
    idempotent: bool = False


class PolicyProjectionUnknown(RuntimeError):
    """A committed policy mutation may not have reached its file projection."""


class GuardLaneReentry(RuntimeError):
    """ops lane を持つ thread が、もう一度 lane を取ろうとした。待たずに即時に拒否する。"""

    code = "guard_lane_reentry"

    def __init__(self) -> None:
        super().__init__(self.code)


class GuardLaneNotHeld(RuntimeError):
    """lane を持たずに lane 専用の処理を呼んだ。"""

    code = "guard_lane_not_held"

    def __init__(self) -> None:
        super().__init__(self.code)


class _GuardNoticeFailed(RuntimeError):
    """event の保存に失敗した (固定語だけ。例外文は残さない)。"""


@dataclass(slots=True)
class _NoticeRun:
    """1 操作の通知専用の失敗記録。失敗は操作の結果へ伝えず、最後に 1 行だけ残す。"""
    failed: bool = False


_KILL_SWITCH_STATES = ("latched", "released")
_backfill_skip_lock = threading.Lock()
_backfill_skip_logged = False


def _parse_utc(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return _aware(parsed).astimezone(timezone.utc)


def plan_kill_switch_notice(conn, state) -> tuple[str | None, int | None, bool]:
    """現世代の kill switch event の照合。

    返り値は (今出すべき state か None, 世代, released だけがあり latched が無い閉じた世代か)。
    照合は code / ref / guard_kind / generation の一致と ``event.ts >= latched_at`` (UTC) による。"""
    generation = state.kill_switch_generation
    floor = _parse_utc(state.kill_switch_latched_at)
    if type(generation) is not int or generation <= 0 or not state.kill_switch_latched_at:
        return None, None, False
    if floor is None:
        raise ValueError("kill_switch_latched_at is not a timestamp")
    from agentic_fx.ops.events import kill_switch_event_states
    present = set()
    for ts, event_state in kill_switch_event_states(conn, generation):
        stamp = _parse_utc(ts)
        if stamp is not None and stamp >= floor and event_state in _KILL_SWITCH_STATES:
            present.add(event_state)
    if "released" in present:
        return None, generation, "latched" not in present
    if state.kill_switch_latched:
        return (None if "latched" in present else "latched"), generation, False
    return ("released" if "latched" in present else None), generation, False


ENDPOINTS: dict[str, Endpoint] = {e.code: e for e in (
    Endpoint("status", "GET /v1/status", Scope.STATUS_READ, False),
    Endpoint("log", "GET /v1/log", Scope.LOGS_READ, False),
    Endpoint("activity", "GET /v1/activity", Scope.LOGS_READ, False),
    Endpoint("approval_detail", "GET /v1/approvals/{id}", Scope.APPROVALS_DETAIL, False),
    Endpoint("approval_change", "GET /v1/approvals/{id}/change", Scope.APPROVALS_DETAIL, False),
    Endpoint("approval_list", "GET /v1/approvals", Scope.APPROVALS_LIST, False),
    Endpoint("plugin_list", "GET /v1/plugins", Scope.APPROVALS_LIST, False),
    Endpoint("plugin_detail", "GET /v1/plugins/{name}", Scope.APPROVALS_DETAIL, False),
    Endpoint("improve_run", "GET /v1/improve/runs/{id}", Scope.APPROVALS_DETAIL, False),
    Endpoint("improve_runs", "GET /v1/improve/runs", Scope.APPROVALS_LIST, False),
    Endpoint("reflection_status", "GET /v1/reflections/{order_id}", Scope.STATUS_READ, False),
    Endpoint("performance", "GET /v1/performance", Scope.STATUS_READ, False),
    Endpoint("whoami", "GET /v1/whoami", Scope.STATUS_READ, False),
    Endpoint("job_get", "GET /v1/jobs/{id}", Scope.JOBS_OWN, False),
    Endpoint("events", "GET /v1/events", Scope.EVENTS_READ, False),
    Endpoint("ask", "POST /v1/asks", Scope.OPERATE, True, idempotent=True),
    Endpoint("approve", "POST /v1/approvals/{id}/approve", Scope.DECIDE, True),
    Endpoint("reject", "POST /v1/approvals/{id}/reject", Scope.DECIDE, True),
    Endpoint("retry", "POST /v1/approvals/{id}/retry", Scope.DECIDE, True),
    Endpoint("killswitch_reset", "POST /v1/killswitch/reset", Scope.LOCAL_GUARD, True),
    Endpoint("reflection_retry", "POST /v1/reflections/{order_id}/retry", Scope.OPERATE, True,
             idempotent=True),
    Endpoint("improve", "POST /v1/improve/runs", Scope.IMPROVE_RUN, True, idempotent=True),
    Endpoint("backlog_add", "POST /v1/backlog", Scope.OPERATE, True, idempotent=True),
    Endpoint("backlog_list", "GET /v1/backlog", Scope.GUIDANCE_READ, False),
    Endpoint("backlog_reject", "POST /v1/backlog/{id}/reject", Scope.OPERATE, True),
    Endpoint("backlog_reopen", "POST /v1/backlog/{id}/reopen", Scope.OPERATE, True),
    Endpoint("backlog_note", "POST /v1/backlog/{id}/note", Scope.OPERATE, True),
    Endpoint("policy", "POST /v1/policy", Scope.OPERATE, True, idempotent=True),
    Endpoint("policy_show", "GET /v1/policy", Scope.GUIDANCE_READ, False),
    Endpoint("policy_remove", "POST /v1/policy/{id}/remove", Scope.OPERATE, True,
             idempotent=True),
    Endpoint("policy_reconcile", "POST /v1/policy/reconcile", Scope.OPERATE, True,
             idempotent=True),
    Endpoint("job_cancel", "POST /v1/jobs/{id}/cancel", Scope.JOBS_OWN, True),
    Endpoint("supervise_health", "GET /v1/supervise/health", Scope.SUPERVISE_READ, False),
    Endpoint("supervise_positions", "GET /v1/supervise/positions", Scope.SUPERVISE_READ, False),
    Endpoint("supervise_strategies", "GET /v1/supervise/strategies", Scope.SUPERVISE_READ, False),
    Endpoint("supervise_improve", "GET /v1/supervise/improve", Scope.SUPERVISE_READ, False),
    Endpoint("supervise_improve_write", "POST /v1/supervise/improve", Scope.SUPERVISE_IMPROVE,
             True, idempotent=True),
    Endpoint("supervise_config", "GET /v1/supervise/config", Scope.SUPERVISE_READ, False),
    Endpoint("supervise_market", "GET /v1/supervise/market", Scope.SUPERVISE_READ, False),
    Endpoint("request_list", "GET /v1/supervise/requests", Scope.SUPERVISE_READ, False),
    # 決める経路 (bot を含む) が材料を読めるよう、承認の詳細と同じ権限にする
    Endpoint("request_get", "GET /v1/supervise/requests/{id}", Scope.APPROVALS_DETAIL, False),
    Endpoint("request_create", "POST /v1/supervise/requests", Scope.SUPERVISE_REQUEST,
             True, idempotent=True),
    Endpoint("request_withdraw", "POST /v1/supervise/requests/{id}/withdraw",
             Scope.SUPERVISE_REQUEST, True, idempotent=True),
    Endpoint("request_decide", "POST /v1/requests/{id}/decide", Scope.DECIDE, True),
    Endpoint("supervise_task", "POST /v1/supervise/tasks", Scope.SUPERVISE_REQUEST, True,
             idempotent=True),
)}

# 撤去した route。過去の監査行の endpoint を code に解決するためだけに持ち、
# 認可・route・dispatch には使わない。
RETIRED_ROUTE_CODES: dict[str, str] = {
    "GET /v1/killswitch/rebase-preview": "killswitch_rebase_preview",
    "POST /v1/killswitch/rebase": "killswitch_rebase",
    "POST /v1/killswitch/reconcile": "killswitch_reconcile",
}

POLICY_SHOW_LIMIT = 200
# 監理の読取を同時に受ける数の上限。API の接続の枠が少なければさらに絞り、他の要求の枠を残す。
SUPERVISE_CONCURRENCY = 2

_DECISION_KINDS = ("approve", "reject", "retry")
_REQUEST_DECISIONS = ("approve", "reject")
# 依頼の決定の経路。端末の鍵には経路の語が無い
_DECIDED_VIA = {Principal.OPS_BOT: "discord", Principal.SUPERVISOR: "mcp"}
# 確認なしで行う作業の、24 時間の件数の上限
TASK_LIMITS = {"backlog": 20, "reevaluate": 3, "news_check": 10}
# 一覧に出す、ニュース源の取得の確認の件数
_NEWS_CHECKS_SHOWN = 3
_FETCH_CODES = ("private_address", "fetch_failed")
_HTTP_REASON = re.compile(r"HTTP [0-9]{3}")
_BACKLOG_IDEA_LIMIT = 2000
_BACKLOG_TRANSITIONS = {
    "reject": (("open", "observation"), "rejected", "human_rejected"),
    "note": (("open", "observation"), "note", "human_noted"),
    "reopen": (("done", "rejected"), "open", "reopened"),
}
_DEPLOYED = frozenset({"deployed", "deployed_after_rollback", "invalidated",
                       "reevaluation_confirmed", "rejected"})
_REEVALUATION_OUTCOMES = frozenset({"reevaluation_confirmed", "rejected"})
_BACKLOG_TEXT_LIMIT = 4096
_BACKLOG_TRUNCATION = "…[truncated]"


def _precut(value: object) -> tuple[object, bool]:
    """Cut an oversized string to the redactor's input bound on a character boundary,
    backing up to the last whitespace so a token is never split. Without any
    whitespace nothing of the text is kept."""
    if type(value) is not str:
        return value, False
    raw = value.encode("utf-8", "surrogatepass")
    if len(raw) <= redactor.MAX_REDACT_VALUE_BYTES:
        return value, False
    kept = raw[:redactor.MAX_REDACT_VALUE_BYTES].decode("utf-8", "ignore")
    for index in range(len(kept) - 1, -1, -1):
        if _is_token_boundary(kept[index]):
            return kept[:index], True
    # 区切りが無いと最後の token が途中で切れているかを判別できないので、本文は見せない。
    return "", True


def _is_token_boundary(ch: str) -> bool:
    """redactor の正規化後も残る空白だけを token の区切りとみなす。redactor が除く制御文字
    (CR、VT、FF、情報分離子など) は token の中を繋ぐので区切りではない。"""
    return ch.isspace() and redactor.strip_controls(ch) == ch


def _backlog_text(value: object) -> tuple[str | None, bool]:
    """Redact and bound user guidance before it crosses the API boundary."""
    return _bounded_text(value, redactor.redact_value)


def _policy_text(value: object) -> tuple[str | None, bool]:
    """方針の本文。書き直しに使えるよう、伏せる部分が無ければ元の字のまま返す。"""
    return _bounded_text(value, redactor.written_form)


def _bounded_text(value: object, redact: Callable) -> tuple[str | None, bool]:
    if value is None:
        return None, False
    value, precut = _precut(value)
    text = redact(value)
    text = " ".join(text.split())
    encoded = text.encode("utf-8")
    if len(encoded) <= _BACKLOG_TEXT_LIMIT and not precut:
        return text, False
    suffix = _BACKLOG_TRUNCATION.encode("utf-8")
    kept = encoded[:_BACKLOG_TEXT_LIMIT - len(suffix)].decode("utf-8", "ignore")
    return kept + _BACKLOG_TRUNCATION, True


def _is_busy(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    text = str(exc).lower()
    return "locked" in text or "busy" in text


_BUSY_ATTEMPT_MS = 50
# 終端の監査行を書けなかった job の固定 code。
AUDIT_WRITE_FAILED = "audit_write_failed"


class _PatientConnection:
    """SQLite busy の待ちを短い試行に刻み、試行の合間に停止合図と期限を見る接続。

    ``PRAGMA busy_timeout`` は一回の blocking 待機で停止合図を観測できないため、
    各試行を 50 ms に抑えて反復する (§5)。期限はレーンが thread ごとに設定し、
    レーン外の利用は呼び出しごとに既定の要求期限を使う。
    """

    def __init__(self, conn: sqlite3.Connection, *, stop_event: threading.Event,
                 monotonic: Callable[[], float], default_wait: float,
                 poll_interval: float) -> None:
        self._raw = conn
        self._stop_event = stop_event
        self._monotonic = monotonic
        self._default_wait = default_wait
        self._poll_interval = poll_interval
        self._local = threading.local()
        conn.execute(f"PRAGMA busy_timeout={_BUSY_ATTEMPT_MS}")

    @property
    def raw(self) -> sqlite3.Connection:
        return self._raw

    def __getattr__(self, name: str):
        return getattr(self._raw, name)

    def __enter__(self):
        self._raw.__enter__()
        return self

    def __exit__(self, *exc_info):
        return self._raw.__exit__(*exc_info)

    @contextlib.contextmanager
    def waiting_until(self, deadline: float):
        previous = getattr(self._local, "deadline", None)
        self._local.deadline = deadline
        try:
            yield
        finally:
            self._local.deadline = previous

    def _retry(self, operation: Callable[[], object]):
        deadline = getattr(self._local, "deadline", None)
        if deadline is None:
            deadline = self._monotonic() + self._default_wait
        while True:
            try:
                return operation()
            except sqlite3.OperationalError as exc:
                if not _is_busy(exc):
                    raise
                if self._stop_event.is_set():
                    # 途中の transaction を残さない。停止は副作用なしの終端として返す。
                    with contextlib.suppress(Exception):
                        self._raw.rollback()
                    raise OpsError(ErrorCode.UNAVAILABLE) from None
                remaining = deadline - self._monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(self._poll_interval, remaining))

    def execute(self, sql: str, parameters=()):
        return self._retry(lambda: self._raw.execute(sql, parameters))

    def executemany(self, sql: str, parameters):
        rows = list(parameters)
        return self._retry(lambda: self._raw.executemany(sql, rows))

    def commit(self) -> None:
        self._retry(self._raw.commit)


IMPROVE_OUTBOX_WINDOW = timedelta(days=7)


_ECON_WORKER_STATES = frozenset({"alive", "stopped", "start_failed", "not_started", "unknown"})
_ECON_LEVELS = frozenset({"ok", "warn", "full"})
_ECON_MEASURE_OUTCOMES = frozenset({"ok", "aborted", "failed"})
_ECON_CAPACITY_INTS = ("signal_daily", "signal_producer", "signal_override", "rows",
                       "row_capacity", "slice_bytes", "used_bytes", "byte_capacity",
                       "base_bytes", "bytes_per_row", "db_bytes", "wal_bytes", "free_bytes")
_ECON_REJECT_CODES = frozenset({*_sig_dec.LLM_REJECT_CODES, _sig_dec.SYSTEM_REJECT_CODE})
_ECON_SHADOW_WORDS = {
    "decision": frozenset({_sig_dec.DECISION_ACCEPT, _sig_dec.DECISION_REJECT}),
    "actor": frozenset({_sig_dec.ACTOR_LLM, _sig_dec.ACTOR_SYSTEM}),
    "reject_code": _ECON_REJECT_CODES,
    "state": frozenset(_sig_shadow.STATES),
    "result_code": frozenset({*_sig_shadow.NUMERIC_RESULTS, _sig_shadow.RESULT_DATA_INSUFFICIENT,
                              _sig_shadow.RESULT_NO_FILL}),
}
_ECON_DECISION_KINDS = frozenset({
    _sig_dec.DECISION_ACCEPT,
    *(f"{_sig_dec.DECISION_REJECT}:{_sig_dec.ACTOR_LLM}:{code}"
      for code in _sig_dec.LLM_REJECT_CODES),
    f"{_sig_dec.DECISION_REJECT}:{_sig_dec.ACTOR_SYSTEM}:{_sig_dec.SYSTEM_REJECT_CODE}"})


def _econ_int(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _econ_known(value: object, allowed: frozenset) -> str | None:
    return value if type(value) is str and value in allowed else None


def _econ_time(value: object) -> str | None:
    if type(value) is not str or len(value) > 40:
        return None
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return None
    return value


def _econ_counts(value: object, keys: tuple[str, ...]) -> dict | None:
    if type(value) is not dict:
        return None
    return {key: _econ_int(value.get(key)) for key in keys}


def _econ_abandoned(raw: object) -> dict | None:
    if type(raw) is not dict:
        return None
    cleanup = raw.get("cleanup") if type(raw.get("cleanup")) is dict else {}
    return {"total": _econ_counts(raw.get("total"), ABANDON_REASONS),
            "latest_day": _econ_counts(raw.get("latest_day"), ABANDON_REASONS),
            "latest_day_start": _econ_time(raw.get("latest_day_start")),
            "cleanup": {"total": _econ_int(cleanup.get("total")),
                        "latest_day": _econ_int(cleanup.get("latest_day"))},
            "legacy_unknown_total": _econ_int(raw.get("legacy_unknown_total"))}


def _econ_decisions(raw: object) -> dict | None:
    if type(raw) is not dict or type(raw.get("by_kind")) is not dict:
        return None
    by_kind: dict[str, int] = {}
    other = 0
    for key, value in raw["by_kind"].items():
        count = _econ_int(value)
        if count is None:
            continue
        if type(key) is str and key in _ECON_DECISION_KINDS:
            by_kind[key] = count
        else:
            other += count
    if other:
        by_kind[OTHER_KIND] = other
    return {"total": _econ_int(raw.get("total")), "by_kind": by_kind}


_ECON_SHADOW_MAX = 64


def _econ_shadow_omitted(raw: object) -> int | None:
    """投影で表に載せなかった組の数 (上限を超えた分と、形の崩れた行)。"""
    if type(raw) is not list:
        return None
    shown = _econ_shadow(raw)
    return len(raw) - len(shown or [])


def _econ_reasons(raw: object) -> dict | None:
    """データ不足の理由の内訳。知らない語は通さず、その他にまとめる。"""
    if type(raw) is not dict:
        return None
    out: dict[str, int] = {}
    for key, value in raw.items():
        count = _econ_int(value)
        if count is None:
            continue
        word = _econ_known(key, frozenset(_sig_forward.DATA_REASON_KEYS)) or _sig_forward.REASON_OTHER
        out[word] = out.get(word, 0) + count
    return out


def _econ_shadow(raw: object) -> list | None:
    if type(raw) is not list:
        return None
    rows = []
    for row in raw[:_ECON_SHADOW_MAX]:
        if type(row) is not dict:
            continue
        item = {key: _econ_known(row.get(key), allowed)
                for key, allowed in _ECON_SHADOW_WORDS.items()}
        item["n"] = _econ_int(row.get("n"))
        if "legacy_rule_count" in row:
            item["legacy_rule_count"] = _econ_int(row["legacy_rule_count"])
        reasons = _econ_reasons(row.get("insufficient_reasons"))
        if reasons:
            item["insufficient_reasons"] = reasons
        avg = row.get("avg_pnl_pips")
        item["avg_pnl_pips"] = avg if type(avg) in (int, float) and math.isfinite(avg) else None
        rows.append(item)
    return rows


_ECON_REACTION_MAX = 600
_ECON_REACTION_WINDOWS = (15, 60, 240)
_ECON_REACTION_KINDS = ("importance", "name")
_ECON_REACTION_COUNTS = ("n", "unique_ts_n", "unresolvable_n")
_ECON_REACTION_NUMBERS = ("range_median", "range_p75", "abs_median", "abs_p75",
                          "net_median", "net_p75", "close_change_median")
_ECON_REACTION_KEY_MAX = 80


def _econ_number(value: object) -> float | int | None:
    if type(value) in (int, float) and math.isfinite(value):
        return value
    return None


def _econ_reaction_row(row: object) -> dict | None:
    if type(row) is not dict:
        return None
    currency, kind, key = row.get("currency"), row.get("kind"), row.get("key")
    if (type(currency) is not str or len(currency) != 3 or not currency.isascii()
            or not currency.isupper() or not currency.isalpha()):
        return None
    if kind not in _ECON_REACTION_KINDS or row.get("window_min") not in _ECON_REACTION_WINDOWS:
        return None
    if (type(key) is not str or not 0 < len(key) <= _ECON_REACTION_KEY_MAX
            or not key.isprintable()):
        return None
    out = {"currency": currency, "kind": kind, "key": key,
           "window_min": row["window_min"]}
    for field in _ECON_REACTION_COUNTS:
        count = _econ_int(row.get(field))
        if count is None:
            return None
        out[field] = count
    for field in _ECON_REACTION_NUMBERS:
        out[field] = _econ_number(row.get(field))
    return out


def _econ_reaction(raw: object) -> dict | None:
    """反応統計の許可投影。件数と数値と短い束の名前だけを通し、行数に上限を置く。"""
    if type(raw) is not dict or type(raw.get("bundles")) is not list:
        return None
    rows = []
    for item in raw["bundles"]:
        row = _econ_reaction_row(item)
        if row is not None:
            rows.append(row)
    shown = rows[:_ECON_REACTION_MAX]
    return {"floor": _econ_int(raw.get("floor")), "bundles": shown,
            "bundles_omitted": len(raw["bundles"]) - len(shown),
            "backlog": _econ_counts(raw.get("backlog"),
                                    ("sets_without_values", "events_without_currency_key"))}


def _econ_capacity(raw: object) -> dict | None:
    if type(raw) is not dict:
        return None
    out = {key: _econ_int(raw.get(key)) for key in _ECON_CAPACITY_INTS}
    for key in ("row_level", "byte_level", "level"):
        out[key] = _econ_known(raw.get(key), _ECON_LEVELS)
    below = raw.get("capacity_override_below_producer")
    out["capacity_override_below_producer"] = below if type(below) is bool else None
    out["slice_bytes_measured_at"] = _econ_time(raw.get("slice_bytes_measured_at"))
    stale = raw.get("slice_bytes_stale")
    out["slice_bytes_stale"] = stale if type(stale) is bool else None
    out["measure_outcome"] = _econ_known(raw.get("measure_outcome"), _ECON_MEASURE_OUTCOMES)
    elapsed = raw.get("measure_elapsed_sec")
    out["measure_elapsed_sec"] = (
        round(float(elapsed), 1)
        if type(elapsed) in (int, float) and math.isfinite(elapsed) and elapsed >= 0
        else None)
    return out


def _econ_section(project: Callable[[], object]) -> object:
    """節ごとに例外を隔離する。壊れた節は None にして他の節を残す。"""
    try:
        return project()
    except Exception:
        return None


def econ_signal_view(raw: object) -> dict | None:
    """status に載せる econ_signal の許可投影。数値・固定語・短い識別子だけを通す。"""
    if type(raw) is not dict:
        return None
    state = raw.get("slice_worker")
    return {
        "slice_worker": _econ_section(lambda: _econ_known(state, _ECON_WORKER_STATES))
        or "unknown",
        "decisions": _econ_section(lambda: _econ_decisions(raw.get("decisions"))),
        "abandoned": _econ_section(lambda: _econ_abandoned(raw.get("abandoned"))),
        "missions_latest_day": _econ_section(lambda: _econ_counts(
            raw.get("missions_latest_day"), (*KNOWN_MISSION_TERMINALS, "running", "other"))),
        "shadow": _econ_section(lambda: _econ_shadow(raw.get("shadow"))),
        "shadow_omitted": _econ_section(lambda: _econ_shadow_omitted(raw.get("shadow"))),
        "slice_capacity": _econ_section(lambda: _econ_capacity(raw.get("slice_capacity"))),
    } | ({"reaction": _econ_section(lambda: _econ_reaction(raw.get("reaction")))}
         if "reaction" in raw else {})


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return _aware(datetime.fromisoformat(value))
    except ValueError:
        return None


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _elapsed_sec(started_at: object, notice) -> int | None:
    """snapshot の作成時刻 - mission の開始時刻 (整数秒、0.5 秒は切り上げ)。

    マイクロ秒の整数で計算し float を使わない。再起動回収の終端 (停止していた
    時間を含む)、時刻が読めない、終了が開始より前のときは None。"""
    if notice is None or (notice["result_code"], notice["reason_code"]) == (
            "failed", "interrupted"):
        return None
    start, end = _parse_time(started_at), _parse_time(notice["created_at"])
    if start is None or end is None:
        return None
    delta = end - start
    micros = (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
    return None if micros < 0 else (micros + 500_000) // 1_000_000


def _notice_text(value: object) -> str | None:
    """観察文を 1 行に畳む。制御文字・改行は空白へ、空なら空文字。"""
    if not isinstance(value, str):
        return None
    from agentic_fx.improve_notice_codes import OBSERVATION_TEXT_MAX
    from agentic_fx.loops.approval_facts import display_text
    shown = display_text(value, OBSERVATION_TEXT_MAX)
    if shown == "-" and not any(ch.isprintable() and not ch.isspace() for ch in value):
        return ""
    return shown


def _approval_of(notice, row) -> dict | None:
    if notice is None or notice["approval_id"] is None or row is None:
        return None
    from agentic_fx.loops.approval_facts import display_text
    try:
        payload = json.loads(row["payload_json"])
    except (TypeError, ValueError, RecursionError):
        payload = None
    name = payload.get("name") if isinstance(payload, dict) else None
    from . import safe_open
    plugin = (display_text(name) if isinstance(name, str)
              and safe_open.NAME_RE.fullmatch(name) else None)
    kind = row["kind"]
    return {"id": row["id"],
            "plugin": plugin,
            "kind": display_text(kind) if isinstance(kind, str) and kind.strip() else None}


_COMPARISON_NOTICE_KEYS = ("pf", "avg_r", "trades", "evaluable")


def _comparison_of(notice, row) -> dict | None:
    """提出通知に添える holdout の 4 項目。上回った (improved) ときだけ作り、
    それ以外と旧 payload は None。in_sample と他の指標は載せない。"""
    if notice is None or row is None:
        return None
    try:
        payload = json.loads(row["payload_json"])
    except (TypeError, ValueError, RecursionError):
        return None
    baseline = payload.get("baseline") if isinstance(payload, dict) else None
    comparison = baseline.get("comparison") if isinstance(baseline, dict) else None
    if not isinstance(comparison, dict) or comparison.get("verdict") != "improved":
        return None
    stages = comparison.get("stages")
    holdout = stages.get("holdout") if isinstance(stages, dict) else None
    if not isinstance(holdout, dict) or not holdout:
        return None
    pairs = {}
    for pair, entry in holdout.items():
        if not isinstance(pair, str) or not isinstance(entry, dict):
            return None
        shown = {}
        for side in ("candidate", "deployed"):
            metrics = entry.get(side)
            if not isinstance(metrics, dict):
                return None
            if not _comparison_metrics_valid(metrics):
                _log.warning("improve comparison metrics malformed; comparison omitted")
                return None
            shown[side] = {key: metrics.get(key) for key in _COMPARISON_NOTICE_KEYS}
        pairs[pair] = shown
    return {"holdout": pairs}


def _is_number_or_none(value: object) -> bool:
    return value is None or (type(value) in (int, float) and math.isfinite(value))


def _comparison_metrics_valid(metrics: dict) -> bool:
    """pf / avg_r は数値か None、trades は int、evaluable は bool のときだけ通す。"""
    return (_is_number_or_none(metrics.get("pf")) and _is_number_or_none(metrics.get("avg_r"))
            and type(metrics.get("trades")) is int and metrics["trades"] >= 0
            and type(metrics.get("evaluable")) is bool)


def _baseline_hash_warning(payload: dict, plugins_root: Path | None,
                           status: object = "pending") -> dict | None:
    """承認待ちの間だけ、比較 snapshot の基準版と現在の配備版が違うときの表示用の印を返す。
    決定済みの承認は配備中の版が候補自身になり得るので、警告は出さない。"""
    if status != "pending":
        return None
    baseline = payload.get("baseline")
    name = payload.get("name")
    if (not isinstance(baseline, dict) or not isinstance(name, str)
            or not isinstance(baseline.get("base_content_hash"), str)
            or plugins_root is None):
        return None
    try:
        from agentic_fx.core.plugin_files import content_hash_of_dir
        actual = content_hash_of_dir(plugins_root / name)
    except (OSError, ValueError):
        return None
    expected = baseline["base_content_hash"]
    if actual == expected:
        return None
    return {"expected": expected[:12], "actual": actual[:12]}


def _approval_plugin_kind(conn: sqlite3.Connection, approval_id: int) -> str | None:
    """承認 payload の表示可能な plugin 種別だけを event へ写す。"""
    row = conn.execute("SELECT payload_json FROM approval_requests WHERE id=?",
                       (approval_id,)).fetchone()
    try:
        payload = json.loads(row["payload_json"]) if row is not None else None
    except (TypeError, ValueError, RecursionError):
        payload = None
    kind = payload.get("kind") if isinstance(payload, dict) else None
    return kind if kind in {"strategy", "indicator"} else None


def _json_or_none(text: str) -> object:
    try:
        return json.loads(text)
    except (TypeError, ValueError, RecursionError):
        return None


def _in_sample_of(payload: dict) -> object:
    """人が直接申請した strategy は in-sample の成績を `metrics` に持つ。"""
    if "in_sample" not in payload and payload.get("kind") == "strategy":
        return payload.get("metrics")
    return payload.get("in_sample")


_NOTE_SEPARATOR = " / 今回の補足: "
_DIRECTIVE_KEYS = {
    "start": (frozenset({"action", "seq", "objective", "deadline_at"}),
              frozenset({"max_runs", "runs", "backend", "model", "idle_limit"})),
    "continue": (frozenset({"action", "seq"}), frozenset({"runs", "note"})),
    "cancel": (frozenset({"action", "seq"}), frozenset()),
}


@dataclass(frozen=True, slots=True)
class _DirectiveRequest:
    action: str
    seq: int
    objective: str | None = None
    deadline_at: datetime | None = None
    max_runs: int | None = None
    runs: int | None = None
    idle_limit: int | None = None
    note: str | None = None
    backend: str | None = None
    model: str | None = None


def _parse_directive_request(body: object, now: datetime) -> _DirectiveRequest:
    """改善の指示の本文。形・範囲の誤りと秘密の形は、値を含めず invalid_argument にする。"""
    invalid = OpsError(ErrorCode.INVALID_ARGUMENT)
    action = body.get("action") if isinstance(body, dict) else None
    if not isinstance(action, str) or action not in _DIRECTIVE_KEYS:
        raise invalid
    required, optional = _DIRECTIVE_KEYS[action]
    if not required <= set(body) <= required | optional:
        raise invalid
    if ("backend" in body) != ("model" in body):
        raise invalid
    if "backend" in body:
        model = body["model"]
        # 端末の client もこの module を読むので、設定の道具は使うときに読む
        from agentic_fx.setup import checks, settings_change
        if (not isinstance(body["backend"], str) or body["backend"] not in improve_choice.BACKENDS
                or not checks.is_model_name(model)
                or settings_change.model_carries_secret(model)):
            raise invalid
    fields: dict = {"action": action, "seq": body["seq"]}
    if "backend" in body:
        fields["backend"], fields["model"] = body["backend"], body["model"]
    if type(fields["seq"]) is not int or fields["seq"] < 0:
        raise invalid
    try:
        for key in ("max_runs", "runs", "idle_limit"):
            if key in body:
                fields[key] = ir.validate_max_runs(body[key])
        for key in ("objective", "note"):
            if key in body:
                fields[key] = supervise_view.space_after_stop(
                    ir.normalize_comment(body[key]))
        if "deadline_at" in body:
            deadline_at = datetime.fromisoformat(body["deadline_at"])
            if (deadline_at.tzinfo is None
                    or not now < deadline_at <= now + improve_directives.MAX_DEADLINE):
                raise invalid
            fields["deadline_at"] = deadline_at
    except (TypeError, ValueError, OverflowError):
        raise invalid from None
    if any(_has_secret(fields[key]) for key in ("objective", "note") if key in fields):
        raise invalid
    return _DirectiveRequest(**fields)


def _authorize(caller: Caller, endpoint_code: str) -> None:
    """endpoint の認可は表の scope だけを参照する (§3.1)。"""
    assert_authorized(caller, ENDPOINTS[endpoint_code].scope)


def _actor(caller: Caller, actor: str | None, *, required: bool) -> str | None:
    """申告主体の検査。申告できる principal の決定作成と job 操作では欠落を許さない。"""
    actor = validate_asserted_actor(caller, actor)
    if required and actor is None and caller in ACTOR_PRINCIPALS:
        raise OpsError(ErrorCode.INVALID_ARGUMENT)
    return actor


def _error_response(code: ErrorCode | str) -> dict:
    return {"error": {"code": str(code)}}


def _decided_by(caller: Caller) -> str:
    # decided_by は認証済み主体だけから作る。本文の値は使わない。
    return f"api:{caller.value}"


class OpsService:
    """ops レーン・決定レーン・job 表・監査・event 投影をまとめる HTTP 非依存入口。"""

    def __init__(self, conn: sqlite3.Connection, *, wall_clock: Callable[[], datetime],
                 monotonic: Callable[[], float] = time.monotonic,
                 decide_conn: sqlite3.Connection | None = None,
                 stop_event: threading.Event | None = None,
                 limits: OpsLimits = OpsLimits(),
                 policy_path: Path | None = None, state_store=None,
                 status_provider: Callable[[], dict] | None = None,
                 log_path: Path | None = None, activity_path: Path | None = None,
                 ask_submitter: Callable[[str], object] | None = None,
                 improve_supervisor=None, plugins_root: Path | None = None,
                 settings=None, activity_log=None,
                 improve_reports_dir: Path | None = None,
                 datafeed_notices: bool = False,
                 paper_dd_health=None,
                 app_state_health=None, strategy_evaluation=None) -> None:
        # 配備中の戦略を producer がどう扱っているか (daemon の起動だけが渡す)
        self._strategy_evaluation = strategy_evaluation
        # 設定の反映の進行役と、健康状態・設定の欄を作る部品 (daemon の起動だけが付ける)
        self._settings_apply = None
        self._settings_view = None
        self.stop_event = stop_event or threading.Event()
        self._owns_decide_conn = decide_conn is None
        raw_decide = decide_conn if decide_conn is not None else self._open_peer(conn)
        self._db_path = self._file_path(conn)
        self._conn = _PatientConnection(
            conn, stop_event=self.stop_event, monotonic=monotonic,
            default_wait=limits.request_deadline_seconds,
            poll_interval=limits.poll_interval_seconds)
        self._decide_conn = _PatientConnection(
            raw_decide, stop_event=self.stop_event, monotonic=monotonic,
            default_wait=limits.request_deadline_seconds,
            poll_interval=limits.poll_interval_seconds)
        conn = self._conn
        self.audit = AuditStore(conn, wall_clock=wall_clock)
        self.events = EventStore(conn, wall_clock=wall_clock)
        self._decide_audit = AuditStore(self._decide_conn, wall_clock=wall_clock)
        self._decide_events = EventStore(self._decide_conn, wall_clock=wall_clock)
        self._wall_clock = wall_clock
        self._monotonic = monotonic
        self.limits = limits
        self._policy_path = policy_path
        self._state_store = state_store
        self._status_provider = status_provider
        self._log_path = log_path
        self._activity_path = activity_path
        # 停止・復帰の記録を ops event に回収する構成。
        self._datafeed_notices = datafeed_notices is True
        self._datafeed_supplemented = False
        self._datafeed_snapshot: tuple[int, str] | None = None
        self._datafeed_built_at: datetime | None = None
        self._datafeed_retries = notice_sweep.Retries()
        self._order_uncertainty_retries = notice_sweep.Retries()
        # 待ちの event があると確かめた依頼。event が後で消えても出し直さない
        self._announced_requests: set[int] = set()
        # この process がいま実行している停止の依頼。前の process の残りと見分ける
        self._started_requests: set[int] = set()
        if self._datafeed_notices:
            # 有効化の時刻は構築時に置く。ops lane が塞がっていても、その後の記録が下限より前にならない。
            # 保存に失敗したら構築時刻を持ち続け、保存できるまで同じ値で再試行する
            self._datafeed_built_at = _aware(wall_clock()).astimezone(timezone.utc)
            try:
                if notice_sweep.ensure_enabled(conn, self._datafeed_built_at):
                    # 有効化の時点で成り立っていた補完の対象 (発生時刻を導入時刻にしてよい分)
                    self._datafeed_snapshot = notice_sweep.snapshot_target(
                        conn, self._datafeed_built_at)
            except Exception:  # noqa: BLE001 -- 置けなければ最初の回収で再試行する
                _log.warning("datafeed_notice_deferred")
        self._ask_submitter = ask_submitter
        self._improve_supervisor = improve_supervisor
        self._plugins_root = plugins_root
        self._plugin_views = None
        self._improve_reports_dir = improve_reports_dir
        self._settings = settings
        self._paper_dd_health = paper_dd_health
        self._app_state_health = app_state_health
        self._arm_paper_dd_restore(conn)
        self._activity_log = activity_log
        self.jobs = JobRegistry(monotonic=monotonic)
        # 指示の回を走らせている job・頼まれた回数・指示の id。ops lane の中でだけ書き換える。
        self._directive_job: "tuple[Job, int, int] | None" = None
        self._ops_lock = threading.RLock()
        self._reevaluation_slot = threading.Lock()
        self._lane_local = threading.local()
        self._decide_lock = threading.Lock()
        self._decision_wakeup = threading.Event()
        self._decision_thread: threading.Thread | None = None
        self._worker_start_lock = threading.Lock()
        self._operation_threads: set[threading.Thread] = set()
        self._threads_lock = threading.Lock()
        self._accepting = True
        self._supervise_slots = threading.BoundedSemaphore(
            min(SUPERVISE_CONCURRENCY, max(1, limits.max_connections - 2)))
        self._rejections = SuppressedActivity(wall_clock=wall_clock,
                                              write=self._write_suppressed)

    def _arm_paper_dd_restore(self, conn) -> None:
        """起動前の最後の口座記録の通知が故障のままなら、最初の ok で回復を通知させる。"""
        health = self._paper_dd_health
        if health is None:
            return
        try:
            last = events_mod.last_paper_account_record_health(conn)
        except Exception:  # noqa: BLE001 -- 読めなければ従来どおり (回復の通知を出さない)
            return
        if last in ("failed", "residual"):
            with health._lock:
                health.arm_restore_notice()

    @property
    def lane_connection(self):
        """ops レーンの接続 (deadline と停止合図に従う)。レーンの中で呼ぶ callback 用。"""
        return self._conn

    @staticmethod
    def _file_path(conn: sqlite3.Connection) -> Path | None:
        """接続の DB file。無い (メモリ DB など) ときは None。読取専用の別接続を開くのに使う。"""
        row = conn.execute("PRAGMA database_list").fetchone()
        path = row[2] if row is not None else ""
        return Path(path) if path else None

    @staticmethod
    def _open_peer(conn: sqlite3.Connection) -> sqlite3.Connection:
        from agentic_fx.store import db
        row = conn.execute("PRAGMA database_list").fetchone()
        path = row[2] if row is not None else ""
        if not path:
            raise ValueError("decide lane needs a file-backed database")
        return db.connect(Path(path))

    # ------------------------------------------------------------------ lanes

    def _deadline(self, deadline: float | None) -> float:
        if deadline is not None:
            return deadline
        return self._monotonic() + self.limits.request_deadline_seconds

    def _foreign(self, deadline: float) -> float:
        """注入された monotonic の期限を、StateStore / plugin flock が使う
        ``time.monotonic`` の期限へ残り時間で写す。"""
        return time.monotonic() + (deadline - self._monotonic())

    def _sleep_until(self, deadline: float) -> None:
        remaining = deadline - self._monotonic()
        time.sleep(max(0.0, min(self.limits.poll_interval_seconds, remaining)))

    def _acquire(self, lock, deadline: float, setting: float) -> None:
        """non-blocking の反復取得。上限は min(設定値, caller deadline の残り)。"""
        give_up = min(deadline, self._monotonic() + setting)
        while not lock.acquire(blocking=False):
            if self.stop_event.is_set():
                raise OpsError(ErrorCode.UNAVAILABLE)
            if self._monotonic() >= give_up:
                raise OpsError(ErrorCode.REQUEST_TIMEOUT)
            self._sleep_until(give_up)

    def _lane_owned(self) -> bool:
        return getattr(self._lane_local, "owned", False)

    def _reject_lane_reentry(self) -> None:
        if self._lane_owned():
            raise GuardLaneReentry()

    @contextlib.contextmanager
    def _ops_lane(self, deadline: float):
        self._reject_lane_reentry()
        self._acquire(self._ops_lock, deadline, self.limits.ops_lock_wait_seconds)
        self._lane_local.owned = True
        try:
            try:
                with self._conn.waiting_until(deadline):
                    yield
            except sqlite3.OperationalError as exc:
                # busy の待ちは要求の残り時間で打ち切られている。固定 code で返す。
                if not _is_busy(exc):
                    raise
                with contextlib.suppress(Exception):
                    self._conn.rollback()
                raise OpsError(ErrorCode.DATABASE_BUSY) from None
        finally:
            self._lane_local.owned = False
            self._ops_lock.release()

    @contextlib.contextmanager
    def _decide_lane(self, deadline: float):
        self._acquire(self._decide_lock, deadline, self.limits.decision_deadline_seconds)
        try:
            with self._decide_conn.waiting_until(deadline):
                yield
        finally:
            self._decide_lock.release()

    def _ensure_accepting(self) -> None:
        if not self._accepting:
            raise OpsError(ErrorCode.UNAVAILABLE)

    @staticmethod
    def _map_exception(exc: BaseException) -> ErrorCode | None:
        from agentic_fx.core.improve_supervisor import ImproveIntakeClosed
        from agentic_fx.store.state import StateLockCancelled, StateLockTimeout
        if isinstance(exc, (OpsError, _DecisionOutcome)):
            return exc.code
        if isinstance(exc, ImproveIntakeClosed):
            return ErrorCode.SETTINGS_RESTART
        if isinstance(exc, StateLockTimeout):
            return ErrorCode.REQUEST_TIMEOUT
        if isinstance(exc, StateLockCancelled):
            return ErrorCode.UNAVAILABLE
        if _is_busy(exc):
            return ErrorCode.DATABASE_BUSY
        return None

    # ------------------------------------------------------- audit helpers

    def _accept(self, caller: Caller, endpoint: Endpoint, body: dict, target: str,
                *, key: str | None, job_id: str | None = None,
                audit: AuditStore | None = None,
                asserted_actor: str | None = None) -> AcceptedRequest | IdempotencyReplay:
        audit = audit or self.audit
        if endpoint.idempotent:
            return audit.accept_idempotent(
                endpoint=endpoint.route, principal=caller, asserted_actor=asserted_actor,
                key=key, body=body, target_ref=target, job_id=job_id)
        return audit.accept(endpoint=endpoint.route, principal=caller,
                            asserted_actor=asserted_actor,
                            peer_pid=None, peer_exe=None, body=body, target_ref=target,
                            job_id=job_id)

    def _replay(self, replay: IdempotencyReplay) -> dict:
        error = replay.response.get("error")
        if isinstance(error, dict):
            try:
                code = ErrorCode(error["code"])
            except ValueError:
                # 廃止した code を保存した旧い行は、固定の code で返す。
                code = ErrorCode.FORBIDDEN
            raise OpsError(code)
        if replay.in_flight and replay.job_id is not None:
            job = self.jobs.lookup(replay.job_id)
            state = job.state.value if job is not None else JobState.RUNNING.value
            return {"job_id": replay.job_id, "state": state}
        return replay.response

    def _terminal(self, accepted: AcceptedRequest, caller: Caller, endpoint: Endpoint,
                  code: str, response: dict, *, state: str | None = None,
                  audit: AuditStore | None = None, events: EventStore | None = None) -> None:
        audit = audit or self.audit
        conn = audit.connection
        waiting = getattr(conn, "waiting_until", None)
        # 副作用は済んでいるので、要求 deadline を使い切っていても終端は独立の予算で書く。
        budget = (waiting(self._monotonic() + self.limits.terminal_write_seconds)
                  if waiting is not None else contextlib.nullcontext())
        with budget:
            audit.terminal(accepted.audit_id, code=code, response=response, state=state)
            self._project(accepted.audit_id, caller, endpoint, code, events=events)

    def _project(self, audit_id: int, caller: Caller, endpoint: Endpoint, code: str, *,
                 events: EventStore | None = None) -> None:
        (events or self.events).emit_best_effort("ops_request_terminal", f"audit:{audit_id}", {
            "endpoint_code": endpoint.code, "result_code": code,
            "authenticated_principal": caller.value})
        if caller is not ShellCaller.SHELL:
            # シェルは従来の activity 行を自分で書くので、ここでは重ねない。
            self._activity("SYSTEM", f"ops_{endpoint.code}", f"audit={audit_id} result={code}")

    def _activity(self, category: str, event: str, summary: str) -> None:
        if self._activity_log is None:
            return
        try:
            from agentic_fx.activity import Category
            self._activity_log.write(Category(category), event, summary)
        except Exception:
            # activity は人向け投影。失敗しても要求は成功させる。
            _log.warning("ops activity projection failed", exc_info=True)

    def _write_suppressed(self, category: str, event: str, summary: str) -> None:
        self._activity(category, event, summary)

    def _mutate(self, caller: Caller, endpoint: Endpoint, body: dict, target: str,
                action: Callable[[float, AcceptedRequest], dict], *, key: str | None = None,
                deadline: float | None = None, asserted_actor: str | None = None) -> dict:
        """同期の変更要求。accepted を commit してから副作用、最後に終端行。"""
        self._ensure_accepting()
        deadline = self._deadline(deadline)
        with self._ops_lane(deadline):
            # lane 待ちの間に停止が始まっていれば、accepted を書かずに断る。
            self._ensure_accepting()
            accepted = self._accept(caller, endpoint, body, target, key=key,
                                    asserted_actor=asserted_actor)
            if isinstance(accepted, IdempotencyReplay):
                return self._replay(accepted)
            try:
                response = action(deadline, accepted)
            except BaseException as exc:
                if not isinstance(exc, Exception):
                    # 割り込みは終端行を書かず伝播させる (再起動時の復旧が outcome_unknown にする)。
                    raise
                if isinstance(exc, PolicyProjectionUnknown):
                    self._terminal(accepted, caller, endpoint, ErrorCode.OUTCOME_UNKNOWN.value,
                                   _error_response(ErrorCode.OUTCOME_UNKNOWN),
                                   state="outcome_unknown")
                    raise OpsError(ErrorCode.OUTCOME_UNKNOWN) from None
                code = self._map_exception(exc)
                error_response = _error_response(code or ErrorCode.INTERNAL)
                if isinstance(exc, OpsError) and exc.detail is not None:
                    error_response["error"]["detail"] = exc.detail
                self._terminal(accepted, caller, endpoint,
                               (code or ErrorCode.INTERNAL).value, error_response)
                if code is not None and not isinstance(exc, OpsError):
                    raise OpsError(code) from None
                raise
            self._terminal(accepted, caller, endpoint, "ok", response)
            return response

    # ------------------------------------------------------------------ reads

    def whoami(self, principal: Principal, *, asserted_actor: str | None = None) -> dict:
        _authorize(principal, "whoami")
        actor = _actor(principal, asserted_actor, required=False)
        return {"authenticated_principal": principal.value, "asserted_actor": actor,
                "scopes": sorted(scope.value for scope in PRINCIPAL_SCOPES[principal])}

    def status(self, principal: Caller, *, deadline: float | None = None,
               bounded: bool = False) -> dict:
        """``bounded`` なら、provider の中の待ちも要求の残り時間で打ち切る。"""
        _authorize(principal, "status")
        deadline = self._deadline(deadline)
        data = {}
        if self._status_provider is not None:
            data = dict(self._status_provider(
                wait_seconds=max(0.0, deadline - self._monotonic()))
                if bounded else self._status_provider())
        if "econ_signal" in data:
            view = econ_signal_view(data["econ_signal"])
            if view is None:
                del data["econ_signal"]
            else:
                data["econ_signal"] = view
        if self._state_store is not None:
            try:
                state, kill_switch = self._read_kill_switch(deadline)
            except BaseException as exc:
                code = self._map_exception(exc)
                if isinstance(exc, OpsError):
                    raise
                if code is not None:
                    raise OpsError(code) from None
                if not isinstance(exc, Exception):
                    raise
                # 状態ファイルを読めない。status 全体は落とさず、kill switch 欄だけ
                # 理由つきの「不明」にして残りの欄を返す。
                kill_switch = {"state_error": classify_state_failure(exc, UNREADABLE)}
                if self.record_only:
                    kill_switch["record_only"] = True
            data["kill_switch"] = kill_switch
        paper_dd = (self.paper_dd_status(wait_seconds=max(0.0, deadline - self._monotonic()))
                    if bounded else self.paper_dd_status())
        if paper_dd is not None:
            data["paper_dd"] = paper_dd
        deploy_ops = self._deploy_ops_status(deadline)
        if deploy_ops is not None:
            data["plugin_deploy_ops"] = deploy_ops
        repeat = self.jobs.active_repeat()
        if repeat is not None:
            current = self._directive_job
            data["improve_repeat"] = {
                **self._job_view(repeat),
                "directive": current is not None and current[0] is repeat}
        return data

    @property
    def record_only(self) -> bool:
        """paper の DD 記録専用 (RECORD_ONLY) か。health の注入は RECORD_ONLY のときだけ。"""
        return self._paper_dd_health is not None

    def paper_dd_status(self, *, wait_seconds: float | None = None) -> dict | None:
        """paper の DD 記録専用 (RECORD_ONLY) の表示用の写し。live (LATCH) では None。

        口座記録の故障 (DD 記録を含む) の状態と、累積 cut (自動の作動・手動の付け直しを別枠で)。
        読取専用の短命の接続で読み、台帳が読めなくても状態は返す。"""
        health = self._paper_dd_health
        if health is None or self._settings is None:
            return None
        conn = None
        try:
            if self._db_path is not None:
                from agentic_fx.store.db import connect_readonly
                conn = connect_readonly(self._db_path)
                if wait_seconds is not None:
                    conn.execute(f"PRAGMA busy_timeout={int(wait_seconds * 1000)}")
            return paper_dd_view.status_block(
                conn, float(self._settings.risk.drawdown_kill_pct), health.snapshot())
        except Exception:  # noqa: BLE001 -- 補助表示は status を止めない
            return paper_dd_view.status_block(
                None, float(self._settings.risk.drawdown_kill_pct), health.snapshot())
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

    def _read_kill_switch(self, deadline: float) -> tuple[object, dict]:
        """state file と解除途中の marker から、今の kill switch の状態を読む。

        status と performance が同じ材料・同じ形で使う。失敗は例外のまま返す。"""
        state = self._state_store.load(deadline=self._foreign(deadline),
                                       stop_event=self.stop_event)
        marker = self._state_store.reconcile_marker()
        kill_switch = {"latched": state.kill_switch_latched,
                       "generation": state.kill_switch_generation,
                       "latched_at": state.kill_switch_latched_at,
                       "reconcile_required": marker is not None}
        if self.record_only:
            kill_switch["record_only"] = True
        return state, kill_switch

    def performance(self, principal: Caller, range_: str = performance_view.DEFAULT_RANGE, *,
                    deadline: float | None = None) -> dict:
        """資金推移と戦略ごとの成績。読取専用の短命の接続で読み、ops レーンも監査行も使わない。"""
        _authorize(principal, "performance")
        if range_ not in performance_view.RANGES:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        deadline = self._deadline(deadline)
        settings = self._settings
        if self._db_path is None or settings is None:
            raise OpsError(ErrorCode.UNAVAILABLE)
        kill_switch = None
        if self._state_store is not None:
            try:
                kill_switch = self._read_kill_switch(deadline)[1]
            except Exception as exc:  # noqa: BLE001 - 読めない状態は「不明」として返す
                if isinstance(exc, OpsError):
                    raise
                code = self._map_exception(exc)
                if code in (ErrorCode.REQUEST_TIMEOUT, ErrorCode.UNAVAILABLE):
                    raise OpsError(code) from None
                kill_switch = None
        state_fetched_at = self._wall_clock()

        def interrupt() -> OpsError | None:
            if self.stop_event.is_set():
                return OpsError(ErrorCode.UNAVAILABLE)
            if self._monotonic() >= deadline:
                return OpsError(ErrorCode.REQUEST_TIMEOUT)
            return None

        try:
            return performance_view.read_performance(
                self._db_path, range_key=range_, now=self._wall_clock(),
                kill_pct=float(settings.risk.drawdown_kill_pct),
                account_currency=settings.account_currency, kill_switch=kill_switch,
                state_fetched_at=state_fetched_at, interrupt=interrupt,
                plugins_root=self._plugins_root,
                account_record=(None if self._paper_dd_health is None
                                else self._paper_dd_health.snapshot()))
        except sqlite3.OperationalError as exc:
            if _is_busy(exc):
                raise OpsError(ErrorCode.DATABASE_BUSY) from None
            raise OpsError(ErrorCode.INTERNAL) from None

    # ------------------------------------------------------- supervise reads

    def _interrupt_at(self, deadline: float) -> Callable[[], OpsError | None]:
        def interrupt() -> OpsError | None:
            if self.stop_event.is_set():
                return OpsError(ErrorCode.UNAVAILABLE)
            if self._monotonic() >= deadline:
                return OpsError(ErrorCode.REQUEST_TIMEOUT)
            return None
        return interrupt

    @contextlib.contextmanager
    def _supervise_slot(self):
        """監理の読取は同時に少数だけ受ける。待たせると API の接続枠を占め、承認などが入れない。"""
        if not self._supervise_slots.acquire(blocking=False):
            raise OpsError(ErrorCode.UNAVAILABLE)
        try:
            yield
        finally:
            self._supervise_slots.release()

    def supervise_health(self, principal: Caller, *, hours: int = supervise_view.DEFAULT_HOURS,
                         deadline: float | None = None) -> dict:
        _authorize(principal, "supervise_health")
        if type(hours) is not int or not 1 <= hours <= supervise_view.MAX_HOURS:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        deadline = self._deadline(deadline)
        with self._supervise_slot():
            return self._supervise_health(principal, hours, deadline)

    def _supervise_health(self, principal: Caller, hours: int, deadline: float) -> dict:
        fetched_at = self._wall_clock()
        try:
            status = self.status(principal, deadline=deadline, bounded=True)
        except OpsError:
            raise
        except Exception as exc:  # noqa: BLE001 - 読めない欄は「不明」で返す
            _log.warning("supervise status unavailable: %s", type(exc).__name__)
            status = None
        interrupt = self._interrupt_at(deadline)

        def check() -> None:
            error = interrupt()
            if error is not None:
                raise error

        def build(conn, check):
            return {"last_trade": supervise_view.last_trade_decision(conn, check),
                    "snapshot": supervise_view.account_snapshot(conn, fetched_at),
                    "recent_decisions": supervise_view.recent_decisions(conn, fetched_at)}

        stored = supervise_view.read(self._db_path, interrupt, build)
        last_trade = stored.get("last_trade", stored)
        sections = supervise_view.status_sections(status, stored.get("snapshot", stored),
                                                  fetched_at)
        if "reason" in stored:
            sections["current_faults"].append({"code": "database_unreadable"})
        if self._settings_view is not None:
            sections["current_faults"].extend(self._settings_view.faults())
        return {"fetched_at": fetched_at.isoformat(),
                "market_open": market_hours.is_market_open(fetched_at),
                "service": {"state": "running", "version": supervise_view.version()},
                **sections, "last_trade": last_trade,
                "recent_decisions": stored.get("recent_decisions", stored),
                "anomalies": supervise_view.anomalies(self._activity_path, now=fetched_at,
                                                      hours=hours, check=check)}

    def supervise_positions(self, principal: Caller, *, pair: str | None = None,
                            deadline: float | None = None) -> dict:
        _authorize(principal, "supervise_positions")
        if pair is not None and not 0 < len(pair) <= 16:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        deadline = self._deadline(deadline)
        fetched_at = self._wall_clock().isoformat()
        build = functools.partial(supervise_view.positions, pair=pair,
                                  plugins_root=self._plugins_root)
        with self._supervise_slot():
            return {"fetched_at": fetched_at,
                    **supervise_view.read(self._db_path, self._interrupt_at(deadline), build)}

    def supervise_strategies(self, principal: Caller, *, name: str | None = None,
                             deadline: float | None = None) -> dict:
        _authorize(principal, "supervise_strategies")
        if name is not None and not 0 < len(name) <= 64:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        deadline = self._deadline(deadline)
        now = self._wall_clock()
        build = functools.partial(supervise_view.strategies,
                                  plugins_root=self._plugins_root, now=now, name=name,
                                  evaluation=self._strategy_evaluation)
        with self._supervise_slot():
            return {"fetched_at": now.isoformat(),
                    **supervise_view.read(self._db_path, self._interrupt_at(deadline), build)}

    def supervise_config(self, principal: Caller, *, deadline: float | None = None) -> dict:
        _authorize(principal, "supervise_config")
        deadline = self._deadline(deadline)
        build = functools.partial(supervise_view.config, text=_backlog_text,
                                  policy_text=_policy_text)
        if self._settings_view is not None:
            # 枠の外で待つ。枠を持って待つと、その間の health などが受けられない
            self._settings_view.refresh(deadline - self._monotonic() - 1.0)
        with self._supervise_slot():
            view = supervise_view.read(self._db_path, self._interrupt_at(deadline), build)
            if self._settings_view is not None:
                view = {**view, "settings": self._settings_view.config()}
            return {"fetched_at": self._wall_clock().isoformat(), **view}

    def supervise_market(self, principal: Caller, *, deadline: float | None = None) -> dict:
        _authorize(principal, "supervise_market")
        deadline = self._deadline(deadline)
        now = self._wall_clock()
        configured = bool(self._settings is not None and self._settings.market_map.symbols)
        zone = resolve_zone(getattr(self._settings, "display_timezone", None)) or timezone.utc
        build = functools.partial(market_map_view.market_map, configured=configured,
                                  fetching=configured and market_map_eligible(self._settings), now=now,
                                  zone=zone)
        with self._supervise_slot():
            return {"fetched_at": now.isoformat(),
                    **supervise_view.read(self._db_path, self._interrupt_at(deadline), build)}

    def _deploy_ops_status(self, deadline: float) -> dict | None:
        """Blocking deploy ops and ops needing attention, or an ``unavailable`` marker."""
        try:
            with self._ops_lane(deadline):
                return deploy_store.status_summary(self._conn, now=self._wall_clock())
        except (OpsError, sqlite3.Error) as exc:
            _log.warning("status plugin_deploy_ops unavailable: %s", type(exc).__name__)
            reason = exc.code.value if isinstance(exc, OpsError) else "database_error"
            return {"unavailable": True, "reason": reason}

    def log(self, principal: Caller, limit: int = 20) -> dict:
        _authorize(principal, "log")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        return self._tail(self._log_path, limit, None)

    def activity(self, principal: Caller, limit: int = 20,
                 category: str | None = None) -> dict:
        _authorize(principal, "activity")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        try:
            keep = activity_filter(category)
        except ValueError:
            raise OpsError(ErrorCode.INVALID_ARGUMENT) from None
        return self._tail(self._activity_path, limit, keep)

    def list_backlog(self, principal: Caller, *, all_statuses: bool = False,
                     limit: int = 100, deadline: float | None = None) -> dict:
        _authorize(principal, "backlog_list")
        if type(all_statuses) is not bool or type(limit) is not int or not 1 <= limit <= 500:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        deadline = self._deadline(deadline)
        try:
            with self._ops_lane(deadline):
                from agentic_fx.store import backlog
                rows, has_more = backlog.list_items(
                    self._conn, all_statuses=all_statuses, limit=limit)
        except BaseException as exc:
            code = self._map_exception(exc)
            if code is None or isinstance(exc, OpsError):
                raise
            raise OpsError(code) from None
        items = []
        for row in rows:
            idea, idea_truncated = _backlog_text(row.get("idea"))
            last_result, result_truncated = _backlog_text(row.get("last_result"))
            items.append({"id": row["id"], "status": row["status"], "source": row["source"],
                          "updated_at": row["updated_at"], "idea": idea,
                          "idea_truncated": idea_truncated, "last_result": last_result,
                          "last_result_truncated": result_truncated})
        return {"items": items, "limit": limit, "has_more": has_more}

    @staticmethod
    def _tail(path: Path | None, limit: int, keep) -> dict:
        if path is None:
            return {"lines": [], "truncated": False}
        result = tail_lines(path, limit, keep=keep)
        return {"lines": result.lines, "truncated": result.truncated}

    def approval_list(self, principal: Caller, *, limit: int = 20,
                      deadline: float | None = None) -> dict:
        _authorize(principal, "approval_list")
        if type(limit) is not int or not 1 <= limit <= 200:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        with self._ops_lane(self._deadline(deadline)):
            rows = self._conn.execute(
                "SELECT id,kind,payload_json,created_at FROM approval_requests "
                "WHERE status='pending' ORDER BY id LIMIT ?", (limit,)).fetchall()
            total = self._conn.execute(
                "SELECT COUNT(*) FROM approval_requests WHERE status='pending'").fetchone()[0]
            journals = self._conn.execute(
                "SELECT approval_id,name,phase FROM plugin_switch_journal "
                "WHERE phase NOT IN ('decided','reverted') ORDER BY op_id").fetchall()
        from agentic_fx.loops.approval_facts import display_text
        from agentic_fx.plugin.switch import payload_sha256
        approvals = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, ValueError, RecursionError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            approvals.append({"id": row["id"], "kind": display_text(row["kind"]),
                              "name": display_text(payload.get("name")),
                              "content_hash": display_text(payload.get("content_hash")),
                              # 承認カードが、出した後の内容の変化に気付くための hash
                              "payload_sha256": payload_sha256(row["payload_json"]),
                              "created_at": row["created_at"]})
        return {"approvals": approvals, "total": total,
                "open_journals": [{"approval_id": j["approval_id"],
                                   "name": display_text(j["name"]), "phase": j["phase"]}
                                  for j in journals]}

    def _plugin_view(self, deadline: float):
        if self._plugins_root is None:
            raise OpsError(ErrorCode.UNAVAILABLE)
        if self._plugin_views is None:
            from .plugins_view import PluginViewCache
            self._plugin_views = PluginViewCache(self._plugins_root, self._settings)
        def acquire(lock) -> None:
            try:
                self._acquire(lock, deadline, self.limits.ops_lock_wait_seconds)
            except OpsError:
                raise OpsError(ErrorCode.UNAVAILABLE) from None

        return self._plugin_views.get(self._conn, lambda: self._ops_lane(deadline), acquire)

    def plugin_list(self, principal: Caller, *, deadline: float | None = None) -> dict:
        _authorize(principal, "plugin_list")
        return self._plugin_view(self._deadline(deadline)).listing

    def plugin_detail(self, principal: Caller, name: str, *,
                      deadline: float | None = None) -> dict:
        _authorize(principal, "plugin_detail")
        from agentic_fx.plugin import loader, read_model
        if not isinstance(name, str) or not loader.is_canonical_plugin_name(name):
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        view = self._plugin_view(self._deadline(deadline))
        detail = read_model.detail_to_dto(view.model, name)
        if detail is None:
            raise OpsError(ErrorCode.NOT_FOUND)
        return detail

    def approval_detail(self, principal: Caller, approval_id: int, *,
                        deadline: float | None = None) -> dict:
        _authorize(principal, "approval_detail")
        with self._ops_lane(self._deadline(deadline)):
            row = self._conn.execute(
                "SELECT kind,status,payload_json,reason,decided_by,decided_at,expires_at "
                "FROM approval_requests WHERE id=?", (approval_id,)).fetchone()
            journals = self._decided_journals(approval_id)
            past_verdicts = past_verdict_view.lines(
                self._conn, None if row is None else _json_or_none(row["payload_json"]))
            overlaps = overlap_view.approval_lines(
                self._conn, None if row is None else _json_or_none(row["payload_json"]),
                self._plugins_root, self._wall_clock())
        if row is None:
            raise OpsError(ErrorCode.NOT_FOUND)
        from agentic_fx.loops import approval_facts
        from agentic_fx.loops.approval_facts import display_text
        from agentic_fx.plugin.excess_payload import json_safe
        from agentic_fx.plugin.switch import payload_sha256
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError, RecursionError):
            payload = None
        if not isinstance(payload, dict):
            raise OpsError(ErrorCode.INVALID_STATE)
        change = self._change_of(approval_id, row["status"], payload, journals,
                                 include_diff=False).summary
        gate = approval_facts.gate_fields(payload)
        if gate:
            gate["gate_lines"] = approval_facts.gate_lines(payload)
        reevaluation = self._reevaluation_detail(payload, row["status"], row["decided_at"])
        timeframes = {key: payload[key] for key in ("eval_timeframe", "base_interval")
                      if type(payload.get(key)) is str and payload[key] in TF_MINUTES}
        return {**gate, **reevaluation, **timeframes,
                "warnings": approval_warnings.build(payload, reevaluation),
                "evaluated_until": evaluated_until_view.build(payload),
                # 古い依頼も欄は出し、文は「未計測」になる
                "excess": json_safe(payload.get("excess")),
                "excess_lines": excess_view.lines(payload),
                "past_verdict_lines": past_verdicts,
                "overlap_lines": overlaps,
                "id": approval_id, "kind": display_text(row["kind"]),
                "status": row["status"], "change": change,
                "parent_facts": payload.get("parent_facts"),
                "agent_claims": payload.get("agent_claims"),
                "facts_lines": approval_facts.render_facts_lines(payload),
                "in_sample": _in_sample_of(payload), "holdout": payload.get("holdout"),
                "rejudge_findings": approval_facts.rejudge_findings(payload),
                "baseline": payload.get("baseline"),
                "baseline_hash_warning": _baseline_hash_warning(payload, self._plugins_root,
                                                              row["status"]),
                "base_check": base_view.detail(payload, self._plugins_root, row["status"]),
                "payload_sha256": payload_sha256(row["payload_json"]),
                "reason": (None if row["reason"] is None else
                           display_text(row["reason"], approval_facts.CLAIM_DISPLAY_LIMIT)),
                "decided_by": row["decided_by"], "decided_at": row["decided_at"],
                "expires_at": row["expires_at"],
                "asserted_actor": None}

    def _reevaluation_detail(self, payload: dict, status: str,
                             decided_at: str | None = None) -> dict:
        """再評価の依頼だけに足す field。bot と web が通常の承認と見分け、前回との比較を出す。
        却下済みなら配備停止の段階 (`deploy_phase`) も持つ。"""
        from . import reevaluation_view
        if payload.get("candidate_origin") != reevaluation_view.ORIGIN:
            return {}
        try:
            view = reevaluation_view.build_view(self._conn, payload)
        except Exception:  # noqa: BLE001 — 表示の材料は読めなくても詳細全体は返す
            _log.error("reevaluation view failed")
            view = None
        detail = {"candidate_origin": reevaluation_view.ORIGIN, "reevaluation": view,
                  "deploy_phase": None}
        if status == "rejected":
            try:
                detail["deploy_phase"] = self._reevaluation_deploy_phase(payload, decided_at)
            except Exception:  # noqa: BLE001
                _log.error("reevaluation deploy phase failed")
        return detail

    def _reevaluation_deploy_phase(self, payload: dict, decided_at: str | None) -> str | None:
        """表示する停止の段階。途中 (intent) の op は段階を示さない。"""
        from . import reevaluation_view
        phase = reevaluation_view.deploy_phase(self._conn, payload, decided_at)
        return phase if phase in ("done", "needs_retry", "foreign") else None

    def _decided_journals(self, approval_id: int) -> list[dict]:
        return [dict(r) for r in self._conn.execute(
            "SELECT op_id,old_kind,old_target,phase FROM plugin_switch_journal "
            "WHERE approval_id=? AND phase='decided' ORDER BY op_id",
            (approval_id,)).fetchall()]

    def _change_of(self, approval_id: int, status: str, payload: dict,
                   journals: list[dict], *, include_diff: bool):
        """変更要約は読み出しのたびに計算し、どこにも保存しない。失敗は固定の reason code に
        落とし、例外の本文・path をログにも応答にも出さない。"""
        from . import change as change_mod
        from .change_limits import UNSAFE_SOURCE
        now = self._wall_clock().isoformat()
        try:
            return change_mod.compute_change(
                status=status, payload=payload, journal_rows=journals,
                plugins_root=self._plugins_root, now=now, include_diff=include_diff)
        except Exception:  # noqa: BLE001 — 本文を出さず固定 code にする
            _log.error("approval change computation failed")
            summary = change_mod.failure_summary(payload, now, UNSAFE_SOURCE)
            diff = {"files": [], "omitted_lines": 0} if include_diff else None
            return change_mod.ChangeResult(summary, diff)

    def approval_change(self, principal: Caller, approval_id: int, *,
                        deadline: float | None = None) -> dict:
        _authorize(principal, "approval_change")
        with self._ops_lane(self._deadline(deadline)):
            row = self._conn.execute(
                "SELECT status,payload_json FROM approval_requests WHERE id=?",
                (approval_id,)).fetchone()
            journals = self._decided_journals(approval_id)
        if row is None:
            raise OpsError(ErrorCode.NOT_FOUND)
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError, RecursionError):
            payload = None
        if not isinstance(payload, dict):
            raise OpsError(ErrorCode.INVALID_STATE)
        from . import change as change_mod
        result = self._change_of(approval_id, row["status"], payload, journals,
                                 include_diff=True)
        response = {"id": approval_id, "change": result.summary,
                    "claims": change_mod.claims_of(payload), "diff": result.diff}
        change_mod.fit_response_to_bytes(response)
        return response

    # ---- 改善 mission の通知材料 -------------------------------------

    def improve_run(self, principal: Caller, mission_id: int, *,
                    deadline: float | None = None) -> dict:
        """改善 mission 1 件の通知材料。終端 snapshot を正本に、mission 行・run 行・
        承認・床未達の数値(公開済みレポートから)を足す。監査行は書かない。"""
        _authorize(principal, "improve_run")
        with self._ops_lane(self._deadline(deadline)):
            mission = self._conn.execute(
                "SELECT loop,runner,model,started_at FROM missions WHERE id=?",
                (mission_id,)).fetchone()
            if mission is None or mission["loop"] != "improve":
                raise OpsError(ErrorCode.NOT_FOUND)
            notice = self._conn.execute(
                "SELECT trigger,result_code,reason_code,tool_calls,observation_text,"
                "approval_id,created_at FROM improve_run_notices WHERE mission_id=?",
                (mission_id,)).fetchone()
            run = self._conn.execute(
                "SELECT report_state,report_path FROM improvement_runs "
                "WHERE mission_id=? ORDER BY id DESC LIMIT 1", (mission_id,)).fetchone()
            approval = None
            if notice is not None and notice["approval_id"] is not None:
                approval = self._conn.execute(
                    "SELECT id,kind,payload_json FROM approval_requests WHERE id=?",
                    (notice["approval_id"],)).fetchone()
            summary_row = self._conn.execute(
                "SELECT summary_version,state,summary_json "
                "FROM improve_run_summaries WHERE mission_id=?",
                (mission_id,)).fetchone()
            report_state = run["report_state"] if run is not None else "none"
            floor = None
            if (notice is not None and run is not None
                    and (notice["result_code"], notice["reason_code"])
                    == ("gate_failed", "unprofitable")):
                floor = self._floor_of(mission_id, report_state, run["report_path"])
        from agentic_fx.loops.approval_facts import display_text
        from agentic_fx.loops.improve_run_summary import dto_of
        snapshot = None
        if notice is not None:
            snapshot = {
                "trigger": notice["trigger"], "result_code": notice["result_code"],
                "reason_code": notice["reason_code"], "tool_calls": notice["tool_calls"],
                "observation_text": _notice_text(notice["observation_text"])}
        data = {"id": mission_id,
                "backend": display_text(mission["runner"]),
                "model": display_text(mission["model"]),
                "elapsed_sec": _elapsed_sec(mission["started_at"], notice),
                "snapshot": snapshot,
                "report_state": report_state,
                "approval": _approval_of(notice, approval),
                "floor": floor,
                "summary": dto_of(summary_row)}
        comparison = _comparison_of(notice, approval)
        if comparison is not None:
            data["comparison"] = comparison
        return data

    def improve_runs(self, principal: Caller, *, limit: int = IMPROVE_RUNS_DEFAULT_LIMIT,
                     deadline: float | None = None) -> dict:
        """終端した改善 mission の一覧 (新しい順)。各行は終端 snapshot に、保存した
        要約から取れる plugin 名と落ちた段・条件・該当 pair 数を足したもの。
        要約が無い・`ok` でない mission はそれらを空で返す。監査行は書かない。"""
        _authorize(principal, "improve_runs")
        if type(limit) is not int or not 1 <= limit <= IMPROVE_RUNS_MAX_LIMIT:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        with self._ops_lane(self._deadline(deadline)):
            rows = self._conn.execute(
                "SELECT n.mission_id,n.trigger,n.result_code,n.reason_code,"
                "n.approval_id,n.created_at,m.started_at,"
                "s.summary_version,s.state,s.summary_json "
                "FROM improve_run_notices n JOIN missions m ON m.id=n.mission_id "
                "LEFT JOIN improve_run_summaries s ON s.mission_id=n.mission_id "
                "ORDER BY n.mission_id DESC LIMIT ?", (limit + 1,)).fetchall()
        from agentic_fx.loops.improve_run_summary import dto_of
        runs = []
        for row in rows[:limit]:
            dto = dto_of(row if row["state"] is not None else None)
            items = dto["items"] if dto is not None else {}
            floor = items.get("floor") or {}
            runs.append({
                "id": row["mission_id"], "started_at": row["started_at"],
                "finished_at": row["created_at"], "trigger": row["trigger"],
                "result_code": row["result_code"], "reason_code": row["reason_code"],
                "plugin": (items.get("tried") or {}).get("plugin"),
                "failed_stage": floor.get("failed_stage"),
                "failed_conditions": list(floor.get("failed_conditions") or []),
                "failed_pair_count": floor.get("failed_pair_count"),
                "approval_id": row["approval_id"]})
        return {"runs": runs, "has_more": len(rows) > limit}

    def _floor_of(self, mission_id: int, report_state: str,
                  report_path: object) -> dict | None:
        """公開済み床未達レポートの数値。読めないときは None で、理由は固定語だけを警告に残す
        (path・数値・例外文面は出さない)。ops lane の中で呼ぶ。"""
        from agentic_fx.loops.improve_loop import parse_floor_report
        from . import safe_open
        from .change_limits import TOO_LARGE, UNAVAILABLE
        reason = None
        detail = None
        if report_state != "published":
            reason = "unpublished"
        elif self._improve_reports_dir is None or not isinstance(report_path, str):
            reason = "missing"
        else:
            try:
                text = safe_open.read_improve_report(
                    self._improve_reports_dir, mission_id, report_path).decode("utf-8")
            except safe_open.SourceError as exc:
                reason = {UNAVAILABLE: "missing", TOO_LARGE: "oversized"}.get(
                    exc.code, "unsafe")
            except Exception:  # noqa: BLE001
                reason = "unsafe"
            else:
                detail = parse_floor_report(text, mission_id=mission_id)
                if detail is None:
                    reason = "malformed"
        if detail is None:
            _log.warning("improve_run floor unavailable mission=%s reason=%s",
                         mission_id, reason)
            return None
        return {"stages": [
            {"stage": stage.stage,
             "pairs": [{"pair": row.pair, "trades": row.trades, "pf": row.pf,
                        "avg_r": row.avg_r, "evaluable": row.evaluable,
                        **({"conditions": list(row.conditions)} if row.conditions else {})}
                       for row in stage.pairs]}
            for stage in detail.stages]}

    def emit_pending_improve_notices(self, *, enabled: bool) -> int:
        """終端 snapshot を outbox として、まだ ``finished`` event が無い mission の
        event を出す。起動時に listener を開く前と、scheduler の tick ごとに呼ぶ。出した件数を返す。
        ``enabled`` が偽、または失敗したときは何も出さない (失敗は固定語だけ記録)。"""
        if not enabled:
            return 0
        try:
            with self._ops_lane(self._deadline(None)):
                return self._emit_pending_improve_notices()
        except OpsError:
            return 0  # lane が空かなかった。次の周期に回す
        except GuardLaneReentry:
            raise
        except Exception:  # noqa: BLE001
            _log.error("improve_notice_skipped reason=outbox_failed")
            return 0

    def _emit_pending_improve_notices(self) -> int:
        floor = _aware(self._wall_clock()) - IMPROVE_OUTBOX_WINDOW
        since = floor.astimezone(timezone.utc).isoformat()
        emitted = 0
        for row in self.events.unannounced_improve_finishes(since=since):
            mission_id = row["mission_id"]
            try:
                event_id = self.events.emit_best_effort(
                    "improve_run_changed", f"improve:{mission_id}",
                    {"state": "finished", "trigger": row["trigger"],
                     "result_code": row["result_code"], "reason_code": row["reason_code"],
                     "tool_calls": row["tool_calls"],
                     **improve_directives.notice_fields(self._conn, mission_id)})
            except EventSchemaError:
                _log.error("improve_notice_skipped reason=schema")
                continue
            emitted += event_id is not None
        return emitted

    def events_after(self, principal: Caller, *, after: int, limit: int,
                     deadline: float | None = None) -> dict:
        _authorize(principal, "events")
        with self._ops_lane(self._deadline(deadline)):
            page = self.events.poll(after=after, limit=limit)
        return {"events": page.events, "high_watermark": page.high_watermark}

    def reflection_status(self, principal: Caller, order_id: int, *,
                          deadline: float | None = None) -> dict:
        _authorize(principal, "reflection_status")
        with self._ops_lane(self._deadline(deadline)):
            return self._reflection_status(order_id)

    def _reflection_status(self, order_id: int) -> dict:
        row = self._conn.execute("SELECT status FROM orders WHERE id=?", (order_id,)).fetchone()
        if row is None:
            raise OpsError(ErrorCode.NOT_FOUND)
        attempt = self._conn.execute(
            "SELECT attempts,last_attempt_at FROM reflection_attempts WHERE order_id=?",
            (order_id,)).fetchone()
        reflection = self._conn.execute(
            "SELECT 1 FROM reflections WHERE order_id=?", (order_id,)).fetchone()
        return {"order_id": order_id, "status": row["status"],
                "reflected": reflection is not None,
                "attempts": 0 if attempt is None else attempt["attempts"],
                "last_attempt_at": None if attempt is None else attempt["last_attempt_at"]}

    def get_job(self, principal: Caller, job_id: str, *,
                asserted_actor: str | None = None) -> dict:
        _authorize(principal, "job_get")
        actor = _actor(principal, asserted_actor, required=True)
        self.jobs.check_owner(job_id, principal, actor)
        return self._job_view(self.jobs.get(job_id, principal, actor))

    def _job_view(self, job: Job) -> dict:
        result = dict(job.result) if job.result is not None else None
        if job.repeat and result is not None:
            started_mono = job.started_mono if job.started_mono is not None else job.created_mono
            ended_mono = job.terminal_mono if job.terminal_mono is not None else self._monotonic()
            result["elapsed_sec"] = max(0, int(ended_mono - started_mono))
        return {"id": job.id, "kind": job.kind, "state": job.state.value,
                "result": result,
                "result_code": job.error_code}

    # ------------------------------------------------------- sync mutations

    def show_policy(self, principal: Caller, *, deadline: float | None = None) -> dict:
        _authorize(principal, "policy_show")
        deadline = self._deadline(deadline)
        try:
            with self._ops_lane(deadline):
                return self._show_policy()
        except BaseException as exc:
            code = self._map_exception(exc)
            if code is None or isinstance(exc, OpsError):
                raise
            raise OpsError(code) from None

    def _show_policy(self) -> dict:
        rows = self._conn.execute(
            "SELECT id,created_at,directive FROM ops_policies ORDER BY id").fetchall()
        managed = [{"id": int(row["id"]), "created_at": row["created_at"],
                    "directive": row["directive"]} for row in rows]
        unmanaged = ([] if self._policy_path is None else [
            {"line": line, "directive": directive, "removable": False}
            for line, directive in unmanaged_policy_lines(self._policy_path)
        ])
        listed_managed = managed[:POLICY_SHOW_LIMIT]
        remaining = POLICY_SHOW_LIMIT - len(listed_managed)
        listed_unmanaged = unmanaged[:remaining]
        projection = (inspect_policy_file(self._conn, self._policy_path)
                      if self._policy_path is not None else None)
        return {"managed": listed_managed, "unmanaged": listed_unmanaged,
                "limit": POLICY_SHOW_LIMIT,
                "has_more": len(managed) + len(unmanaged) > POLICY_SHOW_LIMIT,
                "projection": {"status": projection.status if projection else "ok",
                               "reasons": list(projection.reasons) if projection else []}}

    def _reconcile_policy(self) -> bool:
        if self._policy_path is None:
            return False
        return reconcile_policy_file(self._conn, self._policy_path)

    def _reconcile_before_policy_mutation(self) -> None:
        if self._reconcile_policy():
            self._activity("SYSTEM", "policy_reconciled", "")

    def add_policy(self, principal: Caller, idempotency_key: str, text: str, *,
                   deadline: float | None = None) -> dict:
        """canonical record を正にして policy file を毎回再生成する。"""
        _authorize(principal, "policy")
        if not isinstance(text, str) or not text.strip() or len(text) > POLICY_TEXT_LIMIT:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)

        def action(_deadline: float, accepted: AcceptedRequest) -> dict:
            self._reconcile_before_policy_mutation()
            request_id = accepted.request_id
            insert_policy(self._conn, text, request_id=request_id, now=self._wall_clock())
            try:
                self._regenerate_policy()
            except Exception as exc:
                raise PolicyProjectionUnknown() from exc
            # 既存運用との互換で、policy_added だけは先頭 200 文字を残す (§8 の例外)。
            self._activity("SYSTEM", "policy_added", text[:200])
            return {"id": request_id}

        return self._mutate(principal, ENDPOINTS["policy"], {"text": text}, "policy", action,
                            key=idempotency_key, deadline=deadline)

    def remove_policy(self, principal: Caller, idempotency_key: str, identifier: int, *,
                      deadline: float | None = None) -> dict:
        _authorize(principal, "policy_remove")
        if type(identifier) is not int or identifier < 1:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)

        def action(_deadline: float, _accepted: AcceptedRequest) -> dict:
            self._reconcile_before_policy_mutation()
            if self._conn.execute("SELECT 1 FROM ops_policies WHERE id=?",
                                  (identifier,)).fetchone() is None:
                raise OpsError(ErrorCode.NOT_FOUND)
            cursor = self._conn.execute("DELETE FROM ops_policies WHERE id=?", (identifier,))
            if cursor.rowcount != 1:
                self._conn.rollback()
                raise OpsError(ErrorCode.NOT_FOUND)
            self._conn.commit()
            try:
                self._regenerate_policy()
            except Exception as exc:
                raise PolicyProjectionUnknown() from exc
            self._activity("SYSTEM", "policy_removed", f"id={identifier}")
            return {"id": identifier}

        return self._mutate(principal, ENDPOINTS["policy_remove"], {"id": identifier}, str(identifier), action,
                            key=idempotency_key, deadline=deadline)

    def reconcile_policy(self, principal: Caller, idempotency_key: str, *,
                         deadline: float | None = None) -> dict:
        _authorize(principal, "policy_reconcile")

        def action(_deadline: float, _accepted: AcceptedRequest) -> dict:
            try:
                changed = self._reconcile_policy()
            except MigrationRecordUnknown as exc:
                raise PolicyProjectionUnknown() from exc
            try:
                projection = (inspect_policy_file(self._conn, self._policy_path)
                              if self._policy_path is not None else None)
            except BaseException as exc:
                raise PolicyProjectionUnknown() from exc
            if changed:
                self._activity("SYSTEM", "policy_reconciled", "")
            return {"changed": changed,
                    "projection": {"status": projection.status if projection else "ok",
                                   "reasons": list(projection.reasons) if projection else []}}

        return self._mutate(principal, ENDPOINTS["policy_reconcile"], {}, "policy", action,
                            key=idempotency_key, deadline=deadline)

    def regenerate_policy(self) -> None:
        """起動時などに canonical record から policy file を作り直す。"""
        with self._ops_lane(self._deadline(None)):
            self._reconcile_policy()

    def _regenerate_policy(self) -> None:
        if self._policy_path is None:
            return
        regenerate_policy_file(self._conn, self._policy_path)

    def add_backlog(self, principal: Caller, idempotency_key: str, idea: str, *,
                    deadline: float | None = None) -> dict:
        _authorize(principal, "backlog_add")
        if not isinstance(idea, str) or not 1 <= len(idea) <= 2000 or not idea.strip():
            raise OpsError(ErrorCode.INVALID_ARGUMENT)

        def action(_deadline: float, _accepted: AcceptedRequest) -> dict:
            from agentic_fx.store import backlog
            return {"id": backlog.add(self._conn, idea, "user", self._wall_clock())}

        return self._mutate(principal, ENDPOINTS["backlog_add"], {"idea": idea}, "backlog",
                            action, key=idempotency_key, deadline=deadline)

    def transition_backlog(self, principal: Caller, backlog_id: int, action_name: str, *,
                           deadline: float | None = None) -> dict:
        # 遷移名から endpoint を決めないと認可の scope を表から引けない。
        if not isinstance(action_name, str) or action_name not in _BACKLOG_TRANSITIONS:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        _authorize(principal, f"backlog_{action_name}")
        if type(backlog_id) is not int:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        allowed, target, result = _BACKLOG_TRANSITIONS[action_name]

        def action(_deadline: float, _accepted: AcceptedRequest) -> dict:
            from agentic_fx.store import backlog
            now = self._wall_clock()
            # note からの reopen は従来どおり human_reopened として区別する。
            changed = action_name == "reopen" and backlog.transition(
                self._conn, backlog_id, allowed_from=("note",), target=target,
                last_result="human_reopened", now=now)
            if not changed and not backlog.transition(
                    self._conn, backlog_id, allowed_from=allowed, target=target,
                    last_result=result, now=now):
                row = self._conn.execute(
                    "SELECT 1 FROM improvement_backlog WHERE id=?", (backlog_id,)).fetchone()
                raise OpsError(ErrorCode.INVALID_STATE if row is not None
                               else ErrorCode.NOT_FOUND)
            return {"id": backlog_id, "status": target}

        return self._mutate(principal, ENDPOINTS[f"backlog_{action_name}"],
                            {"id": backlog_id}, f"backlog:{backlog_id}", action,
                            deadline=deadline)

    def retry_reflection(self, principal: Caller, idempotency_key: str, order_id: int,
                         *, expected_attempts: int, expected_last_attempt_at: str | None,
                         deadline: float | None = None) -> dict:
        """試行記録の識別子が台帳の現在値と一致するときだけ clear する。"""
        _authorize(principal, "reflection_retry")
        if type(order_id) is not int or type(expected_attempts) is not int \
                or expected_attempts < 0 \
                or not (expected_last_attempt_at is None
                        or isinstance(expected_last_attempt_at, str)) \
                or (expected_attempts == 0) != (expected_last_attempt_at is None):
            raise OpsError(ErrorCode.INVALID_ARGUMENT)

        def action(_deadline: float, _accepted: AcceptedRequest) -> dict:
            current = self._reflection_status(order_id)
            if current["status"] != "closed" or current["reflected"]:
                raise OpsError(ErrorCode.INVALID_STATE)
            if (current["attempts"], current["last_attempt_at"]) != (
                    expected_attempts, expected_last_attempt_at):
                raise OpsError(ErrorCode.ATTEMPT_CHANGED)
            if expected_attempts:
                cur = self._conn.execute(
                    "DELETE FROM reflection_attempts WHERE order_id=? AND attempts=? "
                    "AND last_attempt_at=?",
                    (order_id, expected_attempts, expected_last_attempt_at))
                if cur.rowcount != 1:
                    self._conn.rollback()
                    raise OpsError(ErrorCode.ATTEMPT_CHANGED)
                self._conn.commit()
            return {"order_id": order_id, "requeued": True}

        return self._mutate(
            principal, ENDPOINTS["reflection_retry"],
            {"order_id": order_id, "expected_attempts": expected_attempts,
             "expected_last_attempt_at": expected_last_attempt_at},
            f"reflection:{order_id}", action, key=idempotency_key, deadline=deadline)

    def reset_kill_switch(self, principal: Caller, expected_generation: int, *,
                          deadline: float | None = None) -> dict:
        _authorize(principal, "killswitch_reset")
        if type(expected_generation) is not int or expected_generation < 0:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)

        def action(deadline_: float, _accepted: AcceptedRequest) -> dict:
            from agentic_fx.store.state import (GenerationMismatch, NotLatched,
                                                ResetNotApplied, StateUncertain)
            if self.record_only:
                raise OpsError(ErrorCode.INVALID_STATE, detail="record_only")
            if self._state_store is None:
                raise OpsError(ErrorCode.INVALID_STATE)
            notices = _NoticeRun()
            try:
                self._guard_step(notices, lambda: self._current_state(deadline_))
                try:
                    state = self._state_store.reset_kill_switch(
                        expected_generation, deadline=self._foreign(deadline_),
                        stop_event=self.stop_event)
                except GenerationMismatch:
                    raise OpsError(ErrorCode.GENERATION_MISMATCH) from None
                except NotLatched:
                    raise OpsError(ErrorCode.NOT_LATCHED) from None
                except StateUncertain:
                    raise OpsError(ErrorCode.INVALID_STATE) from None
                except ResetNotApplied:
                    # 保存に失敗してラッチは残った。解除は適用されていない。
                    raise OpsError(ErrorCode.UNAVAILABLE) from None
                self._guard_step(notices, lambda: state)
                self._guard_step(notices, lambda: self._current_state(deadline_))
            finally:
                self._finish_notices(notices)
            return {"latched": state.kill_switch_latched,
                    "generation": state.kill_switch_generation}

        return self._mutate(principal, ENDPOINTS["killswitch_reset"],
                            {"expected_generation": expected_generation}, "killswitch",
                            action, deadline=deadline)

    def cancel_job(self, principal: Caller, job_id: str, *,
                   deadline: float | None = None, asserted_actor: str | None = None) -> dict:
        _authorize(principal, "job_cancel")
        actor = _actor(principal, asserted_actor, required=True)
        if not isinstance(job_id, str) or not job_id:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        # 申告主体の不一致は受理前に断る (監査行を作らない)。照合は registry の一か所。
        # 参照は 1 回だけ取る。後で別の指示の job に替わっても、頼まれた job と指示だけを止める
        current = self._directive_job
        if (current is None or current[0].id != job_id
                or principal not in (Principal.OPERATOR, Principal.APPROVER)):
            current = None
            self.jobs.check_owner(job_id, principal, actor)

        def action(_deadline: float, _accepted: AcceptedRequest) -> dict:
            if current is not None:
                directive_job, _requested, directive_id = current
                # 監理が始めた改善も、利用者は端末から止められる。続きも始まらないよう指示ごと終える
                self._cancel_directive_of(directive_job, directive_id)
                return {"id": directive_job.id, "state": directive_job.state.value,
                        "stop_requested": bool(
                            (directive_job.result or {}).get("stop_requested"))}
            job = self.jobs.cancel(job_id, principal, actor)
            if job.state is JobState.CANCELLED and job.audit_id is not None:
                self._finish_job_audit(job, self.audit, self.events)
            if job.state is not JobState.RUNNING:
                # 走行中の繰り返し job は停止を要求しただけで、state は変わらない。
                self._job_event(job, self.events)
            response = {"id": job.id, "state": job.state.value}
            if job.repeat:
                response["stop_requested"] = bool((job.result or {}).get("stop_requested"))
            return response

        return self._mutate(principal, ENDPOINTS["job_cancel"], {"job_id": job_id},
                            f"job:{job_id}", action, deadline=deadline,
                            asserted_actor=actor)

    def _guard_event(self, guard_kind: str, state: str, generation: int | None) -> None:
        self.events.emit_best_effort("guard_state_changed", "instance", {
            "guard_kind": guard_kind, "state": state, "generation": generation})

    # ------------------------------------------------ kill switch の通知 sweep

    def _current_state(self, deadline: float | None = None):
        """marker を投影した現 state (利用者へ示す安全側の値)。期限は要求の期限に従う。"""
        if self._state_store is None:
            raise RuntimeError("guard_state_unavailable")
        return self._state_store.load(deadline=self._foreign(self._deadline(deadline)),
                                      stop_event=self.stop_event)

    def _guard_step(self, run: _NoticeRun, get_state: Callable[[], object]) -> int:
        """通知専用の 1 段。出した event の件数を返す。失敗は記録だけで、呼び出し元の操作へ伝えない。"""
        try:
            return self._sweep_kill_switch(get_state())
        except Exception:  # noqa: BLE001 -- 通知の失敗で mutation の結果を変えない
            run.failed = True
            with contextlib.suppress(Exception):
                self._conn.rollback()
            return 0

    @staticmethod
    def _finish_notices(run: _NoticeRun) -> None:
        if run.failed:
            _log.warning("guard_notice_deferred")

    def _sweep_kill_switch(self, state) -> int:
        """lane の中で 1 つの state を照合し、欠けた event を最大 1 件出す。

        kill switch の guard_state_changed を INSERT するのはここだけ。"""
        global _backfill_skip_logged
        if not self._lane_owned():
            raise GuardLaneNotHeld()
        emit_state, generation, skipped = plan_kill_switch_notice(self._conn, state)
        if skipped:
            with _backfill_skip_lock:
                first, _backfill_skip_logged = not _backfill_skip_logged, True
            if first:
                _log.warning("guard_notice_backfill_skipped")
        if emit_state is None:
            return 0
        floor = _parse_utc(state.kill_switch_latched_at)
        event_id = self.events.emit_best_effort(
            "guard_state_changed", "instance",
            {"guard_kind": "kill_switch", "state": emit_state, "generation": generation},
            not_before=floor)
        if event_id is None:
            raise _GuardNoticeFailed()
        return 1

    def _guard_notices_in_lane(self, after=None) -> int:
        if not self._lane_owned():
            raise GuardLaneNotHeld()
        if self._state_store is None:
            return 0
        notices = _NoticeRun()
        emitted = 0
        if after is not None:
            emitted += self._guard_step(notices, lambda: after)
        emitted += self._guard_step(notices, self._current_state)
        self._finish_notices(notices)
        return emitted

    @staticmethod
    def _utc_or_none(value: object) -> datetime | None:
        return _parse_utc(value)

    def _paper_dd_trip_notices_in_lane(self) -> None:
        """台帳の作動のうち event が無いものを、古い順に 1 件ずつ 1 つの txn で出す。

        存在確認と INSERT は BEGIN IMMEDIATE の中。失敗は未通知のまま次の sweep で再試行する。
        台帳は更新しない (通知済みかどうかは event 側で判定する)。"""
        if not self._lane_owned():
            raise GuardLaneNotHeld()
        for trip_id, tripped_at in events_mod.unnotified_paper_dd_trips(self._conn):
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                if not events_mod.paper_dd_trip_event_exists(self._conn, trip_id):
                    self.events.insert(
                        "guard_state_changed", "instance",
                        {"guard_kind": events_mod.PAPER_DD_GUARD_KIND, "state": "tripped",
                         "generation": trip_id},
                        not_before=self._utc_or_none(tripped_at))
                self._conn.commit()
            except Exception:  # noqa: BLE001 -- 通知の失敗で取引・他の通知を止めない
                with contextlib.suppress(Exception):
                    self._conn.rollback()
                _log.warning("paper_dd_notice_deferred")
                return

    def _paper_dd_health_notices_in_lane(self) -> None:
        """口座記録の故障・回復の遷移を古い順に event にする。

        保存できた分だけ消費し、失敗した遷移は残して次の sweep で再試行する
        (口座 health と取引可否には触れない)。"""
        health = self._paper_dd_health
        if health is None:
            return
        for pending in health.pending_events():
            event_id = self.events.emit_best_effort(
                "service_health_changed", "instance",
                {"component_code": events_mod.PAPER_ACCOUNT_RECORD_COMPONENT,
                 "health_code": pending["code"]},
                not_before=self._utc_or_none(pending["at"]))
            if event_id is None:
                _log.warning("paper_dd_notice_deferred")
                return
            health.ack_event(pending["seq"])

    def _app_state_unavailable(self) -> bool:
        """状態ファイルを読めていない観測か。観測前・未配線は偽 (故障とは見ない)。"""
        health = self._app_state_health
        return health is not None and health.value in (MISSING, UNREADABLE)

    def _app_state_notices_in_lane(self) -> None:
        """状態ファイルの観測値と、最新の永続 event を比べ、食い違うときだけ 1 件出す。

        故障で最新が failed でなければ failed、ok で最新が failed なら ok。保存に失敗すれば
        最新は変わらないので次の周期で再試行され、再起動をまたいでも同じ規則で足りる。
        最新の event を読めなかった周期は見送る (「event なし」にしない)。観測は変えない。"""
        health = self._app_state_health
        if health is None:
            return
        value = health.value
        if value == UNOBSERVED:
            return
        want = "ok" if value == APP_STATE_OK else "failed"
        last = events_mod.last_app_state_health(self._conn)
        if last == want or (want == "ok" and last != "failed"):
            return
        event_id = self.events.emit_best_effort(
            "service_health_changed", "instance",
            {"component_code": events_mod.APP_STATE_COMPONENT, "health_code": want})
        if event_id is None:
            _log.warning("app_state_notice_deferred")

    def _datafeed_notices_in_lane(self) -> None:
        """データの停止・再開待ちの記録を event にする。最初の 1 回 (起動) は先に補完する。

        補完と回収は別の try。失敗しても他の通知・状態更新・保護処理を止めず、記録は次の tick で再試行する。"""
        now = _aware(self._wall_clock()).astimezone(timezone.utc)
        if not self._datafeed_supplemented:
            try:
                notice_sweep.supplement(
                    self._conn, now, snapshot=self._datafeed_snapshot,
                    enabled_hint=self._datafeed_built_at)
                self._datafeed_supplemented = True
            except Exception:  # noqa: BLE001
                _log.warning("datafeed_notice_deferred")
                with contextlib.suppress(Exception):
                    self._conn.rollback()
        try:
            notice_sweep.sweep(self._conn, self.events, now, retries=self._datafeed_retries,
                               enabled_hint=self._datafeed_built_at)
        except Exception:  # noqa: BLE001
            _log.warning("datafeed_notice_deferred")
            with contextlib.suppress(Exception):
                self._conn.rollback()

    def emit_pending_notices(self, *, improve_enabled: bool) -> None:
        """起動時と scheduler の tick ごとに、改善通知・kill switch 通知・データの停止通知を
        1 回の lane 取得で回す。

        それぞれ別々の try に入れ、1 つの例外や無効設定で他を飛ばさない。"""
        try:
            with self._ops_lane(self._deadline(None)):
                if improve_enabled:
                    try:
                        self._emit_pending_improve_notices()
                    except Exception:  # noqa: BLE001
                        _log.error("improve_notice_skipped reason=outbox_failed")
                        with contextlib.suppress(Exception):
                            self._conn.rollback()
                try:
                    decision_notices.sweep(self._conn, self.events, _aware(self._wall_clock()))
                except Exception:  # noqa: BLE001
                    _log.warning("decision_notice_deferred")
                    with contextlib.suppress(Exception):
                        self._conn.rollback()
                try:
                    self._app_state_notices_in_lane()
                except Exception:  # noqa: BLE001
                    _log.warning("app_state_notice_deferred")
                    with contextlib.suppress(Exception):
                        self._conn.rollback()
                # 状態ファイルが読めない間は kill switch の照合も読めないので飛ばす
                # (毎周期の保留の記録を出さない)。
                if not self._app_state_unavailable():
                    try:
                        self._guard_notices_in_lane()
                    except Exception:  # noqa: BLE001
                        _log.warning("guard_notice_deferred")
                if self._datafeed_notices:
                    try:
                        self._datafeed_notices_in_lane()
                    except Exception:
                        _log.warning("datafeed_notice_deferred")
                for deferred, step in (
                        ("request_expiry_deferred",
                         lambda: self._expire_requests(self._conn, self.events)),
                        ("request_recovery_deferred", self._recover_requests_in_lane),
                        ("request_notice_deferred", self._announce_requests_in_lane),
                        ("request_policy_file_deferred", self._retry_policy_file_in_lane)):
                    try:
                        step()
                    except Exception:  # noqa: BLE001
                        _log.warning(deferred)
                        with contextlib.suppress(Exception):
                            self._conn.rollback()
                try:
                    order_uncertainty_notices.sweep(
                        self._conn, self.events, _aware(self._wall_clock()),
                        retries=self._order_uncertainty_retries)
                except Exception:
                    _log.warning("order_uncertainty_notice_deferred")
                for step in (self._paper_dd_trip_notices_in_lane,
                             self._paper_dd_health_notices_in_lane):
                    try:
                        step()
                    except Exception:  # noqa: BLE001
                        _log.warning("paper_dd_notice_deferred")
        except OpsError:
            _log.warning("guard_notice_deferred")
            return  # lane が空かなかった。次の周期に回す
        except GuardLaneReentry:
            raise
        except Exception:  # noqa: BLE001
            _log.warning("guard_notice_deferred")

    # ------------------------------------------------------- 改善の指示

    def supervise_improve(self, principal: Caller, *, history: bool = False, before: int | None = None, deadline: float | None = None) -> dict:
        _authorize(principal, "supervise_improve")
        if not supervise_view.valid_history_args(history, before):
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        deadline = self._deadline(deadline)
        with self._supervise_slot():
            if history:
                build = functools.partial(supervise_view.history, before=before)
                return {"fetched_at": _aware(self._wall_clock()).isoformat(), **supervise_view.read(self._db_path, self._interrupt_at(deadline), build)}
            view = self._improve_directive_view(deadline)
            directive = view.get("directive")
            now = _aware(self._wall_clock())
            if (directive is None or directive["state"] != improve_directives.ACTIVE
                    or now < datetime.fromisoformat(directive["deadline_at"])):
                return view
            # 誰も回を始めないまま期限を過ぎた指示は、読むときに終える。書けなければ次に任せる
            try:
                with self._ops_lane(deadline):
                    with improve_directives.transaction(self._conn):
                        self._expire_directive(now)
            except OpsError:
                _log.warning("improve_directive_expiry_deferred")
                return view
            return self._improve_directive_view(deadline)

    def _improve_directive_view(self, deadline: float) -> dict:
        fetched_at = _aware(self._wall_clock())
        build = functools.partial(supervise_view.improve, now=fetched_at, settings=self._settings)
        stored = supervise_view.read(self._db_path, self._interrupt_at(deadline), build)
        if "reason" in stored:
            return {"fetched_at": fetched_at.isoformat(), **stored}
        current = self._directive_job
        running = current is not None and self.jobs.is_active(current[0])
        return {"fetched_at": fetched_at.isoformat(), **stored, "running": running,
                "requested_runs": current[1] if running else None,
                "last_stop_reason": (None if current is None or running
                                     else (current[0].result or {}).get("stop_reason"))}

    def supervise_improve_write(self, principal: Caller, idempotency_key: str, body: dict, *,
                                deadline: float | None = None) -> dict:
        _authorize(principal, "supervise_improve_write")
        # 形・範囲・秘密の検査は受理の前。断った本文は監査にも log にも残らない。
        request = _parse_directive_request(body, _aware(self._wall_clock()))
        deadline = self._deadline(deadline)
        choice_reason = (None if request.backend is None
                         else self._choice_refusal(request, deadline))
        # 監査の本文 (digest) に補足は入れない。有無だけを写す。
        recorded = {k: v for k, v in body.items() if k != "note"}
        if "note" in body:
            recorded["has_note"] = True

        def action(deadline: float, _accepted: AcceptedRequest) -> dict:
            reason, launch = self._apply_directive_request(request, choice_reason)
            if launch is not None:
                # 記録した指示は、応答用の読取が失敗しても走らせる
                self._start_directive_job(principal, *launch)
            response = {"applied": reason is None, "reason": reason,
                        "state": self._improve_directive_view(deadline)}
            if launch is not None:
                response["state"].update(running=True, requested_runs=launch[1])
            return response

        return self._mutate(principal, ENDPOINTS["supervise_improve_write"], recorded,
                            "improve_directive", action, key=idempotency_key, deadline=deadline)

    def _choice_refusal(self, request: "_DirectiveRequest", deadline: float) -> str | None:
        """選んだ backend とモデルを断る理由。一覧の取得を待つので、列に入る前に呼ぶ。"""
        from agentic_fx.setup import checks

        settings, view = self._settings, self._settings_view
        if settings is None or view is None:
            raise OpsError(ErrorCode.INVALID_STATE)
        backend, model = request.backend, request.model
        if checks.model_availability(backend, model, listing=None).reason == "external_model":
            return "external_model"
        if backend == "opencode":
            if not settings.improve.llama_swap_verified:
                return "opencode_unverified"
            if not improve_choice.opencode_endpoint_matches(settings):
                return "opencode_endpoint"
        if not improve_choice.market_allows(settings, backend, _aware(self._wall_clock()),
                                            checked=False):
            return "market_open"
        # 一覧の待ちで期限を使い切ると、その後の記録が間に合わない
        wait_sec = max(0.0, deadline - self._monotonic()) / 2
        if view.model_availability(backend, model, wait_sec=wait_sec).status == "unavailable":
            return "model_not_found"
        return None

    def _apply_directive_request(self, request: "_DirectiveRequest",
                                 choice_reason: str | None = None) -> tuple:
        """照合と記録を 1 つの transaction で行う。戻りは (断る理由, 走らせる job の材料)。"""
        conn = self._conn
        now = _aware(self._wall_clock())
        with improve_directives.transaction(conn):
            self._expire_directive(now)
            if request.seq != improve_directives.seq(conn):
                return "seq_mismatch", None
            latest = improve_directives.latest(conn)
            active = latest is not None and latest["state"] == improve_directives.ACTIVE
            if request.action == "start":
                if active:
                    return "active_directive_exists", None
            elif not active:
                return ("no_active_directive" if latest is None else "directive_ended"), None
            if choice_reason is not None:
                return choice_reason, None
            if (request.action == "continue"
                    and latest["check_failures"] >= improve_directives.CHECK_FAILURE_LIMIT):
                return "check_limit", None
            if request.action == "cancel":
                improve_directives.cancel(conn, latest["id"], now)
                if self._directive_job is not None:
                    self.jobs.request_stop(self._directive_job[0])
                return None, None
            if self._improve_supervisor is None:
                raise OpsError(ErrorCode.INVALID_STATE)
            if self.jobs.has_active("improve") or improve_directives.has_open_run(conn):
                return "improve_running", None
            if request.action == "start":
                directive_id = improve_directives.create(
                    conn, objective=request.objective, deadline_at=request.deadline_at,
                    max_runs=request.max_runs, now=now, backend=request.backend,
                    model=request.model, idle_limit=request.idle_limit)
                objective, remaining = request.objective, request.max_runs
            else:
                directive_id, objective = latest["id"], latest["objective"]
                remaining = (None if latest["max_runs"] is None else latest["max_runs"]
                             - len(improve_directives.runs(conn, directive_id)))
            comment = objective
            if request.note is not None:
                comment = f"{objective}{_NOTE_SEPARATOR}{request.note}"
            # 目的と補足を合わせて一時指示の上限に収める。切り詰めずに断る。
            if len(comment) > ir.COMMENT_MAX_CHARS:
                raise OpsError(ErrorCode.INVALID_ARGUMENT)
        # この呼び出しの回数。None は指示が終わるまで。どちらでも次の回を始めるのは呼び出しから
        # 24 時間まで (走行中の回は最後まで走る) で、残った指示は continue で続ける
        limit = min((n for n in (request.runs, remaining) if n is not None), default=None)
        return None, (directive_id, request.runs, limit, comment)

    def _cancel_directive_of(self, job: Job, directive_id: int) -> None:
        if not self.jobs.is_active(job):
            return
        now = _aware(self._wall_clock())
        with improve_directives.transaction(self._conn):
            improve_directives.cancel(self._conn, directive_id, now)
        self.jobs.request_stop(job)

    def _expire_directive(self, now: datetime) -> None:
        """transaction の中で呼ぶ。終わった指示の job は、順番待ちのまま枠を塞がないよう止める。"""
        improve_directives.expire(self._conn, now)
        latest = improve_directives.latest(self._conn)
        if (self._directive_job is not None and latest is not None
                and latest["state"] != improve_directives.ACTIVE):
            self.jobs.request_stop(self._directive_job[0])

    def _start_directive_job(self, principal: Caller, directive_id: int,
                             requested: int | None, max_runs: int | None,
                             comment: str) -> None:
        """今の繰り返しと同じ job の枠で、関所を付けて走らせる。"""
        gate = DirectiveGate(
            directive_id=directive_id, db_path=self._db_path,
            clock=SimpleNamespace(now=lambda: _aware(self._wall_clock())))
        job = self._enqueue_repeat(
            principal, None, new_job_id(), None, None, max_runs, ir.CommentHolder(comment),
            self._monotonic(), self._wall_clock(), gate=gate)
        self._directive_job = (job, requested, directive_id)
        try:
            self._start_thread(job)
        except BaseException:
            self.jobs.finish(job, state=JobState.FAILED,
                             error_code=ErrorCode.INTERNAL.value, result=job.result)
            raise

    # ------------------------------------------------------- 依頼

    def _emit_request(self, conn, events: EventStore, request_id: int) -> None:
        row = supervise_requests.get(conn, request_id)
        events.emit_best_effort("request_state_changed", f"request:{request_id}", {
            "kind": row["kind"], "state": row["state"], "origin": row["origin"]})

    def _expire_requests(self, conn, events: EventStore) -> None:
        now = _aware(self._wall_clock())
        if not supervise_requests.has_due(conn, now):
            return
        with supervise_requests.transaction(conn):
            expired = supervise_requests.expire(conn, now)
        for request_id in expired:
            self._emit_request(conn, events, request_id)

    def _recover_requests_in_lane(self) -> None:
        """起動時に決められなかった、前の process の実行中の依頼をもう一度決める。"""
        for request_id in change_requests.recover(
                self._conn, _aware(self._wall_clock()), self._started_requests):
            self._emit_request(self._conn, self.events, request_id)
        if self._settings_apply is not None:
            self._settings_apply.flush(self._conn)

    def _announce_requests_in_lane(self) -> None:
        """作成の commit と event の間で落ちた待ちの依頼を知らせる。

        bot は依頼を一覧できず、event で番号を知る。"""
        waiting = supervise_requests.waiting_ids(self._conn)
        self._announced_requests.intersection_update(waiting)
        for request_id in waiting:
            if request_id in self._announced_requests:
                continue
            change_requests.announce_waiting(self._conn, self.events, request_id)
            self._announced_requests.add(request_id)

    def _retry_policy_file_in_lane(self) -> None:
        self._write_policy_file_of_requests(self._conn, self._reconcile_policy)

    @staticmethod
    def _write_policy_file_of_requests(conn, write: Callable[[], object]) -> None:
        """反映待ちの依頼があれば方針の file を作り直し、できたら反映済みにする。"""
        # 番号は作り直す前に読む。後から決まった依頼を、書いていないのに反映済みにしない
        pending = supervise_requests.file_pending_ids(conn)
        if not pending:
            return
        write()
        with supervise_requests.transaction(conn):
            supervise_requests.mark_file_written(conn, pending)

    def _emit_if_expired(self, conn, events: EventStore, request_id: int) -> None:
        """決定や取下げの途中で期限切れになった依頼を知らせる。"""
        if (supervise_requests.get(conn, request_id)["state"] == supervise_requests.EXPIRED
                and not events_mod.request_state_announced(
                    conn, request_id, supervise_requests.EXPIRED)):
            self._emit_request(conn, events, request_id)

    def _read_requests(self, deadline: float | None, build: Callable[[], dict]) -> dict:
        deadline = self._deadline(deadline)
        try:
            with self._ops_lane(deadline):
                self._expire_requests(self._conn, self.events)
                return build()
        except BaseException as exc:
            code = self._map_exception(exc)
            if code is None or isinstance(exc, OpsError):
                raise
            raise OpsError(code) from None

    def _request_row(self, conn, request_id: int):
        row = supervise_requests.get(conn, request_id)
        if row is None:
            raise OpsError(ErrorCode.NOT_FOUND)
        return row

    def request_list(self, principal: Caller, *, deadline: float | None = None) -> dict:
        _authorize(principal, "request_list")
        return self._read_requests(deadline, lambda: {
            "items": [change_requests.public(row)
                      for row in supervise_requests.listing(self._conn)],
            "waiting": supervise_requests.waiting_count(self._conn),
            "waiting_limit": supervise_requests.WAITING_LIMIT,
            "checks": self._news_checks()})

    def _news_checks(self) -> list[dict]:
        """直近のニュース源の取得の確認。終わりの語が無く job も動いていなければ中断。"""
        checks = []
        for row in supervise_requests.recent_tasks(
                self._conn, "news_check", _NEWS_CHECKS_SHOWN):
            outcome, reason = row["outcome"], None
            if outcome is None:
                job = self.jobs.lookup(row["job_id"])
                active = job is not None and job.state in (JobState.QUEUED, JobState.RUNNING)
                state = "checking" if active else "interrupted"
            elif outcome == "created":
                state = "created"
            else:
                state, reason = "refused", outcome
            checks.append({"at": row["at"], "job_id": row["job_id"], "state": state,
                           "reason": reason, "request_id": row["request_id"]})
        return checks

    def request_get(self, principal: Caller, request_id: int, *,
                    deadline: float | None = None) -> dict:
        _authorize(principal, "request_get")
        request_id = change_requests.positive_id(request_id)

        def build() -> dict:
            row = self._request_row(self._conn, request_id)
            view = self._request_materials(self._conn, row, self._improve_state_for(row))
            return {**change_requests.public(row),
                    **change_requests.shown_to(principal, row, view)}

        return self._read_requests(deadline, build)

    def attach_settings(self, apply, view) -> None:
        """listener を開く前に呼ぶ。付けない構成では設定の反映の依頼を断る。"""
        self._settings_apply, self._settings_view = apply, view
        with self._ops_lane(self._deadline(None)):
            apply.flush(self._conn)

    def _improve_state_for(self, row) -> tuple[bool, bool] | None:
        """材料に要る改善の状態。書込みの transaction の前に呼ぶ。

        改善は受付の lock を持ったまま DB に書くので、逆の順で待つと互いに進まない。"""
        apply = self._settings_apply
        if apply is None or row["kind"] != supervise_requests.KIND_SETTINGS_APPLY:
            return None
        return apply.improve_state()

    def _request_materials(self, conn, row, improve: tuple[bool, bool] | None = None) -> dict:
        return change_requests.materials(
            conn, self._plugins_root, row, now=_aware(self._wall_clock()), improve=improve)

    def request_create(self, principal: Caller, idempotency_key: str, body: dict, *,
                       deadline: float | None = None) -> dict:
        _authorize(principal, "request_create")
        # 形と秘密の検査は受理の前。監査に残るのは本文の hash だけ。
        request = change_requests.parse(body, _has_secret)
        if request.kind == supervise_requests.KIND_NEWS_SOURCE_ADD:
            return self._request_with_check(
                principal, idempotency_key, body, deadline,
                admit=lambda: self._admit_news_check(request),
                check=lambda job: self._check_and_create(job, request), task="news_check")
        if request.kind == supervise_requests.KIND_SETTINGS_APPLY:
            return self._request_with_check(
                principal, idempotency_key, body, deadline,
                admit=self._admit_settings_check,
                check=lambda job: self._prepare_settings_apply(request))

        def action(_deadline: float, _accepted: AcceptedRequest) -> dict:
            self._expire_requests(self._conn, self.events)
            with supervise_requests.transaction(self._conn):
                reason, request_id = change_requests.register(
                    self._conn, self._plugins_root, request, _aware(self._wall_clock()))
            if reason is None:
                self._emit_request(self._conn, self.events, request_id)
            row = None if request_id is None else supervise_requests.get(self._conn, request_id)
            return {"created": reason is None, "reason": reason,
                    "request": None if row is None else change_requests.public(row)}

        return self._mutate(principal, ENDPOINTS["request_create"], body, "request",
                            action, key=idempotency_key, deadline=deadline)

    # ------------------------------------------------ 検査に時間がかかる依頼

    def _request_with_check(self, principal: Caller, idempotency_key: str, body: dict,
                            deadline: float | None, *, admit: Callable[[], tuple],
                            check: Callable[[Job], dict], task: str | None = None) -> dict:
        """``ask`` と同じ非同期の受付。検査は job の thread が lane の外で行う。
        受けない理由がここで分かるものは、job を作らずにそのまま返す。"""
        endpoint = ENDPOINTS["request_create"]
        self._ensure_accepting()
        deadline = self._deadline(deadline)
        job_id = new_job_id()
        with self._ops_lane(deadline):
            self._ensure_accepting()
            accepted = self._accept(principal, endpoint, body, "request",
                                    key=idempotency_key, job_id=job_id)
            if isinstance(accepted, IdempotencyReplay):
                return self._replay(accepted)
            try:
                reason, existing = admit()
                if reason is None:
                    job = self.jobs.enqueue_single(
                        principal, None, endpoint.code, self._check_action(check),
                        deadline_seconds=self.limits.request_deadline_seconds,
                        busy_code=ErrorCode.MISSION_BUSY, job_id=job_id,
                        audit_id=accepted.audit_id)
                    try:
                        if task is not None:
                            with supervise_requests.transaction(self._conn):
                                supervise_requests.record_task(
                                    self._conn, task, _aware(self._wall_clock()), job_id)
                        self._start_thread(job)
                    except BaseException:
                        # 走らない job が 1 つの枠を塞がないようにする
                        self.jobs.finish(job, state=JobState.FAILED,
                                         error_code=ErrorCode.INTERNAL.value)
                        raise
                    return {"job_id": job.id, "state": job.state.value}
                response = {"created": False, "reason": reason, "request": existing}
            except BaseException as exc:
                code = self._map_exception(exc) or ErrorCode.INTERNAL
                self._terminal(accepted, principal, endpoint, code.value,
                               _error_response(code))
                raise
            self._terminal(accepted, principal, endpoint, "ok", response)
            return response

    def _admit_news_check(self, request: change_requests.NewRequest) -> tuple:
        """lane の中で呼ぶ。戻りは (断る理由, 待っている依頼)。"""
        self._expire_requests(self._conn, self.events)
        if request.refusal is not None:
            return request.refusal, None
        reason, waiting = change_requests.news_refusal(self._conn, request)
        if reason is not None:
            return reason, (None if waiting is None else change_requests.public(
                supervise_requests.get(self._conn, waiting)))
        if (supervise_requests.task_count(self._conn, "news_check", _aware(self._wall_clock()))
                >= TASK_LIMITS["news_check"]):
            return "daily_limit", None
        if self.jobs.has_active("request_create"):
            return "busy", None
        return None, None

    def _check_action(self, check: Callable[[Job], dict]) -> Callable[[Job], dict]:
        def run(job: Job) -> dict:
            try:
                return check(job)
            except Exception as exc:  # noqa: BLE001 -- 文は URL や設定の値を含み得るので残さない
                code = self._map_exception(exc)
                if code is None:
                    _log.warning("request check job failed error=%s", type(exc).__name__)
                raise OpsError(code or ErrorCode.INTERNAL) from None
        return run

    def _check_and_create(self, job: Job, request: change_requests.NewRequest) -> dict:
        # 取得の間は lane も DB の lock も持たない
        found, word, detail = self._check_news(request)
        with self._ops_lane(self._monotonic() + self.limits.ops_lock_wait_seconds):
            # 停止は受付を先に閉じる。始まっていれば何も書かず「中断」と読ませる
            if not self._accepting or self.stop_event.is_set():
                raise OpsError(ErrorCode.UNAVAILABLE)
            conn = self._conn
            self._expire_requests(conn, self.events)
            request_id = None
            with supervise_requests.transaction(conn):
                if word is None:
                    word, _waiting = change_requests.news_refusal(conn, request)
                if word is None:
                    request_id = change_requests.create_news_request(
                        conn, request, found, _aware(self._wall_clock()))
                supervise_requests.finish_task(conn, job.id, word or "created", request_id)
            if request_id is not None:
                self._emit_request(conn, self.events, request_id)
        return {"created": request_id is not None, "reason": word, "detail": detail,
                "request_id": request_id}

    def _admit_settings_check(self) -> tuple:
        """lane の中で呼ぶ。DB だけで分かる断る理由を、検査の前に返す。"""
        self._expire_requests(self._conn, self.events)
        if self._settings_apply is None:
            return "not_under_systemd", None
        reason, existing = settings_requests.admission_refusal(
            self._conn, _aware(self._wall_clock()))
        if reason is None and self.jobs.has_active("request_create"):
            reason = "busy"
        return reason, (None if existing is None else change_requests.public(
            supervise_requests.get(self._conn, existing)))

    def _prepare_settings_apply(self, request: change_requests.NewRequest) -> dict:
        """候補の検査は lane の外で行い、作る直前に短い transaction で前提を照合する。"""
        apply = self._settings_apply
        request_id = None
        try:
            with self._ops_lane(self._monotonic() + self.limits.ops_lock_wait_seconds):
                pairs = settings_requests.open_pairs(self._conn)
            prepared = apply.prepare(request.changes, pairs)
            with self._ops_lane(self._monotonic() + self.limits.ops_lock_wait_seconds):
                if not self._accepting or self.stop_event.is_set():
                    raise OpsError(ErrorCode.UNAVAILABLE)
                conn = self._conn
                self._expire_requests(conn, self.events)
                with supervise_requests.transaction(conn):
                    request_id = settings_requests.create(
                        conn, prepared, request.reason, running=apply.running,
                        root=apply.root, now=_aware(self._wall_clock()))
                self._emit_request(conn, self.events, request_id)
        except settings_requests.Refused as refused:
            if self.stop_event.is_set():
                raise OpsError(ErrorCode.UNAVAILABLE) from None
            return {"created": False, "reason": refused.reason, "detail": refused.detail,
                    "request_id": None}
        return {"created": True, "reason": None, "detail": {}, "request_id": request_id}

    def _check_news(self, request: change_requests.NewRequest) -> tuple:
        """戻りは (確認の結果, 断る語, 取得できない理由の固定語)。"""
        from agentic_fx.datafeed import guarded_fetch, news_probe
        fixed = {news_probe.REASON_TIMEOUT, news_probe.REASON_CONNECT, news_probe.REASON_OTHER,
                 "公開の宛先ではありません"}
        try:
            found = guarded_fetch.check_source(request.fetcher, request.url, request.name)
        except guarded_fetch.GuardedFetchError as exc:
            word = exc.code if exc.code in _FETCH_CODES else "fetch_failed"
            detail = exc.reason
        except Exception as exc:  # noqa: BLE001
            _log.warning("news check failed error=%s", type(exc).__name__)
            word, detail = "fetch_failed", news_probe.REASON_OTHER
        else:
            return found, (None if found.articles > 0 else "no_articles"), None
        if not isinstance(detail, str) or not (
                detail in fixed or _HTTP_REASON.fullmatch(detail)):
            detail = news_probe.REASON_OTHER
        return None, word, detail

    def request_withdraw(self, principal: Caller, idempotency_key: str, request_id: int, *,
                         deadline: float | None = None) -> dict:
        _authorize(principal, "request_withdraw")
        request_id = change_requests.positive_id(request_id)

        def action(_deadline: float, _accepted: AcceptedRequest) -> dict:
            self._expire_requests(self._conn, self.events)
            self._request_row(self._conn, request_id)
            with supervise_requests.transaction(self._conn):
                moved = supervise_requests.set_state(
                    self._conn, request_id, supervise_requests.WITHDRAWN,
                    _aware(self._wall_clock()), outcome="withdrawn")
            if not moved:
                self._emit_if_expired(self._conn, self.events, request_id)
                raise OpsError(ErrorCode.INVALID_STATE)
            self._emit_request(self._conn, self.events, request_id)
            return change_requests.public(supervise_requests.get(self._conn, request_id))

        return self._mutate(principal, ENDPOINTS["request_withdraw"], {"id": request_id},
                            f"request:{request_id}", action, key=idempotency_key,
                            deadline=deadline)

    def request_decide(self, principal: Caller, request_id: int, decision: str, digest: str, *,
                       deadline: float | None = None,
                       asserted_actor: str | None = None) -> dict:
        _authorize(principal, "request_decide")
        actor = _actor(principal, asserted_actor, required=True)
        request_id = change_requests.positive_id(request_id)
        if decision not in _REQUEST_DECISIONS or not isinstance(digest, str) \
                or len(digest) != 64:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        endpoint = ENDPOINTS["request_decide"]
        self._ensure_accepting()
        deadline = self._deadline(deadline)
        job_id = new_job_id()
        body = {"request_id": request_id, "decision": decision, "digest": digest}
        target = f"request:{request_id}"
        with self._ops_lane(deadline):
            self._ensure_accepting()
            accepted = self._accept(principal, endpoint, body, target, key=None,
                                    job_id=job_id, asserted_actor=actor)
            try:
                self._expire_requests(self._conn, self.events)
                row = self._request_row(self._conn, request_id)
                if row["state"] != supervise_requests.WAITING:
                    raise OpsError(ErrorCode.ALREADY_DECIDED)
                # 材料を伏せて見せた鍵の承認は受けない (画面の表示だけに頼らない)
                if (decision == "approve"
                        and row["kind"] in change_requests.FULL_VIEW_KINDS
                        and principal not in change_requests.FULL_VIEW):
                    raise OpsError(ErrorCode.FORBIDDEN)
                job = self.jobs.enqueue_decision(
                    principal, actor, "request_decide",
                    self._request_action(principal, request_id, decision, digest),
                    deadline_seconds=self.limits.decision_deadline_seconds,
                    target=target, job_id=job_id, audit_id=accepted.audit_id)
            except BaseException as exc:
                code = self._map_exception(exc) or ErrorCode.INTERNAL
                self._terminal(accepted, principal, endpoint, code.value,
                               _error_response(code))
                raise
        self.start_decision_worker()
        self._decision_wakeup.set()
        return {"job_id": job.id, "state": job.state.value}

    def _request_action(self, principal: Caller, request_id: int, decision: str,
                        digest: str) -> Callable[[Job], dict]:
        def run(job: Job) -> dict:
            conn = self._decide_conn
            self._expire_requests(conn, self._decide_events)
            row = self._request_row(conn, request_id)

            def outcome_of(current) -> dict:
                return {"outcome": current["outcome"], "status": current["state"]}

            def not_waiting() -> _DecisionOutcome:
                current = supervise_requests.get(conn, request_id)
                # 期限切れは「別の経路で決まった」とは言わない
                return _DecisionOutcome(
                    ErrorCode.INVALID_STATE if current["state"] == supervise_requests.EXPIRED
                    else ErrorCode.ALREADY_DECIDED, outcome_of(current))

            if row["state"] != supervise_requests.WAITING:
                raise not_waiting()
            try:
                if (decision == "approve"
                        and row["kind"] == supervise_requests.KIND_STRATEGY_STOP):
                    self._approve_strategy_stop(job, principal, row, digest)
                elif (decision == "approve"
                        and row["kind"] == supervise_requests.KIND_SETTINGS_APPLY):
                    if self._approve_settings_apply(principal, row, digest):
                        try:
                            self._emit_request(conn, self._decide_events, request_id)
                        except Exception as exc:  # noqa: BLE001 -- 知らせより先へ進むことが大事
                            _log.warning("request event failed id=%s error=%s", request_id,
                                         type(exc).__name__)
                        # 進行役は、答えを読む前に終わることがある。受け付けたことだけを返す
                        self._settings_apply.start(request_id)
                        return {"outcome": None, "status": supervise_requests.RUNNING}
                else:
                    self._decide_in_one_transaction(principal, row, decision, digest)
            except change_requests.NotWaiting:
                self._emit_if_expired(conn, self._decide_events, request_id)
                raise not_waiting() from None
            row = supervise_requests.get(conn, request_id)
            self._emit_request(conn, self._decide_events, request_id)
            if row["outcome"] == supervise_requests.APPLIED_FILE_PENDING:
                # 端末の方針の操作と同じ code。依頼は完了で、結果の語が反映待ちを表す
                raise _DecisionOutcome(ErrorCode.OUTCOME_UNKNOWN, outcome_of(row))
            if row["state"] in (supervise_requests.DONE, supervise_requests.REJECTED):
                return outcome_of(row)
            raise _DecisionOutcome(ErrorCode.INVALID_STATE, outcome_of(row))
        return run

    def _check_materials(self, row, decision: str, digest: str,
                         improve: tuple[bool, bool] | None = None) -> None:
        """見せた材料と今の材料が同じで、選んだ答えが選択肢にあるか。"""
        view = self._request_materials(self._decide_conn, row, improve)
        if digest != view["digest"]:
            raise OpsError(ErrorCode.PAYLOAD_CHANGED)
        if decision not in view["choices"]:
            raise OpsError(ErrorCode.INVALID_STATE)

    def _decide_in_one_transaction(self, principal: Caller, row, decision: str,
                                   digest: str) -> None:
        """却下と、方針・ニュース源の承認。変更と状態を同じ transaction で書く。"""
        conn = self._decide_conn
        approve = decision == "approve"
        policy = row["kind"] in (supervise_requests.KIND_POLICY_ADD,
                                 supervise_requests.KIND_POLICY_REMOVE,
                                 supervise_requests.KIND_POLICY_REPLACE)
        if approve and policy:
            # 端末と同じく、変更の前に既存の file を記録にそろえる
            self.regenerate_policy()
        decided = {"decided_by": _decided_by(principal),
                   "decided_via": _DECIDED_VIA.get(principal)}
        improve = self._improve_state_for(row)
        with supervise_requests.transaction(conn):
            row = supervise_requests.get(conn, row["id"])
            if row["state"] != supervise_requests.WAITING:
                raise change_requests.NotWaiting()
            now = _aware(self._wall_clock())
            if not approve:
                state, outcome = supervise_requests.REJECTED, "rejected"
            elif policy:
                state, outcome = (supervise_requests.DONE,
                                  supervise_requests.APPLIED_FILE_PENDING)
            else:
                state, outcome = supervise_requests.DONE, supervise_requests.APPLIED
            if not supervise_requests.is_due(row, now):
                if approve and not change_requests.target_matches(conn, row):
                    state, outcome = supervise_requests.INVALIDATED, "target_changed"
                else:
                    self._check_materials(row, decision, digest, improve)
            moved = supervise_requests.set_state(conn, row["id"], state, now,
                                                 outcome=outcome, **decided)
            if moved and state == supervise_requests.DONE:
                change_requests.apply_change(conn, row, now)
        if not moved:
            raise change_requests.NotWaiting()
        if state == supervise_requests.DONE:
            self._after_change(row, policy)

    def _after_change(self, row, policy: bool) -> None:
        """commit の後の投影と記録。失敗しても変更は覆らない。"""
        target = json.loads(row["target_json"])
        if policy:
            try:
                self._write_policy_file_of_requests(self._decide_conn, self.regenerate_policy)
            except Exception:  # noqa: BLE001 -- 反映待ちのまま残り、定期の処理がやり直す
                _log.warning("policy projection deferred after request")
            text = ("(鍵のように見える部分があるので省略)"
                    if change_requests.body_has_secret(row["body"]) else row["body"][:200])
            if row["kind"] == supervise_requests.KIND_POLICY_ADD:
                self._activity("SYSTEM", "policy_added", text)
            elif row["kind"] == supervise_requests.KIND_POLICY_REPLACE:
                self._activity("SYSTEM", "policy_replaced", f"id={target['policy_id']} text={text}")
            elif row["kind"] == supervise_requests.KIND_POLICY_REMOVE:
                self._activity("SYSTEM", "policy_removed",
                               f"id={target['policy_id']} text={text}")
        elif row["kind"] == supervise_requests.KIND_NEWS_SOURCE_ADD:
            # 端末の追加と同じ行。名前と方式だけ
            self._activity("NEWS", "news_source_added",
                           f"{target['name']} ({target['fetcher']})")
        elif row["kind"] == supervise_requests.KIND_NEWS_SOURCE_SET:
            self._activity(
                "SYSTEM",
                "news_source_enabled" if target["enabled"] else "news_source_disabled",
                f"name={target['name']} request={row['id']}")
        else:
            raise ValueError("unknown request kind")

    def _approve_settings_apply(self, principal: Caller, row, digest: str) -> bool:
        """前提を照合して「実行中」にする。進行役を起こしてよければ True。"""
        conn, apply = self._decide_conn, self._settings_apply
        if apply is None:
            raise OpsError(ErrorCode.INVALID_STATE)
        decided = {"decided_by": _decided_by(principal),
                   "decided_via": _DECIDED_VIA.get(principal)}
        state, outcome = supervise_requests.RUNNING, None
        improve = self._improve_state_for(row)
        apply.expect(row["id"])
        try:
            with supervise_requests.transaction(conn):
                row = supervise_requests.get(conn, row["id"])
                if row["state"] != supervise_requests.WAITING:
                    raise change_requests.NotWaiting()
                now = _aware(self._wall_clock())
                if not supervise_requests.is_due(row, now):
                    outcome = apply.mismatch(conn, row)
                    if outcome is not None:
                        state = supervise_requests.INVALIDATED
                    else:
                        self._check_materials(row, "approve", digest, improve)
                moved = supervise_requests.set_state(conn, row["id"], state, now,
                                                     outcome=outcome, **decided)
                if moved and state == supervise_requests.RUNNING:
                    supervise_requests.set_stage(
                        conn, row["id"], supervise_requests.STAGE_DRAINING, after=None)
        except (change_requests.NotWaiting, OpsError):
            raise
        except BaseException:
            apply.not_started(row["id"])
            raise
        if not moved:
            raise change_requests.NotWaiting()
        return state == supervise_requests.RUNNING

    def _approve_strategy_stop(self, job: Job, principal: Caller, row, digest: str) -> None:
        conn = self._decide_conn
        if self._plugins_root is None or self._settings is None:
            raise OpsError(ErrorCode.INVALID_STATE)
        request_id = row["id"]
        decided_by, via = _decided_by(principal), _DECIDED_VIA.get(principal)
        try:
            current = change_requests.strategy_state(
                conn, self._plugins_root, json.loads(row["target_json"])["name"])
        except change_requests.TargetUnreadable:
            raise OpsError(ErrorCode.INVALID_STATE) from None
        if current != json.loads(row["snapshot_json"]):
            with supervise_requests.transaction(conn):
                moved = supervise_requests.set_state(
                    conn, request_id, supervise_requests.INVALIDATED,
                    _aware(self._wall_clock()), outcome="target_changed",
                    decided_by=decided_by, decided_via=via)
            if not moved:
                raise change_requests.NotWaiting()
            return
        self._check_materials(row, "approve", digest)
        flock_deadline = min(job.deadline_mono,
                             self._monotonic() + self.limits.plugin_lock_wait_seconds)
        self._started_requests.add(request_id)
        try:
            change_requests.stop_strategy(
                conn, self._plugins_root, row,
                clock=lambda: _aware(self._wall_clock()), decided_by=decided_by,
                decided_via=via, settings=self._settings, activity=self._activity_log,
                deadline=self._foreign(flock_deadline), stop_event=self.stop_event,
                check=lambda current: self._check_materials(current, "approve", digest),
                on_running=lambda: self._emit_request(conn, self._decide_events, request_id))
        except switch.PluginBusyError:
            raise OpsError(ErrorCode.UNAVAILABLE if self.stop_event.is_set()
                           else ErrorCode.PLUGIN_BUSY) from None
        except deploy_ops.DeployOpBlockedError:
            raise _DecisionOutcome(ErrorCode.INVALID_STATE, {
                "outcome": "blocked", "status": supervise_requests.WAITING}) from None
        finally:
            # 最後の書込みに失敗して「実行中」で残ったら、定期の回復に任せる
            self._started_requests.discard(request_id)

    # ------------------------------------------------ 確認なしで行う作業

    def supervise_task(self, principal: Caller, idempotency_key: str, body: dict, *,
                       deadline: float | None = None) -> dict:
        _authorize(principal, "supervise_task")
        invalid = OpsError(ErrorCode.INVALID_ARGUMENT)
        action_name = body.get("action") if isinstance(body, dict) else None
        key = {"backlog_add": "text", "backlog_reject": "backlog_id",
               "reevaluate": "name"}.get(action_name if isinstance(action_name, str) else None)
        if key is None or set(body) != {"action", key}:
            raise invalid
        if action_name == "backlog_add":
            value = change_requests.written_text(body[key], _BACKLOG_IDEA_LIMIT, _has_secret)
        elif action_name == "backlog_reject":
            value = change_requests.positive_id(body[key])
        else:
            value = change_requests.plugin_name(body[key])

        def action(_deadline: float, _accepted: AcceptedRequest) -> dict:
            if action_name == "reevaluate":
                return self._start_reevaluation(value)
            return self._apply_backlog_task(action_name, value)

        return self._mutate(principal, ENDPOINTS["supervise_task"], body, "task", action,
                            key=idempotency_key, deadline=deadline)

    @staticmethod
    def _task_reply(reason: str | None, ref: str | None = None) -> dict:
        return {"applied": reason is None, "reason": reason, "ref": ref}

    def _apply_backlog_task(self, action_name: str, value) -> dict:
        from agentic_fx.store import backlog
        conn = self._conn
        with supervise_requests.transaction(conn):
            now = _aware(self._wall_clock())
            if supervise_requests.task_count(conn, "backlog", now) >= TASK_LIMITS["backlog"]:
                return self._task_reply("daily_limit")
            if action_name == "backlog_add":
                backlog_id = backlog.add(conn, value, "user", now, commit=False)
            else:
                backlog_id = value
                allowed, target, result = _BACKLOG_TRANSITIONS["reject"]
                if not backlog.transition(conn, value, allowed_from=allowed, target=target,
                                          last_result=result, now=now, commit=False):
                    found = conn.execute("SELECT 1 FROM improvement_backlog WHERE id=?",
                                         (value,)).fetchone()
                    return self._task_reply(
                        "target_not_found" if found is None else "invalid_state")
            supervise_requests.record_task(conn, "backlog", now)
        return self._task_reply(None, f"backlog:{backlog_id}")

    def _start_reevaluation(self, name: str) -> dict:
        """端末の再評価と同じ処理を別の thread で始める。評価は数分かかるので結果は待たない。"""
        conn = self._conn
        if self._plugins_root is None or self._settings is None or self._db_path is None:
            raise OpsError(ErrorCode.INVALID_STATE)
        try:
            if change_requests.strategy_state(conn, self._plugins_root, name) is None:
                return self._task_reply("target_not_found")
        except change_requests.TargetUnreadable:
            return self._task_reply("invalid_state")
        if not self._reevaluation_slot.acquire(blocking=False):
            return self._task_reply("busy")
        started = False
        try:
            with supervise_requests.transaction(conn):
                now = _aware(self._wall_clock())
                if (supervise_requests.task_count(conn, "reevaluate", now)
                        >= TASK_LIMITS["reevaluate"]):
                    return self._task_reply("daily_limit")
                supervise_requests.record_task(conn, "reevaluate", now)
            thread = threading.Thread(target=self._run_reevaluation, args=(name,),
                                      name="afx-ops-reevaluate", daemon=True)
            with self._threads_lock:
                self._operation_threads.add(thread)
            try:
                thread.start()
                started = True
            finally:
                if not started:
                    with self._threads_lock:
                        self._operation_threads.discard(thread)
        finally:
            if not started:
                self._reevaluation_slot.release()
        return self._task_reply(None)

    def _run_reevaluation(self, name: str) -> None:
        from agentic_fx.store import db
        conn = None
        try:
            conn = db.connect(self._db_path)
            result = switch.reevaluate_deployed(
                conn, name=name, plugins_root=self._plugins_root, settings=self._settings,
                now=_aware(self._wall_clock()), activity=self._activity_log)
            _log.info("requested reevaluation finished status=%s", result.status)
            if result.status == "skipped":
                self._activity("APPROVAL", "requested_reevaluation_skipped",
                               f"name={name} reason={result.reason}")
            elif result.status == "existing":
                self._activity("APPROVAL", "requested_reevaluation_existing",
                               f"name={name} approval={result.approval_id}")
        except Exception as exc:  # noqa: BLE001
            _log.warning("requested reevaluation failed", exc_info=True)
            self._activity("APPROVAL", "requested_reevaluation_failed",
                           f"name={name} error={type(exc).__name__}")
        finally:
            if conn is not None:
                conn.close()
            self._reevaluation_slot.release()
            with self._threads_lock:
                self._operation_threads.discard(threading.current_thread())

    # -------------------------------------------------- ask / improve jobs

    def ask(self, principal: Caller, idempotency_key: str, question: str, *,
            deadline: float | None = None) -> dict:
        """mission slot を受理時に原子的に取り、取れなければ job を作らず 409。"""
        _authorize(principal, "ask")
        if not isinstance(question, str) or not 1 <= len(question) <= 4000 \
                or not question.strip():
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        endpoint = ENDPOINTS["ask"]
        self._ensure_accepting()
        deadline = self._deadline(deadline)
        job_id = new_job_id()
        with self._ops_lane(deadline):
            self._ensure_accepting()
            accepted = self._accept(principal, endpoint, {"question": question}, "ask",
                                    key=idempotency_key, job_id=job_id)
            if isinstance(accepted, IdempotencyReplay):
                return self._replay(accepted)
            try:
                if self._ask_submitter is None:
                    raise OpsError(ErrorCode.INVALID_STATE)
                if self.jobs.has_active("ask"):
                    raise OpsError(ErrorCode.MISSION_BUSY)
                future = self._ask_submitter(question)
                if future is None:
                    raise OpsError(ErrorCode.MISSION_BUSY)
                job = self.jobs.enqueue_single(
                    principal, None, "ask", self._ask_action(future),
                    deadline_seconds=self.limits.ask_deadline_seconds,
                    busy_code=ErrorCode.MISSION_BUSY, job_id=job_id,
                    audit_id=accepted.audit_id)
            except BaseException as exc:
                code = self._map_exception(exc) or ErrorCode.INTERNAL
                self._terminal(accepted, principal, endpoint, code.value,
                               _error_response(code))
                raise
            self._start_thread(job)
            return {"job_id": job.id, "state": job.state.value}

    def _ask_action(self, future) -> Callable[[Job], dict]:
        def run(job: Job) -> dict:
            while True:
                if self.stop_event.is_set():
                    raise OpsError(ErrorCode.UNAVAILABLE)
                remaining = job.deadline_mono - self._monotonic()
                if remaining <= 0:
                    raise OpsError(ErrorCode.REQUEST_TIMEOUT)
                try:
                    answer = future.result(timeout=min(0.1, remaining))
                except concurrent.futures.TimeoutError:
                    continue
                return {"answer": answer}
        return run

    def improve(self, principal: Caller, idempotency_key: str, *,
                deadline: float | None = None, duration_sec=_UNSET, max_runs=_UNSET,
                idle_limit=_UNSET, comment=_UNSET, asserted_actor: str | None = None, **unknown) -> dict:
        _authorize(principal, "improve")
        actor = _actor(principal, asserted_actor, required=True)
        endpoint = ENDPOINTS["improve"]
        # 受理前の検査。違反は監査行を作らずに断る。渡されなかった key は本文に入れない。
        if unknown:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        given = {k: v for k, v in (("duration_sec", duration_sec), ("max_runs", max_runs),
                                   ("idle_limit", idle_limit), ("comment", comment)) if v is not _UNSET}
        if any(v is None for v in given.values()):
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        duration_sec, max_runs, comment = (given.get("duration_sec"), given.get("max_runs"),
                                           given.get("comment"))
        idle_limit = given.get("idle_limit")
        body: dict = {}
        if idle_limit is not None:
            try:
                body["idle_limit"] = ir.validate_idle_limit(idle_limit)
            except ValueError:
                raise OpsError(ErrorCode.INVALID_ARGUMENT) from None
        if duration_sec is not None:
            try:
                body["duration_sec"] = ir.validate_duration_sec(duration_sec)
            except ValueError:
                raise OpsError(ErrorCode.INVALID_ARGUMENT) from None
        if max_runs is not None:
            try:
                body["max_runs"] = ir.validate_max_runs(max_runs)
            except ValueError:
                raise OpsError(ErrorCode.INVALID_ARGUMENT) from None
        if comment is not None:
            try:
                comment = ir.normalize_comment(comment)
            except ValueError:
                raise OpsError(ErrorCode.INVALID_ARGUMENT) from None
            # 本文 (とその digest) は監査・冪等の表に残さない。有無だけを写す。
            body["has_comment"] = True
        repeat = duration_sec is not None or max_runs is not None
        if idle_limit is not None and not repeat:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        self._ensure_accepting()
        deadline = self._deadline(deadline)
        job_id = new_job_id()
        holder = ir.CommentHolder(comment) if comment is not None else None
        del comment
        with self._ops_lane(deadline):
            self._ensure_accepting()
            try:
                accepted = self._accept(principal, endpoint, body, "improve",
                                        key=idempotency_key, job_id=job_id,
                                        asserted_actor=actor)
            except BaseException:
                if holder is not None:
                    holder.clear()
                raise
            if isinstance(accepted, IdempotencyReplay):
                if holder is not None:
                    holder.clear()
                return self._replay(accepted)
            # 期限の基準は受理に成功した時点。以降の確認や待ちで動かさない。
            started_mono, started_wall = self._monotonic(), self._wall_clock()
            job: Job | None = None
            try:
                if self._improve_supervisor is None:
                    raise OpsError(ErrorCode.INVALID_STATE)
                # 始まらないと分かっているものを「受理した」と答えない
                if self._settings_apply is not None and self._settings_apply.improve_closed:
                    raise OpsError(ErrorCode.SETTINGS_RESTART)
                if repeat:
                    job = self._enqueue_repeat(principal, actor, job_id, accepted.audit_id,
                                               duration_sec, max_runs, holder,
                                               started_mono, started_wall, idle_limit=idle_limit)
                else:
                    job = self.jobs.enqueue_single(
                        principal, actor, "improve", self._improve_action(holder),
                        deadline_seconds=self.limits.improve_start_deadline_seconds,
                        busy_code=ErrorCode.IMPROVE_RUNNING, job_id=job_id,
                        audit_id=accepted.audit_id)
                self._start_thread(job)
                if holder is not None:
                    self._activity("IMPROVE", "improve_requested",
                                   f"repeat={'yes' if repeat else 'no'} comment=yes")
            except BaseException as exc:
                if holder is not None:
                    holder.clear()
                code = self._map_exception(exc) or ErrorCode.INTERNAL
                if job is None:
                    self._terminal(accepted, principal, endpoint, code.value,
                                   _error_response(code))
                else:
                    # job は作ったが走らせられなかった。誰も終わらせないので、ここで失敗にする。
                    self._finish_job_audit(job, self.audit, self.events,
                                           state=JobState.FAILED, error_code=code.value)
                    self.jobs.finish(job, state=JobState.FAILED, error_code=code.value,
                                     result=job.result)
                    self._job_event(job, self.events)
                raise
            return {"job_id": job.id, "state": job.state.value}

    def _enqueue_repeat(self, principal: Caller, actor: str | None, job_id: str,
                        audit_id: int | None, duration_sec: int | None, max_runs: int | None,
                        holder: "ir.CommentHolder | None", started_mono: float,
                        started_wall: datetime, *,
                        gate: "DirectiveGate | None" = None, idle_limit: int | None = None) -> Job:
        # 期限は受理の時点 (呼び出し側が採った時刻) で一度だけ決める。単調時計が判定の正本、
        # 壁時計は表示用。
        span = ir.MAX_DURATION_SEC if duration_sec is None else duration_sec
        wall = started_wall
        if wall.tzinfo is None:
            wall = wall.replace(tzinfo=timezone.utc)
        deadline_mono = started_mono + span
        deadline_at = (wall + timedelta(seconds=span)).astimezone(timezone.utc).isoformat()
        initial = {"mission_id": None, "runs": 0,
                   "max_runs": max_runs,
                   "duration_sec": span,
                   "deadline_at": deadline_at, "phase": "waiting_slot",
                   "stop_requested": False}
        return self.jobs.enqueue_single(
            principal, actor, "improve",
            self._repeat_action(holder, duration_sec, max_runs, deadline_mono, deadline_at,
                                gate=gate, idle_limit=idle_limit),
            deadline_seconds=self.limits.improve_start_deadline_seconds,
            busy_code=ErrorCode.IMPROVE_RUNNING, job_id=job_id, audit_id=audit_id,
            initial_result=initial, cancel_event=threading.Event(), repeat=True,
            started_mono=started_mono)

    def _improve_action(self, holder: "ir.CommentHolder | None" = None) -> Callable[[Job], dict]:
        """1 回だけの improve。一時指示は holder 越しにだけ持ち、終わったら必ず消す。"""
        def run(job: Job) -> dict:
            try:
                self._precheck_improve(job)

                def prepared(mission_id: int) -> None:
                    self.jobs.update_result(job, {"mission_id": mission_id})

                kwargs = {"on_prepared": prepared}
                text = holder.get() if holder is not None else None
                if text is not None:
                    kwargs["comment"] = text
                mission_id = self._improve_supervisor.submit_manual(**kwargs)
                return {"mission_id": mission_id}
            finally:
                if holder is not None:
                    holder.clear()
        return run

    def _repeat_action(self, holder: "ir.CommentHolder | None", duration_sec: int | None,
                       max_runs: int | None, deadline_mono: float,
                       deadline_at: str, *,
                       gate: "DirectiveGate | None" = None, idle_limit: int | None = None) -> Callable[[Job], dict]:
        def run(job: Job) -> dict:
            try:
                # 開始前の daemon 停止の判定は controller が行い、通常の停止として終える。
                outcome = self._improve_supervisor.submit_repeat(
                    duration_sec=duration_sec, max_runs=max_runs, comment_holder=holder,
                    on_progress=lambda patch: self.jobs.update_result(job, patch),
                    cancel_event=job.cancel_event,
                    monotonic=self._monotonic, deadline_mono=deadline_mono,
                    deadline_at=deadline_at,
                    **({"gate": gate} if gate is not None else {}),
                    **({"idle_limit": idle_limit} if idle_limit is not None else {}))
                return {"stop_reason": outcome.stop_reason, "runs": outcome.runs,
                        "mission_id": outcome.last_mission_id}
            finally:
                if holder is not None:
                    holder.clear()
        return run

    def _precheck_improve(self, job: Job) -> None:
        if self.stop_event.is_set():
            raise OpsError(ErrorCode.UNAVAILABLE)

    def _start_thread(self, job: Job) -> None:
        thread = threading.Thread(target=self._run_single, args=(job,),
                                  name=f"afx-ops-{job.kind}", daemon=True)
        with self._threads_lock:
            self._operation_threads.add(thread)
        try:
            thread.start()
        except BaseException:
            with self._threads_lock:
                self._operation_threads.discard(thread)
            raise

    def _run_single(self, job: Job) -> None:
        try:
            try:
                result = job.action(job)
                state, code = JobState.DONE, None
            except BaseException as exc:
                mapped = self._map_exception(exc) or ErrorCode.INTERNAL
                if mapped is ErrorCode.INTERNAL:
                    _log.exception("ops job failed kind=%s", job.kind)
                state = (JobState.SHUTDOWN if mapped is ErrorCode.UNAVAILABLE
                         and self.stop_event.is_set() else JobState.FAILED)
                code, result = mapped.value, job.result
            state, code, result = self._seal_terminal_audit(
                job, state, code, result, self._close_job_with_ops_lane)
            self.jobs.finish(job, state=state, error_code=code, result=result)
            self._job_event_with_ops_lane(job)
        finally:
            with self._threads_lock:
                self._operation_threads.discard(threading.current_thread())

    def _seal_terminal_audit(self, job: Job, state: JobState, code: str | None,
                             result: dict | None, close) -> tuple[JobState, str | None,
                                                                    dict | None]:
        # 終端行は job を終端状態として見せる前に書く。polling で done が見えたら監査に
        # 終端行がある保証のため、書けなかった done の job は failed で終える (失敗・停止の
        # job は元の終端のまま)。accepted のまま残る行は次回起動の回復が outcome_unknown にする。
        try:
            close(job, state, code)
        except Exception:
            _log.warning("ops job terminal audit failed job=%s", job.id, exc_info=True)
            if state is JobState.DONE:
                return JobState.FAILED, AUDIT_WRITE_FAILED, job.result
        return state, code, result

    def _close_job_with_ops_lane(self, job: Job, state: JobState,
                                 error_code: str | None) -> None:
        with self._ops_lane(self._monotonic() + self.limits.request_deadline_seconds):
            self._finish_job_audit(job, self.audit, self.events, state=state,
                                   error_code=error_code)

    def _job_event_with_ops_lane(self, job: Job) -> None:
        # 共有接続を使うので event も ops lane の中で書く。
        try:
            with self._ops_lane(self._monotonic() + self.limits.request_deadline_seconds):
                self._job_event(job, self.events)
        except Exception:
            _log.warning("ops job event failed job=%s", job.id, exc_info=True)

    def _job_event_best_effort(self, job: Job, events: EventStore) -> None:
        try:
            self._job_event(job, events)
        except Exception:
            _log.warning("decision job event failed job=%s", job.id, exc_info=True)

    def _finish_job_audit(self, job: Job, audit: AuditStore, events: EventStore, *,
                          state: JobState | None = None,
                          error_code: str | None = None) -> None:
        if job.audit_id is None:
            return
        if state is None:
            state, error_code = job.state, job.error_code
        code = "ok" if state is JobState.DONE else (error_code or state.value)
        response = {"job_id": job.id, "state": state.value, "result_code": code}
        if audit.terminal(job.audit_id, code=code, response=response):
            self._project(job.audit_id, job.authenticated_principal,
                          ENDPOINTS[job.kind], code, events=events)

    def _job_event(self, job: Job, events: EventStore) -> None:
        code = job.error_code
        if job.state is JobState.DONE:
            # 空回りで止まった改善は利用者に知らせるので、event の code で分ける。監査は ok のまま
            stopped_idle = (job.result or {}).get("stop_reason") == ir.STOP_IDLE_RUNS
            code = ir.STOP_IDLE_RUNS if job.kind == "improve" and stopped_idle else "ok"
        events.emit_best_effort("job_state_changed", f"job:{job.id}", {
            "job_kind": job.kind, "state": job.state.value, "result_code": code})

    # ------------------------------------------------------------- decisions

    def approve(self, principal: Caller, approval_id: int, payload_sha256: str, *,
                deadline: float | None = None, asserted_actor: str | None = None) -> dict:
        return self._submit_decision(principal, "approve", approval_id, payload_sha256,
                                     None, deadline, asserted_actor)

    def reject(self, principal: Caller, approval_id: int, reason: str | None = None, *,
               payload_sha256: str | None = None, deadline: float | None = None,
               asserted_actor: str | None = None) -> dict:
        # 省略は受けない (下で invalid_argument)。見た内容への却下だけを受ける
        return self._submit_decision(principal, "reject", approval_id, payload_sha256, reason,
                                     deadline, asserted_actor)

    def retry(self, principal: Caller, approval_id: int, payload_sha256: str, *,
              deadline: float | None = None, asserted_actor: str | None = None) -> dict:
        return self._submit_decision(principal, "retry", approval_id, payload_sha256,
                                     None, deadline, asserted_actor)

    def _submit_decision(self, caller: Caller, kind: str, approval_id: int,
                         digest: str | None, reason: str | None,
                         deadline: float | None, asserted_actor: str | None = None) -> dict:
        if kind not in _DECISION_KINDS:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        _authorize(caller, kind)
        # 申告主体は監査と job 所有者にだけ記録する。decided_by は principal から作る。
        actor = _actor(caller, asserted_actor, required=True)
        if type(approval_id) is not int:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        if not isinstance(digest, str) or len(digest) != 64:
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        if reason is not None and (not isinstance(reason, str) or len(reason) > 2000):
            raise OpsError(ErrorCode.INVALID_ARGUMENT)
        endpoint = ENDPOINTS[kind]
        self._ensure_accepting()
        deadline = self._deadline(deadline)
        job_id = new_job_id()
        # reject reason は approval_requests.reason だけに残す。監査本文には入れない。
        body = {"approval_id": approval_id, "payload_sha256": digest}
        with self._ops_lane(deadline):
            self._ensure_accepting()
            accepted = self._accept(caller, endpoint, body, f"approval:{approval_id}",
                                    key=None, job_id=job_id, asserted_actor=actor)
            try:
                self._preflight_decision(self._conn, approval_id, kind, digest)
                action = self._decision_action(kind, approval_id, digest, reason,
                                               _decided_by(caller))
                job = self.jobs.enqueue_decision(
                    caller, actor, kind, action,
                    deadline_seconds=self.limits.decision_deadline_seconds,
                    target=f"approval:{approval_id}", job_id=job_id,
                    audit_id=accepted.audit_id)
            except BaseException as exc:
                code = self._map_exception(exc) or ErrorCode.INTERNAL
                self._terminal(accepted, caller, endpoint, code.value, _error_response(code))
                raise
        self.start_decision_worker()
        self._decision_wakeup.set()
        return {"job_id": job.id, "state": job.state.value}

    @staticmethod
    def _preflight_decision(conn: sqlite3.Connection, approval_id: int, kind: str,
                            digest: str | None) -> None:
        from agentic_fx.plugin.switch import payload_sha256
        row = conn.execute(
            "SELECT kind,status,payload_json FROM approval_requests WHERE id=?",
            (approval_id,)).fetchone()
        if row is None:
            raise OpsError(ErrorCode.NOT_FOUND)
        if row["kind"] != "plugin":
            raise OpsError(ErrorCode.UNSUPPORTED_KIND)
        if row["status"] != "pending":
            raise OpsError(ErrorCode.ALREADY_DECIDED)
        if payload_sha256(row["payload_json"]) != digest:
            raise OpsError(ErrorCode.PAYLOAD_CHANGED)

    def _decision_action(self, kind: str, approval_id: int, digest: str | None,
                         reason: str | None, decided_by: str) -> Callable[[Job], dict]:
        def run(job: Job) -> dict:
            from agentic_fx.plugin import switch
            from agentic_fx.store.approvals import AlreadyDecidedError, ApprovalNotFoundError
            if self._plugins_root is None or self._settings is None:
                raise OpsError(ErrorCode.INVALID_STATE)
            # 実行時の kind / digest 照合。受理時の照合は _preflight_decision、
            # lock 内の照合は switch 側が行う。
            self._preflight_decision(self._decide_conn, approval_id, kind, digest)
            flock_deadline = min(job.deadline_mono,
                                 self._monotonic() + self.limits.plugin_lock_wait_seconds)
            try:
                if kind == "reject":
                    decided = switch.reject_candidate(
                        self._decide_conn, approval_id, decided_by=decided_by,
                        reason=reason or "", now=self._wall_clock(),
                        plugins_root=self._plugins_root, activity=self._activity_log,
                        deadline=self._foreign(flock_deadline), stop_event=self.stop_event,
                        require_plugin_kind=True, expected_payload_sha256=digest)
                    if isinstance(decided, switch.ApprovalOutcome):
                        outcome = decided
                        result = {"approval_id": approval_id, "outcome": outcome.outcome,
                                  "status": outcome.status}
                        if outcome.deploy_phase is not None:
                            result["deploy_phase"] = outcome.deploy_phase
                        if outcome.reason == "reevaluation_stale":
                            result["reason"] = outcome.reason
                    else:
                        if not decided:
                            raise OpsError(ErrorCode.INVALID_STATE)
                        outcome = None
                        result = {"approval_id": approval_id, "outcome": "rejected",
                                  "status": "rejected"}
                else:
                    decide = (switch.retry_approval if kind == "retry"
                              else switch.approve_candidate)
                    outcome = decide(
                        self._decide_conn, approval_id, decided_by=decided_by,
                        now=self._wall_clock(), plugins_root=self._plugins_root,
                        settings=self._settings, activity=self._activity_log,
                        deadline=self._foreign(flock_deadline), stop_event=self.stop_event,
                        require_plugin_kind=True, expected_payload_sha256=digest)
                    result = {"approval_id": approval_id, "outcome": outcome.outcome,
                              "status": outcome.status}
                    if (outcome.reason in ("reevaluation_stale", base_identity.BASE_CHANGED)
                            or outcome.reason in history_reasons.REASONS
                            or (outcome.outcome == "still_pending"
                                and outcome.reason in switch.STILL_PENDING_REASONS)):
                        result["reason"] = outcome.reason
            except switch.PluginBusyError:
                raise OpsError(ErrorCode.UNAVAILABLE if self.stop_event.is_set()
                               else ErrorCode.PLUGIN_BUSY) from None
            except switch.UnresolvedJournalError as exc:
                # 未終端の切替・配備操作が決定を止めた。利用者が解ける状態なので、例外文
                # (plugin 名・op_id を含む) は載せず、行の実際の状態と固定語だけを返す。
                row = self._decide_conn.execute(
                    "SELECT status FROM approval_requests WHERE id=?",
                    (approval_id,)).fetchone()
                status = row["status"] if row is not None else "pending"
                raise _DecisionOutcome(ErrorCode.INVALID_STATE, {
                    "approval_id": approval_id,
                    "outcome": "still_pending" if status == "pending" else "already_decided",
                    "status": status,
                    "reason": ("open_deploy_op" if isinstance(exc, switch.OpenDeployOpError)
                               else "unresolved_journal")}) from None
            except switch.ApprovalKindUnsupported:
                raise OpsError(ErrorCode.UNSUPPORTED_KIND) from None
            except switch.ApprovalPayloadChanged:
                raise OpsError(ErrorCode.PAYLOAD_CHANGED) from None
            except ApprovalNotFoundError:
                raise OpsError(ErrorCode.NOT_FOUND) from None
            except AlreadyDecidedError:
                raise OpsError(ErrorCode.ALREADY_DECIDED) from None
            if outcome is not None and outcome.outcome == "already_decided":
                raise _DecisionOutcome(ErrorCode.ALREADY_DECIDED, result)
            if (outcome is not None and outcome.outcome not in _DEPLOYED
                    and not (outcome.outcome == history_reasons.OUTCOME
                             and outcome.status == "invalidated")):
                raise _DecisionOutcome(ErrorCode.INVALID_STATE, result)
            try:
                plugin_kind = _approval_plugin_kind(self._decide_conn, approval_id)
            except Exception:  # noqa: BLE001 — notification metadata is best-effort
                plugin_kind = None
            fields = {"state": result["status"], "decision_code": kind,
                      "decided_by": decided_by, "plugin_kind": plugin_kind}
            if outcome is not None and (outcome.outcome in _REEVALUATION_OUTCOMES
                                        or outcome.reason == "reevaluation_stale"):
                fields["candidate_origin"] = switch.REEVALUATION_ORIGIN
                if outcome.deploy_phase is not None:
                    fields["deploy_phase"] = outcome.deploy_phase
            self._decide_events.emit_best_effort(
                "approval_state_changed", f"approval:{approval_id}", fields)
            return result
        return run

    def start_decision_worker(self) -> None:
        """決定 worker を 1 本だけ起動する。何度呼んでもよい。"""
        with self._worker_start_lock:
            if self._decision_thread is not None and self._decision_thread.is_alive():
                return
            if self.stop_event.is_set():
                return
            self._decision_thread = threading.Thread(target=self._decision_loop,
                                                     name="afx-ops-decide", daemon=True)
            self._decision_thread.start()

    def _decision_loop(self) -> None:
        while not self.stop_event.is_set():
            if self.run_next_decision() is None:
                self._decision_wakeup.wait(0.05)
                self._decision_wakeup.clear()

    def run_next_decision(self) -> Job | None:
        """単一 decide worker が呼ぶ一回分の FIFO 実行。"""
        job = self.jobs.take_next_decision()
        if job is None:
            return None
        try:
            result = self._execute_decision(job)
            state, code = JobState.DONE, None
        except BaseException as exc:
            mapped = self._map_exception(exc) or ErrorCode.INTERNAL
            if mapped is ErrorCode.INTERNAL:
                _log.exception("decision job failed kind=%s", job.kind)
            result = None
            if isinstance(exc, _DecisionOutcome):
                result = exc.result
            state = (JobState.SHUTDOWN if mapped is ErrorCode.UNAVAILABLE
                     and self.stop_event.is_set() else JobState.FAILED)
            code = mapped.value
        state, code, result = self._seal_terminal_audit(
            job, state, code, result, self._close_decision)
        self.jobs.finish(job, state=state, error_code=code, result=result)
        self._job_event_best_effort(job, self._decide_events)
        return job

    def _execute_decision(self, job: Job) -> dict:
        if self.stop_event.is_set():
            raise OpsError(ErrorCode.UNAVAILABLE)
        if self._monotonic() >= job.deadline_mono:
            raise OpsError(ErrorCode.REQUEST_TIMEOUT)
        with self._decide_lane(job.deadline_mono):
            return job.action(job)

    def _close_decision(self, job: Job, state: JobState, error_code: str | None) -> None:
        self._finish_job_audit(job, self._decide_audit, self._decide_events,
                               state=state, error_code=error_code)

    def wait_for_job(self, job_id: str, *, timeout: float) -> dict:
        job = self.jobs.lookup(job_id)
        if job is None:
            raise OpsError(ErrorCode.NOT_FOUND)
        if not job.done.wait(timeout):
            raise TimeoutError(job_id)
        return self._job_view(job)

    # -------------------------------------------------------------- lifecycle

    def record_rejection(self, category: str) -> None:
        """認証失敗・peer 拒否・上限拒否の記録。分類ごとに 1 分 5 件まで個別に残す。"""
        self._rejections.record(category)

    def flush_rejections(self) -> None:
        """30 秒周期で呼ぶ。分境界を越えていれば抑止件数を書き出す。"""
        self._rejections.flush_due()

    def shutdown(self, *, join_timeout: float | None = None) -> None:
        """listener を閉じた後に呼ぶ停止順序の ops 側部分。

        (1) 新規受付を止める → (2) queued job を shutdown 終端にする →
        (3) running job に停止合図を渡す → (4) thread を bounded join する。
        """
        budget = self.limits.shutdown_join_seconds if join_timeout is None else join_timeout
        deadline = self._monotonic() + max(0.0, budget)
        self._accepting = False
        for job in self.jobs.shutdown_queued():
            try:
                with self._ops_lane(deadline):
                    self._finish_job_audit(job, self.audit, self.events)
                    self._job_event(job, self.events)
            except Exception:
                _log.warning("shutdown terminal audit failed job=%s", job.id, exc_info=True)
        self.stop_event.set()
        self._decision_wakeup.set()
        threads = []
        if self._decision_thread is not None:
            threads.append(self._decision_thread)
        with self._threads_lock:
            threads.extend(self._operation_threads)
        for thread in threads:
            if thread is threading.current_thread():
                continue
            thread.join(max(0.0, deadline - self._monotonic()))
        if self._settings_apply is not None:
            self._settings_apply.join(deadline - self._monotonic())
        try:
            self._rejections.shutdown()
        except Exception:
            _log.warning("rejection flush failed at shutdown", exc_info=True)
        worker = self._decision_thread
        if self._owns_decide_conn and (worker is None or not worker.is_alive()):
            # 自分で開いた決定用接続は、worker が抜けた後に閉じる (fd を残さない)。
            with contextlib.suppress(Exception):
                self._decide_conn.close()
            self._owns_decide_conn = False

    def recover_after_journal(self) -> list[int]:
        """起動時回復。plugin 切替 journal の reconcile の後、listener を開く前に呼ぶ。

        決定の結果の正は approval_requests と切替 journal であり、ここはそれを読んで
        終端行を追記するだけで、副作用を再実行しない。journal reconcile が
        ``system_reconcile`` で完遂した決定はその結果を、journal を巻き戻した決定は
        未決定のままであることを追記する。それ以外の accepted-only は全て
        ``outcome_unknown`` にする (成功らしく見えても推測で success にしない)。
        """
        recovered: list[int] = []
        for row in self.audit.unfinished():
            audit_id = int(row["id"])
            resolved = self._journal_resolution(row)
            if resolved is not None:
                phase, code, response = resolved
                written = self.audit.terminal(audit_id, code=code, response=response,
                                              state=phase)
            else:
                code = ErrorCode.OUTCOME_UNKNOWN.value
                written = self.audit.terminal(audit_id, code=code,
                                              response=_error_response(code),
                                              state="outcome_unknown")
            if written:
                recovered.append(audit_id)
                self.events.emit_best_effort("ops_request_terminal", f"audit:{audit_id}", {
                    "endpoint_code": self._endpoint_code(row["endpoint"]),
                    "result_code": code,
                    "authenticated_principal": row["authenticated_principal"]})
        return recovered

    @staticmethod
    def _endpoint_code(route: str) -> str:
        for endpoint in ENDPOINTS.values():
            if endpoint.route == route:
                return endpoint.code
        return RETIRED_ROUTE_CODES.get(route, "unknown")

    def _journal_resolution(self, row) -> tuple[str, str, dict] | None:
        code = self._endpoint_code(row["endpoint"])
        target = row["target_ref"] or ""
        if code not in ("approve", "retry") or not target.startswith("approval:"):
            return None
        try:
            approval_id = int(target.split(":", 1)[1])
        except ValueError:
            return None
        approval = self._conn.execute(
            "SELECT status,decided_by FROM approval_requests WHERE id=?",
            (approval_id,)).fetchone()
        if approval is None:
            return None
        if approval["status"] == "approved" and approval["decided_by"] == "system_reconcile":
            return ("succeeded", "ok", {"approval_id": approval_id, "status": "approved",
                                        "decided_by": "system_reconcile"})
        if approval["status"] == "pending":
            decided_by = ("shell" if row["authenticated_principal"] == "shell"
                          else f"api:{row['authenticated_principal']}")
            reverted = self._conn.execute(
                "SELECT 1 FROM plugin_switch_journal WHERE approval_id=? AND phase='reverted' "
                "AND actor=? AND updated_at>=?",
                (approval_id, decided_by, row["created_at"])).fetchone()
            if reverted is not None:
                return ("failed", ErrorCode.INVALID_STATE.value,
                        {"approval_id": approval_id, "status": "pending",
                         "journal": "reverted"})
        return None


class _DecisionOutcome(Exception):
    """lock 内で確定した決定以外の outcome。job を失敗終端にしつつ結果を残す。"""

    def __init__(self, code: ErrorCode, result: dict) -> None:
        super().__init__(code.value)
        self.code, self.result = code, result
