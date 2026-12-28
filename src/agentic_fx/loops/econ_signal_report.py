"""指標回避帯・signal 採否・shadow・slice 容量の人間向け集計と、親専有の日次 report。

status と日次 report が同じ集計を使う。agent の prompt・tool・worker へは渡さない。
読む接続は呼び出し側が用意した読み取り接続だけで、書くのは report file だけである。
"""
from __future__ import annotations

from agentic_fx.store import signal_shadow

import copy
import logging
import os
import re
import secrets
import sqlite3
from collections import Counter
import stat
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping

from agentic_fx._safe_error import safe_error_text
from agentic_fx.core import display_time, market_hours
from agentic_fx.analytics import econ_reactions
from agentic_fx.store import econ_reaction_values, ohlcv_slices, signal_forward, signals

_log = logging.getLogger("agentic_fx.loops.econ_signal_report")

#: abandoned を理由別に件数表示する 7 語。cleanup と legacy は別枠。
ABANDON_REASONS = (
    "freshness_expired", "requeued_expired", "retry_exhausted", "source_inactive",
    "normalization_failed", "deploy_op", "deploy_linked")

#: mission の既知の終端。`system_filtered` は帯内の system 却下、`stopped` は daemon の
#: 停止による打ち切りで、どちらも失敗ではない。
KNOWN_MISSION_TERMINALS = ("completed", "failed", "skipped", "system_filtered",
                           "stopped")

#: byte 比較の対象にする slice 関連の 7 表 (とその index)。
SLICE_RELATED_TABLES = frozenset({
    "signal_decisions", "signal_shadow", "ohlcv_slice_sets", "ohlcv_slices",
    "ohlcv_slice_generations", "econ_reaction_keys", "econ_reaction_values"})

REPORT_DIR_NAME = "econ_signal"

#: 未知の decision 種別をまとめる内訳の key と表示語。
OTHER_KIND = "other"
OTHER_LABEL = "その他"

_EPOCH = datetime(2000, 1, 1, tzinfo=timezone.utc)


# --- worker の生死 ---------------------------------------------------------

