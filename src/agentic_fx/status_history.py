"""`afx status` の評価用履歴ブロック。

`collect` は人間専用の構造化結果 (`HistoryStatus`) を返し、`render` が表示 tz の文字列へ
変換する。判定 (verdict・閾値) は `history_health` の結果をそのまま運び、ここで再計算しない。
主 pair の鮮度・充足・日別の欠損、参照銘柄 (`datafeed.watch_symbols`) の 0 本の日、検査の
対象範囲の無足日一覧を扱う。履歴の取得・修復はしない。読めなければこのブロックだけ
固定理由 (`ReasonCode`) 付きの `unavailable` とし、例外の本文・型は出さない。
`history_sync` は同期の永続表 (run・系列状態・gap queue・衝突の件数) の観測で、現在の guard 判定から
同期の成否を推測しない。`eval_window` は評価区間の設計が充填する別スロットで、記録の読取が
無い間は `NOT_COLLECTED` のまま運ぶ (成功や空結果に偽装せず、同期から再生成もしない)。
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from fractions import Fraction
from pathlib import Path
from typing import Any

from agentic_fx.backtest import history_evidence, history_health as hh, history_sync as sync_layer
from agentic_fx.backtest.holdout import in_sample_until
from agentic_fx.core.display_time import convert_or_raw
from agentic_fx.core.history_promote import REASONS as PROMOTE_REASONS
from agentic_fx.core.history_reference import (
    REASONS as REFERENCE_REASONS, RESULTS as REFERENCE_RESULTS, SUPPORTED_INTERVALS,
    reference_symbols)
from agentic_fx.core.market_hours import is_market_open
from agentic_fx.datafeed.price_provider import history_symbols
from agentic_fx.store import alert_state
from agentic_fx.store import history_sync as sync_store

UNAVAILABLE_LINE = "evaluation history: unavailable"
NOT_COLLECTED = "not_collected"
REFERENCES_HEADING = "holdout 区間の 0 本日 (評価に使えるかは eval_window の表示を見る)"
NO_REFERENCE_LINE = "no reference watch symbols"
REFERENCE_NOTE = "商品休場を含む疑い。評価可否は eval_window 参照"
_GITIGNORE_ENTRY = "config/history-no-bars.yaml"
_MAX_DAYS_SHOWN = 10


class State(str, Enum):
    READY = hh.HISTORY_READY
    STALE = "stale"
    GAP = "gap"
    UNAVAILABLE = "unavailable"
    NOT_CONFIGURED = "not_configured"


_VERDICT_STATE = {hh.HISTORY_READY: State.READY, hh.HISTORY_STALE: State.STALE,
                  hh.HISTORY_GAP: State.GAP, hh.HISTORY_UNAVAILABLE: State.UNAVAILABLE}
# 表示の語は従来どおり guard の判定語 (history_stale / history_gap)。DTO の値とは分ける。
_STATE_SHOWN = {State.STALE: hh.HISTORY_STALE, State.GAP: hh.HISTORY_GAP}


class ReasonCode(str, Enum):
    SETTINGS_UNAVAILABLE = "settings_unavailable"
    DATABASE_UNAVAILABLE = "database_unavailable"
    HISTORY_CHECK_UNAVAILABLE = "history_check_unavailable"
    REFERENCE_QUERY_FAILED = "reference_query_failed"
    SYNC_QUERY_FAILED = "sync_query_failed"


class NextAction(str, Enum):
    RUN_IMPORT = "run_import"
    CHECK_INPUTS_AND_RERUN = "check_inputs_and_rerun"
    RESTART_TO_INTRODUCE_SYNC_SCHEMA = "restart_to_introduce_sync_schema"
    RUN_SYNC = "run_sync"
    LIST_GAPS = "list_gaps"
    LIST_CONFLICTS = "list_conflicts"
    UPDATE_BRIDGE = "update_bridge"
    CHECK_COMPLETION_PENDING = "check_completion_pending"


@dataclass(frozen=True)
class PairDiagnosis:
    symbol: str
    reasons: tuple[str, ...]
    latest_stored: datetime | None
    latest_confirmed: datetime | None
    wall_gap: timedelta | None
    open_gap: timedelta | None
    present: int
    expected: int
    fill: Fraction | None
    worst_day: tuple[date, int] | None
    missing_days: tuple[date, ...]


@dataclass(frozen=True)
class NoBarsInfo:
    path: Path
    file_present: bool
    gitignored: str
    example_present: bool
    load_error: bool
    applied: tuple[Any, ...] = ()
    digest: str = ""


@dataclass(frozen=True)
class ReferenceSymbol:
    symbol: str
    unavailable: bool
    zero_bar_dates: tuple[date, ...] = ()
    reason_code: ReasonCode | None = None


@dataclass(frozen=True)
class References:
    """参照の 0 本日の観測。疑いの表示だけで、評価可否・ready を持たない。"""
    kind: str
    observed_at: datetime
    start: datetime | None
    end: datetime | None
    unavailable: bool
    reason_code: ReasonCode | None
    symbols: tuple[ReferenceSymbol, ...] = ()


@dataclass(frozen=True)
class EvaluationHistory:
    state: State
    reason_code: ReasonCode | None
    reasons: tuple[str, ...] = ()
    source: str | None = None
    base_interval: str | None = None
    checked_at: datetime | None = None
    holdout_start: datetime | None = None
    holdout_end: datetime | None = None
    guard_version: Any = None
    calendar_version: Any = None
    thresholds: dict = field(default_factory=dict)
    pairs: tuple[PairDiagnosis, ...] = ()
    width_minutes: float = 0.0
    no_bars: NoBarsInfo | None = None
    references: References | None = None
    next_actions: tuple[NextAction, ...] = ()
    # 評価した最後の足の開始時刻 (全 pair のうち最も古いもの) と、検査時点での遅れ (暦日)。
    evaluated_bar: datetime | None = None
    days_behind: int | None = None


class SyncState(str, Enum):
    OK = "ok"
    NEVER_RUN = "never_run"
    RUNNING = "running"
    DEFERRED = "deferred"
    ATTENTION = "attention"
    NOT_INITIALIZED = "not_initialized"
    NOT_APPLICABLE = "not_applicable"
    UNAVAILABLE = "unavailable"


# 同期の run が要対応を示す結果。running は instance lock の保持を確かめたときだけ実行中とみなす。
# 許可集合の正本は同期・import の層 (呼出し時に引く)。
_TRIGGERS = frozenset({"manual", "startup", "scheduled", "preclose", "retry"})
_HEALTH = frozenset({"ok", "failed"})
_DEFERRED_STATUSES = frozenset({"deferred", "completed_with_gaps"})
_ID = re.compile(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}\Z")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
NOT_INITIALIZED_LINE = "history sync: not initialized"
REFERENCE_MANUAL_NOTE = "manual sync only (`afx history sync`)"
REFERENCE_HEAD = "  reference symbols: auto fetch from the bridge"
SYNC_SCOPE_NOTE = "対象は holdout 内と直近。in-sample は作らない"
EXECUTOR_UNSUPPORTED_LINE = ("history_executor_url: 設定あり。3b (履歴専用の別 bridge) は未実装・未対応で、"
                             "取得先には使いません (値は表示しません)")


@dataclass(frozen=True)
class SyncRun:
    run_id: str | None
    request_id: str | None
    trigger: str | None
    status: str
    rc: int | None
    started_at: datetime | None
    finished_at: datetime | None
    range_start: datetime | None
    range_end: datetime | None
    requests: int | None
    inserted: int | None
    unchanged: int | None
    conflicted_new: int | None
    conflicted_known: int | None
    failure_code: str | None
    deferred_reason: str | None


@dataclass(frozen=True)
class SyncSeries:
    symbol: str
    last_processed_e: datetime | None
    attempts: int | None
    next_retry_at: datetime | None
    last_error: str | None
    last_health: str | None


@dataclass(frozen=True)
class SuspectedDay:
    symbol: str
    day: str
    missing_count: int | None
    detail: sync_store.GapDetail


class PromoteState(str, Enum):
    ENABLED = "enabled"
    DISABLED = "disabled"
    OUT_OF_SCOPE = "out_of_scope"


class PromoteRecord(str, Enum):
    """写しの最後の結果の記録の状態。無い・読めない・未知の版は ``UNKNOWN``。"""
    NONE = "none"
    OK = "recorded"
    UNKNOWN = "unknown"


_PROMOTE_RESULTS = frozenset({"ok", "failed", "partial"})


@dataclass(frozen=True)
class PromotePair:
    symbol: str
    result: str
    reason: str | None
    inserted: int
    held_blocks: int
    mismatched: int
    last_bar: datetime | None


@dataclass(frozen=True)
class PromoteObservation:
    """取引 pair の写し (1 分足 → 評価用の足) の観測。設定で無効・条件外のときは記録を読まない。"""
    state: PromoteState
    reason: str | None = None
    record: PromoteRecord = PromoteRecord.NONE
    last_run_at: datetime | None = None
    last_ok_at: datetime | None = None
    pairs: tuple[PromotePair, ...] = ()


@dataclass(frozen=True)
class ReferenceSymbolResult:
    symbol: str
    result: str
    reason: str | None
    inserted: int
    last_bar: datetime | None
    review_day: str | None
    mismatches: tuple[tuple[str, int], ...] = ()       # (日, 本数)、新しい日が先


@dataclass(frozen=True)
class ReferenceObservation:
    """参照銘柄の自動取得の観測。設定で無効・条件外のときは記録を読まない。"""
    state: PromoteState
    reason: str | None = None
    record: PromoteRecord = PromoteRecord.NONE
    last_run_at: datetime | None = None
    last_ok_at: datetime | None = None
    round_reason: str | None = None
    symbols: tuple[ReferenceSymbolResult, ...] = ()
    stalled: bool = False


@dataclass(frozen=True)
class HistorySync:
    """同期の永続表の観測。人間専用の構造化結果で、agent の tool・prompt には出さない。"""
    state: SyncState
    observed_at: datetime
    reason_code: ReasonCode | None = None
    source: str | None = None
    base_interval: str | None = None
    auto_enabled: bool | None = None
    lookback_days: int | None = None
    holdout_start: datetime | None = None    # 手動の同期が照合できる範囲の始まり
    effective_reason: str | None = None
    promote: "PromoteObservation | None" = None
    reference: "ReferenceObservation | None" = None
    executor_unsupported: bool = False
    last_run: SyncRun | None = None
    last_success: SyncRun | None = None
    last_day_run: SyncRun | None = None      # 日を指定した照合 (`--day`)。状態の判定には使わない
    series: tuple[SyncSeries, ...] = ()
    open_gaps: tuple[tuple[str, int], ...] = ()
    expired_days: int = 0
    suspected: tuple[SuspectedDay, ...] = ()
    open_conflicts: int = 0
    next_actions: tuple[NextAction, ...] = ()


@dataclass(frozen=True)
class HistoryStatus:
    observed_at: datetime
    evaluation_history: EvaluationHistory
    history_sync: HistorySync | str = NOT_COLLECTED
    eval_window: Any = NOT_COLLECTED


def _shown(value: datetime | None, tz: str) -> str:
    return "-" if value is None else convert_or_raw(value.isoformat(), tz)


def _hours(delta: timedelta | None) -> str:
    return "-" if delta is None else f"{delta.total_seconds() / 3600:.1f}h"


def _days(items: list[date]) -> str:
    if not items:
        return "none"
    shown = ", ".join(d.isoformat() for d in items[:_MAX_DAYS_SHOWN])
    more = len(items) - _MAX_DAYS_SHOWN
    return shown + (f" (+{more} more)" if more > 0 else "")


def _gitignored(root: Path) -> str:
    try:
        lines = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return "no"
    except (OSError, UnicodeDecodeError):
        return "unreadable"
    return "yes" if any(line.strip() in (_GITIGNORE_ENTRY, "/" + _GITIGNORE_ENTRY)
                        for line in lines) else "no"


def _no_bars_info(root: Path, health: hh.HistoryHealth | None, load_error: bool) -> NoBarsInfo:
    path = history_evidence.no_bars_path(root)
    example = path.with_name(path.name + ".example")
    info = NoBarsInfo(path, path.is_file(), _gitignored(root), example.is_file(), load_error)
    if load_error or health is None or health.holdout_start is None or health.holdout_end is None:
        return info
    scoped = history_evidence.scope_no_bars(
        health.applied_no_bars, dataset=health.dataset,
        pairs=[p.symbol for p in health.pairs], start=health.holdout_start,
        end=health.holdout_end)
    return NoBarsInfo(path, info.file_present, info.gitignored, info.example_present, False,
                      tuple(scoped), history_evidence.scoped_digest(scoped))


def _no_bars_lines(info: NoBarsInfo, tz: str) -> list[str]:
    head = (f"  no-bars list: path={info.path} file={'present' if info.file_present else 'absent'} "
            f"gitignored={info.gitignored} example={'present' if info.example_present else 'absent'}")
    if info.load_error:
        return [head, "  no-bars list: unavailable"]
    if not info.digest:
        return [head]
    lines = [head, f"  no-bars applied: {len(info.applied)} entries digest={info.digest[:12]}"]
    for entry in info.applied:
        lines.append(f"    - {entry.symbol} {entry.date_utc.isoformat()} by {entry.approved_by} "
                     f"at {_shown(entry.approved_at, tz)}: {entry.reason}")
    return lines


def _reference_symbols(settings: Any, primary: set[str]) -> list[str]:
    """設定順に重複を除いた `watch_symbols` から主 pair を除く。plugin は探索しない。"""
    watch = getattr(getattr(settings, "datafeed", None), "watch_symbols", None) or []
    return [s for s in dict.fromkeys(watch) if s not in primary]


def _bar_days(conn: sqlite3.Connection, dataset, symbol: str, start: datetime,
              end: datetime) -> set[date]:
    rows = conn.execute(
        "SELECT DISTINCT substr(bar_time, 1, 10) FROM ohlcv_history WHERE symbol=? "
        "AND interval=? AND source=? AND bar_time >= ? AND bar_time < ?",
        (symbol, dataset.base_interval, dataset.source, start.isoformat(), end.isoformat()))
    return {date.fromisoformat(r[0]) for r in rows}


def _references(conn: sqlite3.Connection, settings: Any, health: hh.HistoryHealth,
                observed_at: datetime) -> References:
    """主 pair に足がある完了日なのに 0 本だった参照の日。疑いの表示で、採用停止には使わない。"""
    kind = "holdout_zero_bar_days"
    start, end = health.holdout_start, health.holdout_end
    primary = {p.symbol for p in health.pairs}
    refs = _reference_symbols(settings, primary)
    if not refs:
        return References(kind, observed_at, start, end, False, None)
    try:
        primary_days: set[date] = set()
        for pair in sorted(primary):
            primary_days |= _bar_days(conn, health.dataset, pair, start, end)
    except Exception:  # noqa: BLE001 - the comparison source failed: the whole section is unavailable
        return References(kind, observed_at, start, end, True, ReasonCode.REFERENCE_QUERY_FAILED)
    symbols: list[ReferenceSymbol] = []
    for symbol in refs:
        try:
            have = _bar_days(conn, health.dataset, symbol, start, end)
            missing = tuple(sorted(d for d in primary_days if d not in have and d < end.date()))
            symbols.append(ReferenceSymbol(symbol, False, missing))
        except Exception:  # noqa: BLE001 - one symbol must not hide the others
            symbols.append(ReferenceSymbol(symbol, True, (), ReasonCode.REFERENCE_QUERY_FAILED))
    return References(kind, observed_at, start, end, False, None, tuple(symbols))


def _utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _one_of(value: Any, allowed: frozenset[str]) -> bool:
    return isinstance(value, str) and value in allowed


def _fixed(value: Any, allowed: frozenset[str]) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) and value in allowed else "unknown"


def _id(value: Any) -> str | None:
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def _day(value: Any) -> str | None:
    if not isinstance(value, str) or not _DAY.fullmatch(value):
        return None
    try:
        date.fromisoformat(value)
    except ValueError:
        return None
    return value


def _optional_count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _sync_run(row: sqlite3.Row) -> SyncRun:
    return SyncRun(
        _id(row["id"]), _id(row["request_id"]), _fixed(row["trigger"], _TRIGGERS),
        _fixed(row["status"], sync_store.RUN_STATUSES) or "unknown",
        row["rc"] if type(row["rc"]) is int and row["rc"] in (0, 1, 2, 3, 4) else None,
        _utc(row["started_at"]), _utc(row["finished_at"]), _utc(row["b_utc"]), _utc(row["e_utc"]),
        _optional_count(row["requests"]), _optional_count(row["inserted"]), _optional_count(row["unchanged"]),
        _optional_count(row["conflicted_new"]), _optional_count(row["conflicted_known"]),
        _fixed(row["failure_code"], sync_layer.REASON_CODES),
        _fixed(row["deferred_reason"], sync_layer.REASON_CODES))


_RUN_COLUMNS = ("id, request_id, trigger, status, rc, started_at, finished_at, b_utc, e_utc, "
                "requests, inserted, unchanged, conflicted_new, conflicted_known, "
                "failure_code, deferred_reason")


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _sync_next(observed: HistorySync) -> tuple[NextAction, ...]:
    actions: list[NextAction] = []
    open_gaps = dict(observed.open_gaps)
    primary_open = bool(open_gaps.get("primary_exact") or open_gaps.get("unprocessed"))
    run = observed.last_run
    if run and run.status in ("failed", "partial", "interrupted"):
        if run.failure_code == "history_executor_unsupported":
            actions.append(NextAction.UPDATE_BRIDGE)
        elif run.failure_code == "history_completion_pending":
            actions.append(NextAction.CHECK_COMPLETION_PENDING)
        else:
            actions.append(NextAction.RUN_SYNC)
    if primary_open and not actions:
        actions.append(NextAction.RUN_SYNC)
    if primary_open or open_gaps.get("reference_suspected"):
        actions.append(NextAction.LIST_GAPS)
    if observed.open_conflicts or (run and run.status in ("completed_with_conflicts", "conflict_circuit_open")):
        actions.append(NextAction.LIST_CONFLICTS)
    return tuple(actions)


def _executor_configured(settings: Any) -> bool:
    try:
        return getattr(settings.datafeed.mt5, "history_executor_url", None) is not None
    except Exception:  # noqa: BLE001 - the flag alone is lost, never the block
        return False


def _int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _aware(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None


def _promote_record(conn: sqlite3.Connection, symbols: set[str]) -> PromoteObservation:
    """`alert_state` の写しの結果を読む。無ければ ``NONE``、壊れている・未知の版は
    ``UNKNOWN`` (どちらも status を落とさない)。固定語・数・時刻だけを取り出す。"""
    base = PromoteObservation(PromoteState.ENABLED)
    try:
        row = conn.execute("SELECT value FROM alert_state WHERE key=?",
                           (alert_state.HISTORY_PROMOTE_STATE_KEY,)).fetchone()
    except sqlite3.Error:
        return replace(base, record=PromoteRecord.UNKNOWN)
    if row is None:
        return base
    unknown = replace(base, record=PromoteRecord.UNKNOWN)
    try:
        data = json.loads(row[0])
    except (TypeError, ValueError, RecursionError):
        return unknown
    if (not isinstance(data, dict) or data.get("version") != 1
            or type(data.get("version")) is not int):
        return unknown
    last_run = _aware(data.get("last_run_at"))
    last_ok_raw = data.get("last_ok_at")
    last_ok = None if last_ok_raw is None else _aware(last_ok_raw)
    raw_pairs = data.get("pairs")
    if last_run is None or (last_ok_raw is not None and last_ok is None) or not isinstance(
            raw_pairs, dict):
        return unknown
    pairs = []
    for symbol in sorted(raw_pairs):
        item = raw_pairs[symbol]
        if symbol not in symbols:
            continue
        if not isinstance(item, dict) or not _one_of(item.get("result"), _PROMOTE_RESULTS):
            return unknown
        reason, last_bar_raw = item.get("reason"), item.get("last_bar")
        counts = [_int(item.get(k)) for k in ("inserted", "held_blocks", "mismatched")]
        last_bar = None if last_bar_raw is None else _aware(last_bar_raw)
        if None in counts or (last_bar_raw is not None and last_bar is None):
            return unknown
        pairs.append(PromotePair(symbol, item["result"], _fixed(reason, PROMOTE_REASONS),
                                 *counts, last_bar))
    return PromoteObservation(PromoteState.ENABLED, None, PromoteRecord.OK, last_run, last_ok,
                              tuple(pairs))


def _promote_observation(conn: sqlite3.Connection, settings: Any, auto: bool | None
                         ) -> PromoteObservation:
    """取引 pair の写しの状態。設定で無効・条件外なら理由だけ (記録は読まない)。"""
    if auto is False:
        return PromoteObservation(PromoteState.DISABLED, "auto_enabled_false")
    try:
        primary = settings.datafeed.primary
        symbols = set(settings.pairs)
    except Exception:  # noqa: BLE001 - the observation alone is lost
        return PromoteObservation(PromoteState.ENABLED, None, PromoteRecord.UNKNOWN)
    if primary != "mt5":
        return PromoteObservation(PromoteState.OUT_OF_SCOPE, "datafeed_primary_not_mt5")
    return _promote_record(conn, symbols)


STALL_OPEN_HOURS = 24
MISMATCH_DAYS_SHOWN = 3


def _open_hours_since(start: datetime, now: datetime) -> int:
    """`start` から `now` までの開場している時間数 (1 時間刻みで数え、上限を超えたら打ち切る)。"""
    count, cur = 0, start
    while cur < now and count < STALL_OPEN_HOURS:
        if is_market_open(cur):
            count += 1
        cur += timedelta(hours=1)
    return count


def _mismatches(item: dict) -> tuple[tuple[str, int], ...]:
    """食い違いの (日, 本数)。一覧の無い記録は `mismatch` の 1 件を読む。壊れた要素だけを捨てる。"""
    values = item.get("mismatches")
    if not isinstance(values, list):
        values = [item.get("mismatch")]
    return tuple(
        (value["day"], value["count"]) for value in values
        if isinstance(value, dict) and isinstance(value.get("day"), str)
        and _DAY.fullmatch(value["day"]) and _int(value.get("count")))


def _reference_record(conn: sqlite3.Connection, symbols: list[str], now: datetime
                      ) -> ReferenceObservation:
    """`alert_state` の参照銘柄の結果を読む。無ければ ``NONE``、壊れている・未知の版は ``UNKNOWN``
    (どちらも status を落とさない)。固定語・数・時刻・日付だけを取り出す。"""
    base = ReferenceObservation(PromoteState.ENABLED)
    unknown = replace(base, record=PromoteRecord.UNKNOWN)
    try:
        row = conn.execute("SELECT value FROM alert_state WHERE key=?",
                           (alert_state.HISTORY_REFERENCE_STATE_KEY,)).fetchone()
    except sqlite3.Error:
        return unknown
    if row is None:
        return base
    try:
        data = json.loads(row[0])
    except (TypeError, ValueError, RecursionError):
        return unknown
    if (not isinstance(data, dict) or data.get("version") != 1
            or type(data.get("version")) is not int):
        return unknown
    last_run = _aware(data.get("last_run_at"))
    last_ok_raw = data.get("last_ok_at")
    last_ok = None if last_ok_raw is None else _aware(last_ok_raw)
    raw = data.get("symbols")
    if last_run is None or (last_ok_raw is not None and last_ok is None) or not isinstance(raw, dict):
        return unknown
    found = []
    for symbol in symbols:
        item = raw.get(symbol)
        if item is None:
            continue
        if not isinstance(item, dict) or not _one_of(item.get("result"), REFERENCE_RESULTS):
            return unknown
        inserted, last_bar_raw = _int(item.get("inserted")), item.get("last_bar")
        last_bar = None if last_bar_raw is None else _aware(last_bar_raw)
        review = item.get("review_day")
        if review is not None and not (isinstance(review, str) and _DAY.fullmatch(review)):
            return unknown
        if inserted is None or (last_bar_raw is not None and last_bar is None):
            return unknown
        found.append(ReferenceSymbolResult(
            symbol, item["result"], _fixed(item.get("reason"), REFERENCE_REASONS), inserted,
            last_bar, review, _mismatches(item)))
    since = last_ok or _aware(data.get("first_run_at")) or last_run
    stalled = _open_hours_since(since, now) >= STALL_OPEN_HOURS
    return ReferenceObservation(
        PromoteState.ENABLED, None, PromoteRecord.OK, last_run, last_ok,
        _fixed(data.get("reason"), REFERENCE_REASONS), tuple(found), stalled)


def _reference_observation(conn: sqlite3.Connection, settings: Any, auto: bool | None,
                           now: datetime) -> ReferenceObservation:
    """参照銘柄の自動取得の状態。設定で無効・条件外なら理由だけ (記録は読まない)。"""
    if auto is False:
        return ReferenceObservation(PromoteState.DISABLED, "auto_enabled_false")
    try:
        if settings.datafeed.primary != "mt5":
            return ReferenceObservation(PromoteState.OUT_OF_SCOPE, "datafeed_primary_not_mt5")
        references = reference_symbols(settings)
        if not references:
            return ReferenceObservation(PromoteState.OUT_OF_SCOPE, "no_reference_symbols")
        if not settings.datafeed.mt5.bridge_url:
            return ReferenceObservation(PromoteState.OUT_OF_SCOPE, "bridge_url_not_set")
        if settings.backtest.base_interval not in SUPPORTED_INTERVALS:
            return ReferenceObservation(PromoteState.OUT_OF_SCOPE, "base_interval_unsupported")
    except Exception:  # noqa: BLE001 - the observation alone is lost
        return ReferenceObservation(PromoteState.ENABLED, None, PromoteRecord.UNKNOWN)
    return _reference_record(conn, references, now)


def _collect_sync(conn: sqlite3.Connection, settings: Any, dataset: Any,
                  now: datetime, lock_state: str = "unknown") -> HistorySync:
    """同期の永続表を最小列だけ読む。読取専用接続で、表が無ければ not_initialized。"""
    source, interval = dataset.source, dataset.base_interval
    executor = _executor_configured(settings)
    try:
        cfg = settings.backtest.history_sync
        auto, lookback = bool(cfg.auto_enabled), int(cfg.lookback_days)
    except Exception:  # noqa: BLE001
        auto, lookback = None, None
    try:
        holdout_start = in_sample_until(now, settings.backtest.holdout_months,
                                        base_interval=interval)
    except Exception:  # noqa: BLE001 - 案内の絞り込みだけを失う
        holdout_start = None
    common = dict(observed_at=now, source=source, base_interval=interval, auto_enabled=auto,
                  lookback_days=lookback, executor_unsupported=executor,
                  holdout_start=holdout_start)
    if source != "mt5":
        return HistorySync(SyncState.NOT_APPLICABLE, **common, effective_reason="source_not_mt5")
    try:
        present = _tables(conn)
        needed = {"history_sync_runs", "history_sync_series", "history_sync_series_state",
                  "history_sync_gaps"}
        if not needed <= present:
            return HistorySync(SyncState.NOT_INITIALIZED, **common,
                               promote=_promote_observation(conn, settings, auto),
                               reference=_reference_observation(conn, settings, auto, now),
                               next_actions=(NextAction.RESTART_TO_INTRODUCE_SYNC_SCHEMA,))
        where = "WHERE source=? AND interval=?"
        params = (source, interval)
        # 日を指定した照合は一部の日・銘柄しか見ないので、通常の同期の最後の回・成功に数えない。
        is_day = ("EXISTS (SELECT 1 FROM history_sync_series AS s "
                  "WHERE s.run_id=history_sync_runs.id AND s.range_kind=?)")

        def newest(condition: str) -> sqlite3.Row | None:
            return conn.execute(
                f"SELECT {_RUN_COLUMNS} FROM history_sync_runs {where} AND {condition} "
                "ORDER BY started_at DESC, id DESC LIMIT 1",
                (*params, sync_store.DAY_RANGE_KIND)).fetchone()
        last = newest(f"NOT {is_day}")
        success = newest(f"NOT {is_day} AND status='ok'")
        day_run = newest(is_day)
        symbols = (set(history_symbols(settings.pairs, settings.account_currency))
                   | set(settings.datafeed.watch_symbols))
        series = tuple(
            SyncSeries(r["symbol"], _utc(r["last_processed_e"]), _optional_count(r["attempts"]),
                       _utc(r["next_retry_at"]), _fixed(r["last_error"], sync_layer.REASON_CODES),
                       _fixed(r["last_health"], _HEALTH))
            for r in conn.execute(
                "SELECT symbol, last_processed_e, attempts, next_retry_at, last_error, last_health "
                f"FROM history_sync_series_state {where} AND symbol <> ? ORDER BY symbol",
                (*params, sync_store.CONTROL_SYMBOL)) if r["symbol"] in symbols)
        # 件数と一覧は同じ条件 (現在の銘柄集合・検証できる日付) で数える。
        listed = sorted(symbols)
        marks = ",".join("?" * len(listed))
        open_where = (f"{where} AND state='open' AND symbol IN ({marks}) "
                      "AND date(day_utc)=day_utc")
        open_params = (*params, *listed)
        gap_counts = {k: 0 for k in sync_store.GAP_KINDS}
        for r in conn.execute(f"SELECT kind, COUNT(*) FROM history_sync_gaps {open_where} "
                              "GROUP BY kind", open_params):
            if r[0] in gap_counts:
                gap_counts[r[0]] = _count(r[1])
        expired = conn.execute(
            f"SELECT COUNT(DISTINCT day_utc) FROM history_sync_gaps {where} AND state='expired'",
            params).fetchone()[0]
        suspected = tuple(
            SuspectedDay(r["symbol"], r["day_utc"], _optional_count(r["missing_count"]),
                         sync_store.read_gap_detail(r["detail_json"]))
            for r in conn.execute(
                "SELECT symbol, day_utc, missing_count, detail_json FROM history_sync_gaps "
                f"{open_where} AND kind='reference_suspected' ORDER BY symbol, day_utc LIMIT ?",
                (*open_params, _MAX_DAYS_SHOWN)))
        conflicts = 0
        if "history_conflicts" in present:
            conflicts = _count(conn.execute(
                f"SELECT COUNT(*) FROM history_conflicts {where} AND state='open'",
                params).fetchone()[0])
    except Exception:  # noqa: BLE001 - this block alone becomes unavailable
        return HistorySync(SyncState.UNAVAILABLE, **common, reason_code=ReasonCode.SYNC_QUERY_FAILED)
    last_run = None if last is None else _sync_run(last)
    last_day_run = None if day_run is None else _sync_run(day_run)
    if last_day_run is not None and last_day_run.status == "running" and lock_state == "free":
        last_day_run = replace(last_day_run, status="interrupted")
    primary_open = bool(gap_counts["primary_exact"] or gap_counts["unprocessed"])
    if last_run is None:
        state = SyncState.NEVER_RUN
    elif last_run.status == "running":
        if lock_state != "free":
            state = SyncState.RUNNING
        else:
            # 取得の lock が保持されていない running は強制終了などの停止の痕跡。
            last_run = replace(last_run, status="interrupted")
            state = SyncState.ATTENTION
    elif last_run.status in _DEFERRED_STATUSES and not primary_open:
        state = SyncState.DEFERRED
    elif last_run.status == "ok":
        state = SyncState.OK
    else:
        state = SyncState.ATTENTION
    observed = HistorySync(
        state, **common, promote=_promote_observation(conn, settings, auto),
        reference=_reference_observation(conn, settings, auto, now), last_run=last_run,
        last_success=None if success is None else _sync_run(success),
        last_day_run=last_day_run, series=series,
        open_gaps=tuple(gap_counts.items()), expired_days=_count(expired), suspected=suspected,
        open_conflicts=conflicts)
    return replace(observed, next_actions=_sync_next(observed))


def _evaluated_until(health: hh.HistoryHealth, dataset: Any
                     ) -> tuple[datetime | None, int | None]:
    """評価した最後の足 (全 pair のうち最も古い最新確定足) と、検査時点での遅れ (暦日)。
    どれかの pair に確定足が無ければ決められない。"""
    bars = [p.latest_confirmed for p in health.pairs]
    if not bars or any(b is None for b in bars):
        return None, None
    oldest = min(bars)
    return oldest, max(0, (health.checked_at - (oldest + dataset.width)).days)


def unavailable(now: datetime, reason: ReasonCode) -> HistoryStatus:
    return HistoryStatus(now, EvaluationHistory(State.UNAVAILABLE, reason))


def _next_actions(state: State) -> tuple[NextAction, ...]:
    if state in (State.STALE, State.GAP):
        return (NextAction.RUN_IMPORT,)
    if state is State.UNAVAILABLE:
        return (NextAction.CHECK_INPUTS_AND_RERUN,)
    return ()


def collect(root: Path, settings: Any, conn: sqlite3.Connection | None, tz: str,
            now: datetime, *, unavailable_reason: ReasonCode | None = None,
            lock_state: str = "unknown") -> HistoryStatus:
    """評価履歴の構造化結果。計算できなければ固定理由つきの unavailable。送出しない。

    `unavailable_reason` は呼出側が既に分かっている理由 (例: DB を開けなかった) を渡す。
    `tz` は表示専用で、ここでは使わない (renderer が換算する)。"""
    root = Path(root)
    try:
        if settings is None:
            return unavailable(now, ReasonCode.SETTINGS_UNAVAILABLE)
        dataset = settings.backtest.dataset()
        if dataset.unconfigured:
            return HistoryStatus(now, EvaluationHistory(
                State.NOT_CONFIGURED, None, source=dataset.source,
                base_interval=dataset.base_interval),
                HistorySync(SyncState.NOT_APPLICABLE, now, source=dataset.source,
                            base_interval=dataset.base_interval,
                            effective_reason="source_not_mt5",
                            executor_unsupported=_executor_configured(settings)))
        if conn is None:
            return unavailable(now, unavailable_reason or ReasonCode.DATABASE_UNAVAILABLE)
        grace = timedelta(seconds=settings.datafeed.closed_bar_grace_sec)
        path = history_evidence.no_bars_path(root)
        health = hh.evaluate_history(
            conn, dataset=dataset,
            pairs=history_symbols(settings.pairs, settings.account_currency), now=now,
            holdout_months=settings.backtest.holdout_months, grace=grace, no_bars_path=path)
        load_error = bool(health.detail and health.detail.startswith("NoBarsConfigError"))
        state = _VERDICT_STATE[health.verdict]
        reasons = tuple("unavailable" if r == hh.HISTORY_UNAVAILABLE else r for r in health.reasons)
        pairs = tuple(PairDiagnosis(
            p.symbol, tuple("unavailable" if r == hh.HISTORY_UNAVAILABLE else r
                            for r in p.reasons or (hh.HISTORY_READY,)),
            p.latest_stored, p.latest_confirmed, p.wall_gap, p.open_gap,
            p.market_present, p.market_expected, p.fill, p.worst_day,
            tuple(d for d, _m in p.missing_days)) for p in health.pairs)
        references = None
        if health.holdout_start is not None:
            try:
                references = _references(conn, settings, health, now)
            except Exception:  # noqa: BLE001 - one section must not hide the others
                references = References("holdout_zero_bar_days", now, health.holdout_start,
                                        health.holdout_end, True, ReasonCode.REFERENCE_QUERY_FAILED)
        try:
            observed = _collect_sync(conn, settings, dataset, now, lock_state)
        except Exception:  # noqa: BLE001 - one section must not hide the others
            observed = HistorySync(SyncState.UNAVAILABLE, now, reason_code=ReasonCode.SYNC_QUERY_FAILED,
                               source=dataset.source, base_interval=dataset.base_interval)
        evaluated_bar, days_behind = _evaluated_until(health, dataset)
        return HistoryStatus(now, EvaluationHistory(
            state, ReasonCode.HISTORY_CHECK_UNAVAILABLE if state is State.UNAVAILABLE else None,
            reasons, dataset.source, dataset.base_interval, health.checked_at,
            health.holdout_start, health.holdout_end, hh.GUARD_VERSION, hh.CALENDAR_VERSION,
            hh.threshold_snapshot(), pairs, dataset.width.total_seconds() / 60,
            _no_bars_info(root, health, load_error), references, _next_actions(state),
            evaluated_bar, days_behind), observed)
    except Exception:  # noqa: BLE001 - the block alone becomes unavailable
        return unavailable(now, ReasonCode.HISTORY_CHECK_UNAVAILABLE)


_NEXT_TEXT = {
    NextAction.RUN_IMPORT:
        "不足 pair・範囲を確認し、`afx history import --source {source}` "
        "(初回・holdout より古い履歴) か `afx history sync` (holdout 内の更新・穴修復) "
        "を実行 (daemon は止めなくてよい)、その後 `afx status`",
    NextAction.CHECK_INPUTS_AND_RERUN:
        "上の reason に沿って設定・DB・no-bars 一覧を確認し、`afx status` を再実行",
    NextAction.RESTART_TO_INTRODUCE_SYNC_SCHEMA:
        "daemon を再起動して同期の schema を導入し、`afx status` を再実行",
    NextAction.RUN_SYNC:
        "`afx history sync` を実行 (daemon は止めなくてよい。"
        "参照銘柄は手動の同期だけで取ります)、その後 `afx status`",
    NextAction.LIST_GAPS:
        "`afx history gaps list` で範囲を確認 (自動修復の予定はありません)",
    NextAction.UPDATE_BRIDGE:
        "bridge を更新し、`afx history sync` を再実行 (取得は停止中)",
    NextAction.CHECK_COMPLETION_PENDING:
        "完了証拠を確認できるまで取得を停止し、bridge の保守復旧手順を確認",
    NextAction.LIST_CONFLICTS:
        "`afx history conflicts list` / `show <id>` で確認 (置換は `resolve` で、daemon は止めなくてよい)",
}


def _reference_lines(refs: References, tz: str) -> list[str]:
    if refs.unavailable:
        return [f"  references: unavailable ({refs.reason_code.value})"]
    if not refs.symbols:
        return [f"  references: {NO_REFERENCE_LINE}"]
    lines = [f"  references: {REFERENCES_HEADING}"]
    suspected = False
    for item in refs.symbols:
        if item.unavailable:
            lines.append(f"    {item.symbol}: unavailable ({item.reason_code.value})")
            continue
        suspected = suspected or bool(item.zero_bar_dates)
        lines.append(f"    {item.symbol}: {_days(list(item.zero_bar_dates))}")
    if suspected:
        lines.append(f"  note: {REFERENCE_NOTE}")
    return lines


def _number(value: int | None) -> str:
    return "-" if value is None else str(value)


def _sync_run_line(label: str, run: SyncRun | None, tz: str) -> str:
    if run is None:
        return f"  {label}: none"
    span = f"{_shown(run.range_start, tz)} .. {_shown(run.range_end, tz)}"
    fixed = [f"status={run.status}", f"rc={'-' if run.rc is None else run.rc}"]
    for key, value in (("run", run.run_id), ("request", run.request_id),
                       ("trigger", run.trigger), ("error", run.failure_code),
                       ("deferred", run.deferred_reason)):
        if value:
            fixed.append(f"{key}={value}")
    return (f"  {label}: {' '.join(fixed)} started {_shown(run.started_at, tz)} "
            f"finished {_shown(run.finished_at, tz)} range {span} requests={_number(run.requests)} "
            f"inserted={_number(run.inserted)} unchanged={_number(run.unchanged)} "
            f"conflicted={_number(run.conflicted_new)}+{_number(run.conflicted_known)}")


def _suspect_text(item: SuspectedDay) -> str:
    detail = sync_store.gap_detail_text(item.detail)
    missing = "" if item.missing_count is None else f" bars={item.missing_count}"
    return f"    {item.symbol} {item.day}{missing}" + (f" {detail}" if detail else "")


def _promote_lines(promote: PromoteObservation | None, tz: str) -> list[str]:
    head = "  trading pairs: auto copy of ingested bars"
    if promote is None:
        return [f"{head} unknown"]
    if promote.state is PromoteState.DISABLED:
        return [f"{head} disabled (backtest.history_sync.auto_enabled=false)"]
    if promote.state is PromoteState.OUT_OF_SCOPE:
        return [f"{head} not applicable (datafeed.primary is not mt5)"]
    if promote.record is PromoteRecord.NONE:
        return [f"{head} enabled; no record yet"]
    if promote.record is PromoteRecord.UNKNOWN:
        return [f"{head} enabled; the last result is unreadable"]
    lines = [f"{head} enabled; last run {_shown(promote.last_run_at, tz)} "
             f"(last ok {_shown(promote.last_ok_at, tz)})"]
    for item in promote.pairs:
        cause = "" if item.reason is None else f" ({item.reason})"
        lines.append(f"    {item.symbol}: {item.result}{cause} last bar {_shown(item.last_bar, tz)} "
                     f"inserted={item.inserted} held={item.held_blocks}")
    mismatched = sum(item.mismatched for item in promote.pairs)
    if mismatched:
        lines.append(f"    既にある足と違う: {mismatched} 本 "
                     "(自動では直さない。日が分かれば `afx history sync --day <日>` で取り直して照合・記録できます"
                     "。取り直しても食い違いが出ない場合は、そのままでよい)")
    return lines


def _day_can_be_checked(day: str, now: datetime, holdout_start: datetime | None) -> bool:
    """`--day` が受け付ける UTC 日か: 全部確定していて (終わりから 1 時間の余裕を見る)、
    holdout の始まり以後。"""
    start = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
    return (start + timedelta(days=1, hours=1) <= now
            and (holdout_start is None or start >= holdout_start))


def _auto_reference_lines(ref: ReferenceObservation | None, tz: str, now: datetime,
                          holdout_start: datetime | None = None) -> list[str]:
    head = REFERENCE_HEAD
    if ref is None:
        return [f"{head} unknown"]
    if ref.state is PromoteState.DISABLED:
        return [f"{head} disabled (backtest.history_sync.auto_enabled=false); "
                f"{REFERENCE_MANUAL_NOTE}"]
    if ref.state is PromoteState.OUT_OF_SCOPE:
        return [f"{head} not applicable ({ref.reason}); {REFERENCE_MANUAL_NOTE}"]
    if ref.record is PromoteRecord.NONE:
        return [f"{head} enabled; no record yet"]
    if ref.record is PromoteRecord.UNKNOWN:
        return [f"{head} enabled; the last result is unreadable"]
    ended = "" if ref.round_reason is None else f"; the round ended: {ref.round_reason}"
    lines = [f"{head} enabled; last run {_shown(ref.last_run_at, tz)} "
             f"(last complete {_shown(ref.last_ok_at, tz)}){ended}"]
    for item in ref.symbols:
        cause = "" if item.reason is None else f" ({item.reason})"
        review = "" if item.review_day is None else f" reviewed to {item.review_day}"
        lines.append(f"    {item.symbol}: {item.result}{cause} last bar {_shown(item.last_bar, tz)} "
                     f"inserted={item.inserted}{review}")
        if item.mismatches:
            days = "、".join(day for day, _count in item.mismatches[:MISMATCH_DAYS_SHOWN])
            rest = len(item.mismatches) - MISMATCH_DAYS_SHOWN
            more = f" ほか {rest} 日" if rest > 0 else ""
            final = [d for d, _c in item.mismatches
                     if _day_can_be_checked(d, now, holdout_start)][:MISMATCH_DAYS_SHOWN]
            if final:
                command = " ".join(f"--day {d}" for d in final)
                how = (f"`afx history sync {command} --symbol {item.symbol}` "
                       "で取り直して照合・記録できます")
            else:
                how = ("`afx history sync --day <日>` で照合できるのは、全部確定した (翌日以後の) "
                       "holdout の始まり以後の日だけです")
            lines.append(f"      既にある足と違う: {sum(c for _d, c in item.mismatches)} 本 ({days}{more}、"
                         f"自動では直さない。{how}。取り直しても食い違いが出ない場合は、そのままでよい)")
    if ref.stalled:
        lines.append(f"    note: no complete round for {STALL_OPEN_HOURS} open hours "
                     "(通知はしない。参照の不足は審査を止めない)")
    return lines


def _next_line(action: NextAction, sync: HistorySync) -> str:
    ref = sync.reference
    if (action is NextAction.RUN_SYNC and ref is not None
            and ref.state is PromoteState.ENABLED):
        return ("`afx history sync` を実行 (daemon は止めなくてよい。"
                "参照銘柄は自動で取るので、次の回を待つ。手動は初回・60 日を超える遅れ・"
                "21 日より古い穴・食い違いの照合 (`--day <日>`) のとき)、その後 `afx status`")
    return _NEXT_TEXT[action]


def render_sync(sync: HistorySync | str, tz: str) -> tuple[str, ...]:
    """同期の観測を並べる。固定語と件数・時刻だけで、自由な文字列・URL は出さない。"""
    if not isinstance(sync, HistorySync):
        return (f"history sync: {NOT_COLLECTED}",)
    if sync.state is SyncState.NOT_INITIALIZED:
        lines = [NOT_INITIALIZED_LINE]
    elif sync.state is SyncState.NOT_APPLICABLE:
        lines = [f"history sync: not_applicable ({sync.effective_reason})"]
    elif sync.state is SyncState.UNAVAILABLE:
        lines = ["history sync: unavailable", f"  reason: {sync.reason_code.value}"]
    elif sync.state is SyncState.RUNNING:
        lines = [f"history sync: running (開始 {_shown(sync.last_run.started_at, tz)})"]
    elif sync.state is SyncState.DEFERRED:
        run = sync.last_run
        lines = [f"history sync: {run.status} ({run.deferred_reason or run.failure_code or '-'})"]
    else:
        lines = [f"history sync: {sync.state.value}"]
    if sync.state not in (SyncState.NOT_APPLICABLE, SyncState.NOT_INITIALIZED,
                          SyncState.UNAVAILABLE):
        lines.append(f"  {SYNC_SCOPE_NOTE}")
    if sync.state not in (SyncState.NOT_APPLICABLE, SyncState.UNAVAILABLE):
        lines += _promote_lines(sync.promote, tz)
        lines += _auto_reference_lines(sync.reference, tz, sync.observed_at, sync.holdout_start)
    if sync.state in (SyncState.OK, SyncState.NEVER_RUN, SyncState.RUNNING, SyncState.DEFERRED,
                      SyncState.ATTENTION):
        lines.append(_sync_run_line("last run", sync.last_run, tz))
        lines.append(_sync_run_line("last success", sync.last_success, tz))
        if sync.last_day_run is not None:
            lines.append(_sync_run_line("last --day run", sync.last_day_run, tz))
        for item in sync.series:
            retry = "-" if item.next_retry_at is None else _shown(item.next_retry_at, tz)
            cursor = ("uninitialized" if item.last_processed_e is None
                      else _shown(item.last_processed_e, tz))
            lines.append(f"  series {item.symbol}: cursor {cursor} attempts={_number(item.attempts)} "
                         f"next retry {retry} error={item.last_error or '-'} "
                         f"health={item.last_health or '-'}")
        gaps = " ".join(f"{k}={n}" for k, n in sync.open_gaps)
        lines.append(f"  open gaps: {gaps}")
        if sync.expired_days:
            lines.append(f"  expired: holdout 外、自動修復なし {sync.expired_days} 日")
        lines.append(f"  open conflicts: {sync.open_conflicts}")
        if sync.suspected:
            lines.append("  reference_suspected (商品休場を含む疑い。採用可能とは解釈しない):")
            lines += [_suspect_text(item) for item in sync.suspected]
            more = dict(sync.open_gaps).get("reference_suspected", 0) - len(sync.suspected)
            if more > 0:
                lines.append(f"    (+{more} more)")
        lines.append(f"  observed at {_shown(sync.observed_at, tz)}")
    if sync.executor_unsupported:
        lines.append(f"  {EXECUTOR_UNSUPPORTED_LINE}")
    lines += [f"  next: {_next_line(a, sync)}" for a in sync.next_actions]
    return tuple(lines)


def render_eval_window(value: Any) -> tuple[str, ...]:
    """評価区間の最後の run の記録。記録の読取が無い間は未収集のまま示し、同期からは再生成しない。"""
    if value == NOT_COLLECTED:
        return (f"eval_window: {NOT_COLLECTED}",)
    return ()


def render(status: HistoryStatus, tz: str) -> tuple[str, ...]:
    """表示 tz の文字列行。構造化結果の値を並べるだけで判定はしない。"""
    h = status.evaluation_history
    if h.state is State.NOT_CONFIGURED:
        return ("evaluation history: not configured (backtest.eval_source is none)",
                *(render_sync(status.history_sync, tz) if isinstance(status.history_sync, HistorySync)
                  and status.history_sync.executor_unsupported else ()))
    if h.state is State.UNAVAILABLE and h.source is None:
        return (UNAVAILABLE_LINE, f"  reason: {h.reason_code.value}",
                *(f"  next: {_NEXT_TEXT[a]}" for a in h.next_actions or _next_actions(h.state)))
    lines = [f"evaluation history: {_STATE_SHOWN.get(h.state, h.state.value)}" + (f" ({','.join(h.reasons)})" if len(h.reasons) > 1 else ""),
             f"  dataset: {h.source} {h.base_interval}  checked at {_shown(h.checked_at, tz)}",
             *([f"  評価は {_shown(h.evaluated_bar, tz)} の足まで ({h.days_behind} 日遅れ)"]
               if h.evaluated_bar is not None else []),
             f"  rules: guard v{h.guard_version} calendar {h.calendar_version} thresholds "
             f"{h.thresholds}"]
    if h.reason_code is not None:
        lines.append(f"  reason: {h.reason_code.value}")
    if h.holdout_start is not None:
        lines.append(f"  window: {_shown(h.holdout_start, tz)} .. {_shown(h.holdout_end, tz)}")
    for pair in h.pairs:
        lines.append(f"  pair {pair.symbol}: " + ",".join(pair.reasons))
        stored = "unavailable" if pair.latest_stored is None else _shown(pair.latest_stored, tz)
        lines.append(f"    latest stored {stored}; latest confirmed "
                     f"{_shown(pair.latest_confirmed, tz)}; wall gap {_hours(pair.wall_gap)}; "
                     f"open-time gap {_hours(pair.open_gap)}")
        if pair.fill is not None:
            worst = ("none" if pair.worst_day is None else
                     f"{pair.worst_day[0].isoformat()} missing {pair.worst_day[1]} bars "
                     f"({pair.worst_day[1] * h.width_minutes:.0f} min)")
            lines.append(f"    holdout present {pair.present} / expected "
                         f"{pair.expected} = {float(pair.fill) * 100:.2f}%; worst day {worst}")
            lines.append("    days missing over 60 min: " + _days(list(pair.missing_days)))
    if h.references is not None:
        lines += _reference_lines(h.references, tz)
    if h.no_bars is not None:
        lines += _no_bars_lines(h.no_bars, tz)
    lines += [f"  next: {_NEXT_TEXT[a].format(source=h.source)}" for a in h.next_actions]
    lines += render_sync(status.history_sync, tz)
    lines += render_eval_window(status.eval_window)
    return tuple(lines)