class WorkerHealth:
    """slice worker の thread を status から観測するための入れ物。

    thread を作る側 (`run_service`) が、thread を start する直前に `attach` を呼ぶ。
    `mark_start_failed` は thread が起動していないときだけ呼ぶ。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._start_failed = False

    def attach(self, thread: threading.Thread | None) -> None:
        with self._lock:
            self._thread = thread

    def mark_start_failed(self) -> None:
        with self._lock:
            self._start_failed = True

    def state(self) -> str:
        """`alive` / `stopped` (起動した thread が終わった) / `start_failed` / `not_started`。"""
        with self._lock:
            thread, failed = self._thread, self._start_failed
        if failed:
            return "start_failed"
        if thread is None or thread.ident is None:
            return "not_started"
        return "alive" if thread.is_alive() else "stopped"


# --- 容量 --------------------------------------------------------------------

def slice_related_bytes(conn: sqlite3.Connection) -> int:
    """slice 関連 7 表とその index の bytes (`dbstat` を対象の名前で絞って合計)。

    全 DB を走査せず、対象の表と index の名前ごとに読む。`dbstat` は page 単位の行を
    返すので、呼び出し側の progress handler で途中から打ち切れる (集計 mode では
    1 つの b-tree を 1 回の呼出しで走査し切るため、打ち切れない)。"""
    marks = ",".join("?" * len(SLICE_RELATED_TABLES))
    began = not conn.in_transaction
    if began:
        # 名前ごとの query が同じ snapshot を読むよう、1 つの読取 transaction で囲む。
        conn.execute("BEGIN")
    try:
        names = [name for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','index') "
            f"AND tbl_name IN ({marks})", tuple(sorted(SLICE_RELATED_TABLES)))]
        total = 0
        for name in names:
            total += conn.execute(
                "SELECT COALESCE(SUM(pgsize), 0) FROM dbstat WHERE name = ?",
                (name,)).fetchone()[0]
    except BaseException:
        if began and conn.in_transaction:
            conn.rollback()
        raise
    if began:
        conn.execute("COMMIT")
    return int(total)


_EMPTY_BASELINE: list[int] = []


def empty_slice_bytes() -> int:
    """空の DDL だけの DB での slice 関連 bytes。実行時の増分の起点。"""
    if not _EMPTY_BASELINE:
        from agentic_fx.store.db import init_db
        probe = sqlite3.connect(":memory:")
        probe.row_factory = sqlite3.Row
        try:
            init_db(probe)
            _EMPTY_BASELINE.append(slice_related_bytes(probe))
        finally:
            probe.close()
    return _EMPTY_BASELINE[0]


def _file_bytes(path: Path) -> dict:
    out = {}
    for key, suffix in (("db_bytes", ""), ("wal_bytes", "-wal")):
        try:
            out[key] = os.stat(f"{path}{suffix}").st_size
        except OSError:
            out[key] = 0 if suffix else None
    return out


def _free_bytes(path: Path) -> int | None:
    try:
        stat = os.statvfs(path.parent)
    except OSError:
        return None
    return stat.f_bavail * stat.f_frsize


def capacity_status(plan, *, rows: int, slice_bytes: int | None, db_path: Path | None,
                    free_bytes: int | None = None, base_bytes: int | None = None,
                    slice_bytes_measured_at: datetime | None = None,
                    measure_outcome: str | None = None,
                    measure_elapsed_sec: float | None = None,
                    bytes_stale: bool | None = None) -> dict:
    """容量の表示項目。`plan` は `ohlcv_slices.CapacityPlan`。

    byte の比較値は B0 に、空 DDL からの slice 関連 bytes の増分だけを足したもの。
    `slice_bytes` が None は未測定 (測る側がまだ測っていない)。`bytes_stale` は測った値が
    測定間隔の 2 倍より古いこと、`measure_outcome` / `measure_elapsed_sec` は直近の測定の
    結果 (ok / aborted / failed) と経過時間。"""
    level_rows = ohlcv_slices.capacity_level(rows, plan.rows)
    used_bytes = None
    level_bytes = None
    if slice_bytes is not None:
        baseline = empty_slice_bytes() if base_bytes is None else base_bytes
        used_bytes = ohlcv_slices.SLICE_BASE_BYTES + max(0, slice_bytes - baseline)
        level_bytes = ohlcv_slices.capacity_level(used_bytes, plan.bytes)
    level = max((level_rows, level_bytes or "ok"),
                key=("ok", "warn", "full").index)
    files = _file_bytes(db_path) if db_path is not None else {}
    return {
        "signal_daily": plan.signals.value,
        "signal_producer": plan.signals.producer,
        "signal_override": plan.signals.override,
        "capacity_override_below_producer": plan.signals.below_producer,
        "rows": rows, "row_capacity": plan.rows, "row_level": level_rows,
        "slice_bytes": slice_bytes, "used_bytes": used_bytes,
        "slice_bytes_measured_at": (None if slice_bytes_measured_at is None
                                    else slice_bytes_measured_at.isoformat()),
        "slice_bytes_stale": bytes_stale,
        "measure_outcome": measure_outcome,
        "measure_elapsed_sec": measure_elapsed_sec,
        "byte_capacity": plan.bytes, "byte_level": level_bytes,
        "base_bytes": ohlcv_slices.SLICE_BASE_BYTES,
        "bytes_per_row": ohlcv_slices.SLICE_BYTES_PER_ROW,
        "level": level,
        "free_bytes": free_bytes if free_bytes is not None
        else (_free_bytes(db_path) if db_path is not None else None),
        **files,
    }


def stored_slice_rows(conn: sqlite3.Connection, *, now: datetime | None = None) -> int:
    """purge していない set が持つ slice 行数。

    保持期限内の complete は `expected_rows` (set の表は小さく、slice 行の全走査を
    しない)。保持期限を過ぎて purge 中の complete / unrecoverable と、complete でない
    set (staging など) は今ある行数。1 つの SELECT で読むので同じ snapshot になる。"""
    cutoff = signals.utc_iso((now or datetime.now(timezone.utc))
                             - timedelta(days=ohlcv_slices.RETENTION_DAYS))
    row = conn.execute(
        "SELECT "
        "(SELECT COALESCE(SUM(expected_rows), 0) FROM ohlcv_slice_sets "
        " WHERE purged_at IS NULL AND state = 'complete' AND created_at >= :cutoff) "
        "+ (SELECT COUNT(*) FROM ohlcv_slices WHERE set_id IN "
        "   (SELECT id FROM ohlcv_slice_sets WHERE purged_at IS NULL "
        "    AND (state != 'complete' OR created_at < :cutoff)))",
        {"cutoff": cutoff}).fetchone()
    return int(row[0])


class CapacityReader:
    """容量の表示値の読み手。行数は set の表から出す。slice 関連 bytes は表の全域を
    読む重い集計なので status の要求では測らず、`bytes_source` (slice worker が定期に
    測って保持した値と時刻) を読むだけにする。"""

    def __init__(self, plan_fn: Callable[[], object], db_path: Path, *,
                 bytes_source: Callable[[], tuple[object, datetime] | None]
                 | None = None,
                 clock: Callable[[], datetime] | None = None,
                 measure_info_source: Callable[[], dict | None] | None = None
                 ) -> None:
        self._clock = clock
        self._measure_info_source = measure_info_source
        self._plan_fn = plan_fn
        self._db_path = Path(db_path)
        self._bytes_source = bytes_source

    def attach_bytes_source(
            self, source: Callable[[], tuple[object, datetime] | None]) -> None:
        self._bytes_source = source

    def attach_measure_info_source(
            self, source: Callable[[], dict | None]) -> None:
        self._measure_info_source = source

    def _measure_info(self) -> dict:
        try:
            info = None if self._measure_info_source is None else self._measure_info_source()
        except Exception:  # noqa: BLE001
            return {}
        return info if type(info) is dict else {}

    def _measured(self) -> tuple[int | None, datetime | None]:
        measured = None if self._bytes_source is None else self._bytes_source()
        if measured is None:
            return None, None
        value, at = measured
        if type(value) is not int:
            return None, None
        return value, at

    def status(self, conn: sqlite3.Connection) -> dict:
        plan = self._plan_fn()
        size, at = self._measured()
        info = self._measure_info()
        now = datetime.now(timezone.utc) if self._clock is None else self._clock()
        interval = info.get("interval_sec")
        stale = None
        if at is not None and type(interval) in (int, float) and interval > 0:
            stale = (now - at).total_seconds() > 2 * interval
        elapsed = info.get("elapsed_sec")
        return capacity_status(plan, rows=stored_slice_rows(conn, now=now),
                               slice_bytes=size, db_path=self._db_path,
                               slice_bytes_measured_at=at,
                               measure_outcome=info.get("last_outcome"),
                               measure_elapsed_sec=(
                                   elapsed if type(elapsed) in (int, float) else None),
                               bytes_stale=stale)


# --- abandoned と mission の終端 -------------------------------------------

def abandoned_status(conn: sqlite3.Connection, *, now: datetime,
                     total_agg: dict | None = None) -> dict:
    """abandoned を `abandoned_at` で帰属させた理由別件数。

    `total` は累計 (時刻の無い `legacy_unknown` を除く)、`latest_day` は直近運用日。
    `cleanup` と `legacy_unknown` は別枠で、decision の母数には合算しない。"""
    day_start = market_hours.trading_day_start(now)
    until = now + timedelta(minutes=1)
    total = total_agg if total_agg is not None else signals.human_signal_aggregates(
        conn, since=_EPOCH, until=until)
    latest = signals.human_signal_aggregates(conn, since=day_start, until=until)

    def by_reason(counts: dict) -> dict:
        return {reason: counts.get(reason, 0) for reason in ABANDON_REASONS}

    return {
        "total": by_reason(total["abandoned"]),
        "latest_day": by_reason(latest["abandoned"]),
        "latest_day_start": day_start.isoformat(),
        "cleanup": {"total": total["cleanup"], "latest_day": latest["cleanup"]},
        "legacy_unknown_total": total["legacy_unknown_total"],
    }


def decision_status(conn: sqlite3.Connection, *, since: datetime,
                    until: datetime, agg: dict | None = None) -> dict:
    """decision 行だけを母数にした accept / reject の件数。abandoned は入れない。"""
    if agg is None:
        agg = signals.human_signal_aggregates(conn, since=since, until=until)
    counts: dict[str, int] = {}
    for row in agg["decisions"]:
        key = row["decision"] if row["decision"] == "accept" else (
            f"reject:{row['actor']}:{row['reject_code']}")
        counts[key] = counts.get(key, 0) + row["count"]
    return {"total": sum(counts.values()), "by_kind": counts}


def mission_status_counts(conn: sqlite3.Connection, *, since: datetime,
                          until: datetime) -> dict:
    """期間に始まった mission の status 別件数。`system_filtered` は既知の終端で、
    failed にも running にも数えない。未知の status は `other` にまとめる。"""
    out = {status: 0 for status in (*KNOWN_MISSION_TERMINALS, "running")}
    out["other"] = 0
    rows = conn.execute(
        "SELECT status, COUNT(*) FROM missions WHERE datetime(started_at) >= "
        "datetime(?) AND datetime(started_at) < datetime(?) GROUP BY status",
        (since.isoformat(), until.isoformat())).fetchall()
    for status, count in rows:
        out[status if status in out else "other"] += count
    return out


def shadow_status(conn: sqlite3.Connection) -> list[dict]:
    """shadow を decision 種別 × 状態 × 結果に分けた件数と、今の版の pnl_pips の平均。
    前の版の終端があればその件数、データ不足の行には理由の内訳も持つ。"""
    version = signal_shadow.RULE_VERSION
    rows = conn.execute(
        "SELECT decision, actor, reject_code, state, result_code, COUNT(*) AS n, "
        "AVG(CASE WHEN rule_version = ? THEN pnl_pips END) AS avg_pnl_pips, "
        "SUM(CASE WHEN rule_version <> ? "
        "AND state IN ('resolved','expired') THEN 1 ELSE 0 END) AS legacy_rule_count "
        "FROM signal_scores "
        "GROUP BY decision, actor, reject_code, state, result_code "
        "ORDER BY decision, actor, reject_code, state, result_code",
        (version, version)).fetchall()
    result = [dict(zip(("decision", "actor", "reject_code", "state", "result_code",
                        "n", "avg_pnl_pips", "legacy_rule_count"), tuple(row))) for row in rows]
    reasons: dict[tuple, Counter] = {}
    for *key, reason, count in conn.execute(
            "SELECT decision, actor, reject_code, state, result_code, insufficient_reason, "
            "COUNT(*) FROM signal_scores WHERE result_code = ? "
            "GROUP BY decision, actor, reject_code, state, result_code, insufficient_reason",
            (signal_shadow.RESULT_DATA_INSUFFICIENT,)):
        reasons.setdefault(tuple(key), Counter())[signal_forward.data_reason_key(reason)] += count
    for row in result:
        if not row["legacy_rule_count"]:
            row.pop("legacy_rule_count")
        found = reasons.get(tuple(row[k] for k in (
            "decision", "actor", "reject_code", "state", "result_code")))
        if found:
            row["insufficient_reasons"] = dict(sorted(found.items()))
    return result


_REACTION_COUNTS = ("n", "unique_ts_n", "unresolvable_n")
_REACTION_NUMBERS = ("range_median", "range_p75", "abs_median", "abs_p75",
                     "net_median", "net_p75", "close_change_median")
_REACTION_KIND_ORDER = {"importance": 0, "name": 1}


def reaction_status(conn: sqlite3.Connection, *,
                    pair_currencies: Mapping[str, tuple[str, str]]) -> dict:
    """人間面の反応統計。床未満の束も n と数値を出す (agent 面の床は適用しない)。

    importance の束を先、name の束を後に、通貨・key・窓の順に並べる。"""
    bundles = []
    for stat_row in econ_reactions.aggregate(econ_reaction_values.load_samples(conn)):
        row = {"currency": stat_row.currency, "kind": stat_row.kind,
               "key": stat_row.key, "window_min": stat_row.window_min}
        for field in _REACTION_COUNTS:
            row[field] = getattr(stat_row, field)
        for field in _REACTION_NUMBERS:
            value = getattr(stat_row, field)
            row[field] = None if value is None else round(float(value), 2)
        bundles.append(row)
    bundles.sort(key=lambda r: (_REACTION_KIND_ORDER.get(r["kind"], 2), r["currency"],
                                r["key"], r["window_min"]))
    return {"floor": econ_reactions.AGENT_FLOOR, "bundles": bundles,
            "backlog": econ_reaction_values.backlog_counts(
                conn, pair_currencies=pair_currencies)}


def econ_signal_status(conn: sqlite3.Connection, *, now: datetime,
                       capacity: CapacityReader | None,
                       worker: WorkerHealth | None,
                       pair_currencies: Mapping[str, tuple[str, str]] | None = None) -> dict:
    """`afx ctl status` に足す項目。節ごとに失敗を隔離し、取れない節は None にする。
    反応統計の節は、通貨の対応表 (`pair_currencies`) を渡されたときだけ足す。"""
    out: dict = {}

    def section(name: str, fn):
        try:
            out[name] = fn()
        except Exception as exc:  # noqa: BLE001
            _log.warning("econ signal status %s unavailable: %s", name,
                         safe_error_text(exc))
            out[name] = None

    day_start = market_hours.trading_day_start(now)
    until = now + timedelta(minutes=1)
    # 全期間の集計は 1 回だけ走らせ、abandoned と decisions が同じ結果を読む。
    total_agg: dict = {}

    def shared_total() -> dict:
        if "agg" not in total_agg:
            total_agg["agg"] = signals.human_signal_aggregates(
                conn, since=_EPOCH, until=until)
        return total_agg["agg"]

    section("abandoned",
            lambda: abandoned_status(conn, now=now, total_agg=shared_total()))
    section("decisions", lambda: decision_status(
        conn, since=_EPOCH, until=until, agg=shared_total()))
    section("missions_latest_day",
            lambda: mission_status_counts(conn, since=day_start, until=until))
    section("shadow", lambda: shadow_status(conn))
    section("slice_capacity",
            lambda: None if capacity is None else capacity.status(conn))
    if pair_currencies is not None:
        section("reaction", lambda: reaction_status(conn, pair_currencies=pair_currencies))
    out["slice_worker"] = "unknown" if worker is None else worker.state()
    return out


def display_mission_status(status: object) -> str:
    """mission の status の表示。`system_filtered` は帯内で見送った既知の終端で、
    失敗や実行中ではないことを添える。"""
    if status == "system_filtered":
        return "system_filtered (filtered, not failed)"
    if status == "stopped":
        return "stopped (停止で打ち切り、失敗ではない)"
    return str(status)


def format_econ_lines(econ: dict | None, tz: str = "UTC") -> list[str]:
    """`econ_signal_status` の値を人が読む行にする。取れない節は unavailable。
    時刻は表示 tz (`tz`) の offset 付きに換算する。換算できなければ元の表記。"""
    if not isinstance(econ, dict):
        return []
    lines = ["econ signal:" + (f" worker={econ['slice_worker']}"
                              if "slice_worker" in econ else "")]
    dec = econ.get("decisions")
    lines.append("  decisions: " + ("unavailable" if dec is None else
                 f"{_fmt(dec.get('total'))} " + ", ".join(
                     f"{OTHER_LABEL if k == OTHER_KIND else k}={_fmt(v)}"
                     for k, v in sorted((dec.get("by_kind") or {}).items()))).rstrip())
    ab = econ.get("abandoned")
    if ab is None:
        lines.append("  abandoned: unavailable")
    else:
        day, total = ab.get("latest_day") or {}, ab.get("total") or {}
        parts = [f"{r}={_fmt(day.get(r))}/{_fmt(total.get(r))}"
                 for r in ABANDON_REASONS if total.get(r) or day.get(r)]
        lines.append("  abandoned (latest day/total): "
                     + (", ".join(parts) if parts else "none"))
        cleanup = ab.get("cleanup") or {}
        lines.append(f"  cleanup={_fmt(cleanup.get('latest_day'))}/{_fmt(cleanup.get('total'))} "
                     f"legacy_unknown={_fmt(ab.get('legacy_unknown_total'))}")
    miss = econ.get("missions_latest_day")
    if miss is not None:
        lines.append(f"  missions (latest day): "
                     f"system_filtered={_fmt(miss.get('system_filtered'))} "
                     f"failed={_fmt(miss.get('failed'))} running={_fmt(miss.get('running'))} "
                     f"stopped={_fmt(miss.get('stopped'))}")
    shadow = econ.get("shadow")
    if shadow is not None:
        lines.append("  shadow: " + (", ".join(
            f"{_shadow_label(row)}={_fmt(row.get('n'))}"
            + (f" (旧規則 {row['legacy_rule_count']}件)" if "legacy_rule_count" in row else "")
            + (f" (理由: {reason_words(row['insufficient_reasons'])})"
               if row.get("insufficient_reasons") else "") for row in shadow) or "none"))
        omitted = econ.get("shadow_omitted")
        if type(omitted) is int and omitted > 0:
            lines.append(f"  shadow: 省略 {omitted} 組")
    if "reaction" in econ:
        lines.append(_reaction_line(econ["reaction"]))
    cap = econ.get("slice_capacity")
    if "slice_capacity" not in econ:
        pass
    elif cap is None:
        lines.append("  slice capacity: unavailable")
    else:
        unmeasured = cap.get("slice_bytes") is None
        stale = cap.get("slice_bytes_stale") is True
        byte_level = _fmt(cap.get("byte_level")) + (", 古い" if stale else "")
        lines.append(
            f"  slice capacity: rows {_fmt(cap.get('rows'))}/{_fmt(cap.get('row_capacity'))} "
            f"({_fmt(cap.get('row_level'))}) bytes "
            + ("未測定" if unmeasured else
               f"{_fmt(cap.get('used_bytes'))}/{_fmt(cap.get('byte_capacity'))} ({byte_level})")
            + f" S={_fmt(cap.get('signal_daily'))} "
            f"(producer={_fmt(cap.get('signal_producer'))} "
            f"override={_fmt(cap.get('signal_override'))}) "
            f"B0={_fmt(cap.get('base_bytes'))} beta={_fmt(cap.get('bytes_per_row'))} "
            f"db={_fmt(cap.get('db_bytes'))} wal={_fmt(cap.get('wal_bytes'))} "
            f"free={_fmt(cap.get('free_bytes'))}")
        if not unmeasured:
            lines.append(f"  slice bytes: {_fmt(cap.get('slice_bytes'))} "
                         f"(measured_at={_shown_time(cap.get('slice_bytes_measured_at'), tz)})")
        if cap.get("measure_outcome") is not None or cap.get("measure_elapsed_sec") is not None:
            lines.append(f"  slice measure: last={_fmt(cap.get('measure_outcome'))} "
                         f"elapsed={_fmt(cap.get('measure_elapsed_sec'))}s")
        if cap.get("capacity_override_below_producer") is True:
            lines.append("  warning: capacity_override_below_producer")
        if cap.get("level") in ("warn", "full"):
            lines.append(f"  warning: slice capacity {cap['level']}")
    return lines


def _reaction_line(reaction: dict | None) -> str:
    if not isinstance(reaction, dict):
        return "  reaction: unavailable"
    bundles = reaction.get("bundles") or []
    floor = reaction.get("floor")
    floor = floor if type(floor) is int else econ_reactions.AGENT_FLOOR
    above = sum(1 for row in bundles if type(row.get("n")) is int and row["n"] >= floor)
    backlog = reaction.get("backlog") or {}
    line = (f"  reaction: 束 {len(bundles)} (床 {floor} 以上 {above})、"
            f"未算定 {_fmt(backlog.get('sets_without_values'))}")
    keyless = backlog.get("events_without_currency_key")
    if type(keyless) is int and keyless > 0:
        line += f"、通貨 key 無し {keyless}"
    return line


class EconStatusCache:
    """`econ_signal_status` の結果を `ttl_sec` の間共有する。

    status / 対話 shell / web が同じ値を読み、重い集計を要求ごとに走らせない。
    計算は 1 度に 1 つで、同時に来た要求は同じ結果を待つ。"""

    def __init__(self, compute: Callable[[], dict], *, ttl_sec: float = 30.0,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self._compute = compute
        self._ttl = ttl_sec
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._value: dict | None = None
        self._at = 0.0

    def invalidate(self) -> None:
        """次の `get` で計算し直させる。"""
        with self._lock:
            self._value = None

    def get(self) -> dict:
        with self._lock:
            now = self._monotonic()
            if self._value is None or now - self._at >= self._ttl:
                self._value = self._compute()
                self._at = self._monotonic()
            return copy.deepcopy(self._value)


# --- 日次 report -----------------------------------------------------------

def _shadow_label(row: dict) -> str:
    return (f"{row['decision']}/{row['actor']}/{_fmt(row['reject_code'])}"
            f":{row['state']}/{_fmt(row['result_code'])}")


def _fmt(value) -> str:
    return "-" if value is None else str(value)


def _shown_time(value, tz: str) -> str:
    if value is None:
        return "-"
    return display_time.convert_or_raw(value, tz)


_FORWARD_NOTE = ("戦略別。機械採点は採否時点からの仮想成績で、実約定を含まないので楽観側に出ます。"
                 "採否に至らなかった signal は含みません (穴として件数だけ数えます)。")


DATA_REASON_WORDS = {
    signal_shadow.INSUFFICIENT_DEADLINE_GAP: "期限まで後の足なし",
    signal_shadow.INSUFFICIENT_CONFLICT: "値の食い違い",
    signal_shadow.INSUFFICIENT_INVALID: "値の破損",
    signal_shadow.INSUFFICIENT_UNKNOWN_GAP: "欠けの理由が不明",
    signal_shadow.INSUFFICIENT_NOT_RETAINED: "保存期間より古い",
    signal_forward.REASON_UNRECORDED: "記録なし",
    signal_forward.REASON_OTHER: "その他"}


def reason_words(reasons: Mapping) -> str:
    """データ不足の理由の内訳。定義の順に、件数のあるものだけ。"""
    return "、".join(f"{word} {reasons[key]} 件" for key, word in DATA_REASON_WORDS.items()
                    if reasons.get(key))


def _gap_average(group: dict) -> str:
    if group["level"] == signal_forward.LEVEL_NONE or group["avg_r"] is None:
        return "–"
    mark = " 参考" if group["level"] == signal_forward.LEVEL_REFERENCE else ""
    return f"{group['avg_r']:+.2f}R{mark}"


def score_notes(series_all: Mapping, holes: Mapping) -> list[str]:
    """欠けを飛ばした採点と、データ不足の理由。該当が無ければ何も返さない。"""
    out = []
    gap = series_all.get("gap")
    if gap:
        out.append(f"欠けを飛ばした採点 {gap['with']['n']} 件 (平均 {_gap_average(gap['with'])})、"
                   f"欠けなし {gap['without']['n']} 件 (平均 {_gap_average(gap['without'])})")
    reasons = holes.get("data_insufficient_reasons")
    if reasons:
        out.append(f"データ不足の理由: {reason_words(reasons)}")
    return out


def _forward_values(series: dict) -> str:
    """N と、母数が足りるときだけ平均 R・PF。5 件未満は「–」、30 件未満は参考。"""
    level = series["level"]
    head = (f"N={series['n']} 勝/負/分={series['wins']}/{series['losses']}/{series['flats']}")
    if "legacy_rule_count" in series:
        head += (f" (旧規則 {series['legacy_rule_count']}件は除く)"
                 if series.get("legacy_excluded")
                 else f" (採点規則が混在、旧規則 {series['legacy_rule_count']}件)")
    if series["r_unknown"]:
        head += f" R不明={series['r_unknown']}"
    if level == signal_forward.LEVEL_NONE:
        return f"{head} 平均R=– PF=–"
    mark = " (参考)" if level == signal_forward.LEVEL_REFERENCE else ""
    avg = "不明" if series["avg_r"] is None else f"{series['avg_r']:.2f}"
    if series["pf_state"] == signal_forward.PF_COMPUTED:
        pf = f"{series['pf']:.2f}"
    else:
        pf = "損失なし" if series["pf_state"] == signal_forward.PF_NO_LOSSES else "不明"
    return f"{head} 平均R={avg}{mark} PF={pf}{mark}"


def _percent(rate) -> str:
    return "–" if rate is None else f"{rate * 100:.0f}%"


def _forward_rate(part: dict) -> str:
    return f"{part['decided']}/{part['signals']} ({_percent(part['rate'])})"


def _forward_lines(forward, unreadable_entries: int = 0) -> list[str]:
    if forward is None:
        return ["unavailable"]
    unreadable = ([f"読めない配備の entry が {unreadable_entries} 件あります (戦略かどうか"
                   "決められないので、この節に含まれない戦略があるかもしれません)"]
                  if unreadable_entries else [])
    if not forward:
        return [_FORWARD_NOTE, *(unreadable or ["配備中の戦略はありません"])]
    lines = [_FORWARD_NOTE, *unreadable]
    for row in forward:
        lines += ["", f"### {row['name']} ({row['content_hash'][:12]})"]
        if row["state"] == signal_forward.STATE_FAILED:
            lines.append("集計できませんでした")
            continue
        if row["state"] != signal_forward.STATE_OK:
            lines.append(f"判定不能 ({row['reason']})")
            continue
        if "legacy_rule_count" in row:
            lines.append(f"- 旧規則の採点 {row['legacy_rule_count']}件は成績に含めません")
        gen, win = row["generation"], row["window"]
        dec, holes = row["decisions"], row["holes"]
        aband = ", ".join(f"{k}={v}" for k, v in holes["abandoned"].items()) or "なし"
        oldest = holes["oldest_unterminated_sec"]
        comp = row["comparison"]
        lines += [
            f"- 世代: 開始 {gen['started_at']} / 窓 {win['start']} 〜 {win['end']} "
            f"(最大 {win['weeks']} 週)",
            f"- 採否: accept={dec['accept']} reject={dec['reject']} "
            f"risk gate 通過={dec['gate_passed']} / signal 到達率={_forward_rate(row['reach'])}",
            f"- 全採否: {_forward_values(row['series']['all'])}",
            f"- accept: {_forward_values(row['series']['accept'])}",
            f"- reject: {_forward_values(row['series']['reject'])}",
            *(f"- {note}" for note in score_notes(row["series"]["all"], holes)),
            f"- 穴: abandoned: {aband} / no_fill={holes['no_fill']} / "
            f"data_insufficient={holes['data_insufficient']} / 未終端={holes['unterminated']}"
            f" (最古 {'–' if oldest is None else f'{oldest / 3600:.1f} 時間'}) / "
            f"時点不明={holes['as_of_unknown']} / R不明={holes['r_unknown']} / "
            f"時刻不明={holes.get('time_unreadable', 0)}",
            f"- 集中度: 採点のある取引日={row['concentration']['days']} / 日別最大="
            f"{row['concentration']['max_day_count']} 件 "
            f"({_percent(row['concentration']['max_day_share'])})",
            f"- 到達率の比較 (表示のみ): 直近 4 週 {_forward_rate(comp['recent'])} / 前 4 週 "
            f"{_forward_rate(comp['previous'])}" + ("" if comp["comparable"] else " (比較不能)")]
    return lines


def report_label(close_at: datetime) -> date:
    """閉じた境界の 1 分前の取引日ラベル。"""
    return market_hours.trading_date(close_at - timedelta(minutes=1))


def render_report(facts: dict, *, label: date, close_at: datetime) -> str:
    lines = [f"# econ signal daily report {label.isoformat()}", "",
             f"close_at: {close_at.isoformat()}", ""]
    ab = facts.get("abandoned")
    lines.append("## abandoned (reason, abandoned_at 基準)")
    if ab is None:
        lines.append("unavailable")
    else:
        lines.append(f"latest_day_start: {ab['latest_day_start']}")
        for reason in ABANDON_REASONS:
            lines.append(f"- {reason}: day={ab['latest_day'][reason]} "
                         f"total={ab['total'][reason]}")
        lines.append(f"- ineligible_cleanup: day={ab['cleanup']['latest_day']} "
                     f"total={ab['cleanup']['total']}")
        lines.append(f"- legacy_unknown (累計のみ): {ab['legacy_unknown_total']}")
    lines += ["", "## decisions (decision 行のみ)"]
    dec = facts.get("decisions")
    if dec is None:
        lines.append("unavailable")
    else:
        lines.append(f"total: {dec['total']}")
        lines += [f"- {k}: {v}" for k, v in sorted(dec["by_kind"].items())]
    lines += ["", "## missions (直近運用日)"]
    miss = facts.get("missions_latest_day")
    lines += (["unavailable"] if miss is None
              else [f"- {k}: {v}" for k, v in miss.items()])
    lines += ["", "## shadow"]
    lines += _forward_lines(facts.get("forward"), facts.get("forward_unreadable_entries", 0))
    if "reaction" in facts:
        lines += ["", "## reaction (pips、窓は分、床未満も数値を出す)"]
        lines += _reaction_report_lines(facts["reaction"])
    lines += ["", "## slice capacity"]
    cap = facts.get("slice_capacity")
    if cap is None:
        lines.append("unavailable")
    else:
        for key in ("signal_daily", "signal_producer", "signal_override",
                    "capacity_override_below_producer", "rows", "row_capacity",
                    "row_level", "slice_bytes", "slice_bytes_measured_at",
                    "slice_bytes_stale", "measure_outcome", "measure_elapsed_sec",
                    "used_bytes", "byte_capacity",
                    "byte_level", "base_bytes", "bytes_per_row", "db_bytes",
                    "wal_bytes", "free_bytes", "level"):
            lines.append(f"- {key}: {_fmt(cap.get(key))}")
    lines += ["", "## slice worker", f"- state: {_fmt(facts.get('slice_worker'))}"]
    for key in ("worst_case_guarantee_unavailable", "wait_budget", "window"):
        if key in facts:
            lines += ["", f"## {key}", f"{facts[key]}"]
    return "\n".join(lines) + "\n"


def _reaction_report_lines(reaction: dict | None) -> list[str]:
    if reaction is None:
        return ["unavailable"]
    lines = []
    for row in reaction.get("bundles") or []:
        key = row.get("key", "")
        if not isinstance(key, str):
            key = ""
        key = "".join(ch if ch.isprintable() and ch not in "|*_[]`<>" else " "
                      for ch in key)
        key = " ".join(key.split())[:80]
        lines.append(
            f"- {row['currency']} {row['kind']}={key} {row['window_min']}m: "
            f"n={row['n']} unique_ts_n={row['unique_ts_n']} "
            f"unresolvable_n={row['unresolvable_n']} "
            f"range={_fmt(row['range_median'])}/{_fmt(row['range_p75'])} "
            f"abs={_fmt(row['abs_median'])}/{_fmt(row['abs_p75'])} "
            f"net={_fmt(row['net_median'])}/{_fmt(row['net_p75'])} "
            f"close_change={_fmt(row['close_change_median'])}")
    backlog = reaction.get("backlog") or {}
    lines.append(f"- backlog: sets_without_values={_fmt(backlog.get('sets_without_values'))} "
                 f"events_without_currency_key={_fmt(backlog.get('events_without_currency_key'))}")
    return lines


def forward_status(conn: sqlite3.Connection, *, now: datetime,
                   targets: Callable[[sqlite3.Connection], list[signal_forward.ForwardTarget]]
                   | None) -> tuple[list[dict] | None, int]:
    """配備中の戦略ごとの機械採点と、種別を読めない配備の entry の数。対象を読めなければ
    (None, 0) (節ごと「不明」)、1 本の集計が失敗してもほかの戦略は出す。人間の面と親専有の
    report だけが読む。"""
    if targets is None:
        return None, 0
    try:
        listed = targets(conn)
    except Exception as exc:  # noqa: BLE001
        _log.warning("econ signal report forward targets unavailable: %s",
                     safe_error_text(exc))
        return None, 0
    rows = [signal_forward.summary_or_failed(conn, item, now=now) for item in listed]
    return rows, getattr(listed, "unreadable_entries", 0)


def collect_report_facts(conn: sqlite3.Connection, *, now: datetime,
                         capacity: CapacityReader | None,
                         worker: WorkerHealth | None,
                         admission_status: Callable[[sqlite3.Connection, datetime], dict]
                         | None = None,
                         pair_currencies: Mapping[str, tuple[str, str]] | None = None,
                         forward_targets: Callable[[sqlite3.Connection],
                                                   list[signal_forward.ForwardTarget]]
                         | None = None) -> dict:
    facts = econ_signal_status(conn, now=now, capacity=capacity, worker=worker,
                               pair_currencies=pair_currencies)
    facts["forward"], facts["forward_unreadable_entries"] = forward_status(
        conn, now=now, targets=forward_targets)
    if admission_status is not None:
        try:
            snap = admission_status(conn, now)
            for key in ("worst_case_guarantee_unavailable", "wait_budget", "window"):
                if key in snap:
                    facts[key] = snap[key]
        except Exception as exc:  # noqa: BLE001
            _log.warning("econ signal report admission unavailable: %s",
                         safe_error_text(exc))
    return facts


class ReportStoreError(OSError):
    """report の保存先・最終名が親専有の通常形でない (symlink・dir・他 owner・mode 違い)。"""


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _report_name(label: date) -> str:
    return f"econ-signal-{label.isoformat()}.md"


def _open_reports_dir(reports_dir: Path, *, create: bool,
                      anchor: Path | None = None) -> int:
    """保存 dir を symlink を辿らずに開く。

    `anchor` (信頼する dir、本番は instance root) から下の各段を `O_NOFOLLOW` で 1 段ずつ
    開くので、祖先の symlink も辿らない。`create` なら無い段を 0700 で作る。`anchor` を
    渡さなければ親 dir を起点にする (末尾の 1 段だけを守る)。
    """
    reports_dir = Path(reports_dir)
    base = Path(anchor) if anchor is not None else reports_dir.parent
    try:
        parts = reports_dir.relative_to(base).parts
    except ValueError as exc:
        raise ReportStoreError("report directory is outside its anchor") from exc
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ReportStoreError("report directory path is not a plain relative path")
    if create and anchor is None:
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts:
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            next_fd = _open_nofollow(part, fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _open_nofollow(name: str, dir_fd: int | None) -> int:
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ReportStoreError(f"report directory is not a plain directory: {exc}") from exc


def _final_is_generated(dir_fd: int, name: str) -> bool:
    """最終名が無ければ False、親専有の通常 file なら True、それ以外は失敗。"""
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not (stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid()
            and stat.S_IMODE(st.st_mode) == 0o600):
        raise ReportStoreError("existing report is not an owner-only regular file")
    return True


def named_report_exists(reports_dir: Path, *, name: str,
                        anchor: Path | None = None) -> bool:
    """保存 dir に `name` の report が生成済みか。dir が無ければ False、形が不正なら例外。"""
    try:
        dir_fd = _open_reports_dir(reports_dir, create=False, anchor=anchor)
    except FileNotFoundError:
        return False
    try:
        return _final_is_generated(dir_fd, name)
    finally:
        os.close(dir_fd)


def report_exists(reports_dir: Path, *, label: date,
                  anchor: Path | None = None) -> bool:
    """その取引日の report が生成済みか。保存 dir が無ければ False、形が不正なら例外。"""
    return named_report_exists(reports_dir, name=_report_name(label), anchor=anchor)


#: これより古い part file は前回の異常終了の残りとして掃除する。
STALE_PART_AGE_SEC = 3600.0
_PART_NAME = re.compile(r"\.econ-signal-.+\.part\Z")


def sweep_dir_stale_parts(dir_fd: int, *, now: float | None = None,
                          pattern: re.Pattern = _PART_NAME) -> int:
    """保存 dir にある `.econ-signal-*.part` のうち、`STALE_PART_AGE_SEC` 以上前の
    自分の通常 file を消す。消した数を返す。失敗は無視する (掃除は report の生成を
    妨げない)。"""
    removed = 0
    now = time.time() if now is None else now
    try:
        names = os.listdir(dir_fd)
    except OSError:
        return 0
    for name in names:
        if not pattern.match(name):
            continue
        try:
            st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            if (stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid()
                    and now - st.st_mtime >= STALE_PART_AGE_SEC):
                os.unlink(name, dir_fd=dir_fd)
                removed += 1
        except OSError:
            continue
    return removed


def sweep_stale_parts(reports_dir: Path, *, now: float | None = None,
                      anchor: Path | None = None) -> int:
    """`sweep_dir_stale_parts` を保存 dir の path から行う。dir が無ければ 0。"""
    try:
        dir_fd = _open_reports_dir(Path(reports_dir), create=False, anchor=anchor)
    except OSError:
        return 0
    try:
        return sweep_dir_stale_parts(dir_fd, now=now)
    finally:
        os.close(dir_fd)


def write_named_once(reports_dir: Path, *, name: str, part_prefix: str, body: str,
                     anchor: Path | None = None,
                     part_pattern: re.Pattern = _PART_NAME) -> Path | None:
    """保存 dir に `name` の file を 1 つだけ作る。既にあれば何もせず None。親専有 (dir 0700 /
    file 0600)。

    保存 dir は symlink を辿らずに開き、以降は dir fd 相対で作る。part file に書き切って
    から `link` で最終名にするので、途中で落ちても最終名の欠けた file は残らない
    (次の試行がやり直せる)。最終名が通常 file でない・owner が違う・mode が違うときは
    生成済みとみなさず `ReportStoreError` を上げる。

    part 名は pid と乱数で一意にし、前回の異常終了で残った古い part は書く前に掃除する。
    最終名への `os.link` が使えない filesystem (hard link 非対応) は対象外で、
    本番の保存先は local fs である。"""
    reports_dir = Path(reports_dir)
    dir_fd = _open_reports_dir(reports_dir, create=True, anchor=anchor)
    try:
        os.fchmod(dir_fd, 0o700)
        if _final_is_generated(dir_fd, name):
            return None
        sweep_dir_stale_parts(dir_fd, pattern=part_pattern)
        part = f"{part_prefix}.{os.getpid()}.{secrets.token_hex(8)}.part"
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                     dir_fd=dir_fd)
        try:
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, body.encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                os.link(part, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            except FileExistsError:
                _final_is_generated(dir_fd, name)
                return None
        finally:
            try:
                os.unlink(part, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
        return reports_dir / name
    finally:
        os.close(dir_fd)


def write_report_once(reports_dir: Path, *, label: date, body: str,
                      anchor: Path | None = None) -> Path | None:
    """取引日ごとに 1 file。既にあれば何もせず None (作り方は `write_named_once`)。"""
    return write_named_once(reports_dir, name=_report_name(label),
                            part_prefix=f".econ-signal-{label.isoformat()}", body=body,
                            anchor=anchor)


def make_daily_report_callback(*, reports_dir: Path,
                               open_conn: Callable[[], sqlite3.Connection],
                               capacity: CapacityReader | None,
                               worker: WorkerHealth | None,
                               admission_status: Callable | None = None,
                               anchor: Path | None = None,
                               pair_currencies: Mapping[str, tuple[str, str]] | None = None,
                               forward_targets: Callable[[sqlite3.Connection],
                                                         list[signal_forward.ForwardTarget]]
                               | None = None) -> Callable[[datetime], None]:
    """scheduler の日次 hook (`register_daily_report`) に渡す callback。

    取引日 (`report_label`) で一意なので、at-least-once で呼ばれても 2 つ目は作らない。
    読み取り接続を callback の中で開いて閉じる。例外は呼び出し側 (scheduler) が数える。
    作った時点 (起動時) に、保存 dir の古い part file を掃除する。"""
    sweep_stale_parts(reports_dir, anchor=anchor)

    def callback(close_at: datetime) -> None:
        label = report_label(close_at)
        if report_exists(reports_dir, label=label, anchor=anchor):
            return
        conn = open_conn()
        try:
            facts = collect_report_facts(
                conn, now=close_at - timedelta(minutes=1), capacity=capacity, worker=worker,
                admission_status=admission_status, pair_currencies=pair_currencies,
                forward_targets=forward_targets)
        finally:
            conn.close()
        write_report_once(reports_dir, label=label, anchor=anchor,
                          body=render_report(facts, label=label, close_at=close_at))
    return callback
