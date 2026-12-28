"""取り込み済みの 1 分足を、評価用の履歴 (`ohlcv_history`) へ写す独自 tick。

scheduler の tick からは `poll` を呼ぶだけで、仕事は専用の 1 本の thread と自分の接続で行う
(`core_lock` は取らない)。手元の `ohlcv_cache` だけを使い、bridge には要求しない。

- 1 分足を評価用の足 (`base_interval`) にまとめる。照合の足 (取り込んでいる上位足) があれば、
  その足 1 本の区間を 1 block とし、区間の終わりから `SETTLE` たち、1 分足の合計 (4 本値と出来高)
  が照合の足と一致した block だけを写す。無ければ、1 分足が全本ある評価用の足だけを写す。
- 書込みは `store.history_import.run_series` に、履歴にまだ無い鍵の足だけを渡して行う。
  既にある行・衝突の表・cursor・gap queue には触らない。
- 起動直後に 1 回、以後は成功の 1 時間後、書けなかった回は 10 分後。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from agentic_fx._safe_error import safe_error_text
from agentic_fx.activity import Category
from agentic_fx.core.writer_admission import WriteDeferred
from agentic_fx.datafeed.requirements import native_interval
from agentic_fx.store import alert_state, history_conflicts
from agentic_fx.store.db import values_match
from agentic_fx.store.ohlcv import _validate_and_normalize_row as _validate_row
from agentic_fx.store.history_import import SeriesSpec, run_series

_log = logging.getLogger(__name__)

SETTLE = timedelta(minutes=30)
INTERVAL_OK = timedelta(hours=1)
INTERVAL_RETRY = timedelta(minutes=10)
STATE_VERSION = 1

_MINUTES = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60}

OK, FAILED, PARTIAL = "ok", "failed", "partial"
EXCEPTION_REASON = "exception"

# 状態に書く理由の語。`run_series` の結果の status と失敗の code (`store.history_import`・
# `store.ohlcv`) の全体に、この module 自身の例外の語を足したもの。
REASONS = frozenset({
    "partial", "failed", "deferred", "completed_with_conflicts", "conflict_circuit_open",
    "too_large", "database_busy", "lease_unavailable", "stage_expired", "invalid_response",
    "classify_failed", "conflict_lines_failed", "fetch_failed", "epoch_changed",
    "concurrent_change", "write_failed", "lease_budget",
    "replay_rules_v6_exists", EXCEPTION_REASON})


def interval_minutes(interval: str) -> int | None:
    return _MINUTES.get(interval)


def reconcile_interval(base_interval: str, primary_intervals: list[str]) -> str | None:
    """照合の足: 同じ源で取り込んでいる足のうち、評価用の足の整数倍 (評価用の足より大きい) で
    最小のもの。無ければ None。4h 以上は 1h の足から派生するので、実際に取り込む 1h で選ぶ。"""
    base = interval_minutes(base_interval)
    if base is None:
        return None
    ingested = dict.fromkeys(native_interval(name) for name in primary_intervals)
    found = [(m, name) for name in ingested
             if (m := interval_minutes(name)) is not None and m > base and m % base == 0]
    return min(found)[1] if found else None


def eligible(settings) -> bool:
    """写しが動く構成: 価格源・評価用の履歴の源がどちらも mt5 で、自動の同期が有効。"""
    return (settings.datafeed.primary == "mt5" and settings.backtest.eval_source == "mt5"
            and settings.backtest.history_sync.auto_enabled)


@dataclass
class PairResult:
    result: str = OK
    reason: str | None = None
    inserted: int = 0
    held_blocks: int = 0
    mismatched: int | None = 0     # None: 照合を終えられなかった (前回の値を引き継ぐ)
    last_bar: str | None = None


@dataclass
class _Plan:
    rows: list = field(default_factory=list)
    held: int = 0
    mismatched: int = 0


def _bucket(ts: float, minutes: int) -> int:
    return int(ts // (60 * minutes))


def _iso(bucket: int, minutes: int) -> str:
    return datetime.fromtimestamp(bucket * 60 * minutes, timezone.utc).isoformat()


def _aggregate(bars: list[tuple]) -> tuple:
    """(open, high, low, close, volume)。bars は時刻順の (open, high, low, close, volume)。"""
    return (bars[0][0], max(b[1] for b in bars), min(b[2] for b in bars), bars[-1][3],
            sum(b[4] for b in bars))


def _same(a: tuple, b: tuple, n: int) -> bool:
    return all(values_match(a[i], b[i]) for i in range(n))


def plan_pair(conn: sqlite3.Connection, pair: str, *, live_source: str, history_source: str,
              base_interval: str, reconcile: str | None, now: datetime) -> _Plan:
    """cache の全範囲から、履歴に足す行 (symbol, interval, bar_time, o, h, l, c, v, spread)、
    保留した block の数、照合に通った block で既にある行と 4 本値が違う数を求める。読取りだけ。"""
    base_min = interval_minutes(base_interval)
    plan = _Plan()
    if base_min is None:
        return plan
    per_base: dict[int, list[tuple]] = {}
    for row in conn.execute(
            "SELECT bar_time, open, high, low, close, volume, spread FROM ohlcv_cache "
            "WHERE symbol=? AND interval='1m' AND source=? ORDER BY bar_time",
            (pair, live_source)):
        ts = datetime.fromisoformat(row[0]).timestamp()
        per_base.setdefault(_bucket(ts, base_min), []).append(
            (ts, row[1], row[2], row[3], row[4], row[5], row[6]))
    if not per_base:
        return plan
    first = min(per_base)
    existing = {
        r[0]: (r[1], r[2], r[3], r[4]) for r in conn.execute(
            "SELECT bar_time, open, high, low, close FROM ohlcv_history "
            "WHERE symbol=? AND interval=? AND source=? AND bar_time>=?",
            (pair, base_interval, history_source, _iso(first, base_min)))}
    settled = now.timestamp() - SETTLE.total_seconds()

    def emit(buckets: list[int], *, count_mismatch: bool) -> None:
        """block の足を作る。取込側の行検査に落ちる足を含むなら、block ごと保留する。"""
        built = []
        for bucket in buckets:
            o, h, l, c, v = _aggregate([b[1:] for b in per_base[bucket]])  # noqa: E741
            spreads = [b[6] for b in per_base[bucket]]
            spread = min(spreads) if all(value is not None for value in spreads) else None
            row = (pair, base_interval, _iso(bucket, base_min), o, h, l, c, v, spread)
            try:
                _validate_row(0, row)
            except (ValueError, TypeError):
                plan.held += 1
                return
            built.append(row)
        for row in built:
            found = existing.get(row[2])
            if found is None:
                plan.rows.append(row)
            elif (count_mismatch and not _same(found, row[3:7], 4)
                  and not history_conflicts.is_kept(
                      conn, source=history_source, interval=base_interval, symbol=pair,
                      bar_time=row[2], existing=found, incoming=row[3:7])):
                plan.mismatched += 1

    if reconcile is None:
        for bucket in sorted(per_base):
            if (bucket + 1) * base_min * 60 > settled:
                continue
            bars = per_base[bucket]
            if len(bars) == base_min and len({b[0] for b in bars}) == base_min:
                emit([bucket], count_mismatch=False)
            else:
                plan.held += 1
        return plan

    rec_min = interval_minutes(reconcile)
    reference = {}
    for row in conn.execute(
            "SELECT bar_time, open, high, low, close, volume FROM ohlcv_cache "
            "WHERE symbol=? AND interval=? AND source=?", (pair, reconcile, live_source)):
        reference[_bucket(datetime.fromisoformat(row[0]).timestamp(), rec_min)] = tuple(row)[1:]
    blocks: dict[int, list[int]] = {}
    for bucket in per_base:
        blocks.setdefault(bucket * base_min // rec_min, []).append(bucket)
    for block in sorted(blocks):
        if (block + 1) * rec_min * 60 > settled:
            continue
        minute_bars = sorted((b for k in blocks[block] for b in per_base[k]),
                             key=lambda b: b[0])
        want = reference.get(block)
        if want is None or not _same(_aggregate([b[1:] for b in minute_bars]), want, 5):
            plan.held += 1
            continue
        emit(sorted(blocks[block]), count_mismatch=True)
    return plan


class StopAwareAdmission:
    """停止の合図の後は新しい batch を始めさせない (admit が通らず、batch の境目で止まる)。"""

    def __init__(self, admission, stopped: Callable[[], bool]) -> None:
        self._admission = admission
        self._stopped = stopped

    def admit(self, begin) -> bool:
        if self._stopped():
            return False
        return self._admission.admit(begin)

    def end(self) -> None:
        self._admission.end()


class HistoryPromoteTick:
    def __init__(self, *, open_conn: Callable[[], sqlite3.Connection], pairs: list[str],
                 base_interval: str, reconcile: str | None, admission=None,
                 write_scope: Callable | None = None, activity=None,
                 stop_event: threading.Event | None = None,
                 clock: Callable[[], datetime] | None = None,
                 live_source: str = "mt5-live", history_source: str = "mt5") -> None:
        self._open_conn = open_conn
        self._pairs = list(pairs)
        self._base = base_interval
        self._reconcile = reconcile
        self._admission = admission
        self._write_scope = write_scope
        self._activity = activity
        self._stop_event = stop_event
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._live = live_source
        self._history = history_source
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._next_due: datetime | None = None

    # ---- scheduler tick から -------------------------------------------------

    def poll(self, now: datetime) -> None:
        """thread が止まっていて次の予定を過ぎていれば起こす。待たず、送出しない。"""
        try:
            if self._stopped():
                return
            with self._lock:
                if self._thread is not None and self._thread.is_alive():
                    return
                if self._next_due is not None and now < self._next_due:
                    return
                thread = threading.Thread(target=self._main, name="history-promote",
                                          daemon=True)
                self._thread = thread
                thread.start()
        except Exception as exc:  # noqa: BLE001 - 発注の tick を巻き込まない
            _log.warning("history promote poll failed: %s", safe_error_text(exc))

    def join(self, timeout: float | None = None) -> bool:
        with self._lock:
            thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    def _stopped(self) -> bool:
        return self._stop_event is not None and self._stop_event.is_set()

    def _main(self) -> None:
        success = False
        try:
            success = self.run_once()
        except Exception as exc:  # noqa: BLE001
            _log.warning("history promote run failed: %s", safe_error_text(exc))
        finally:
            with self._lock:
                self._next_due = self._clock() + (INTERVAL_OK if success else INTERVAL_RETRY)

    # ---- 1 回の実行 --------------------------------------------------------------

    def _scope(self):
        return self._write_scope() if self._write_scope is not None else nullcontext()

    def run_once(self) -> bool:
        """全 pair を 1 回処理する。全 pair が成功 (保留の block は成功) なら True。"""
        if self._stopped():
            return False
        started = self._clock()
        conn = self._open_conn()
        try:
            results: dict[str, PairResult] = {}
            for pair in self._pairs:
                if self._stopped():
                    break
                results[pair] = self._run_pair(conn, pair, started)
            if not results:
                return False
            recorded = self._record(conn, results, started)
            return recorded and len(results) == len(self._pairs) and all(
                r.result == OK for r in results.values())
        finally:
            conn.close()

    def _run_pair(self, conn: sqlite3.Connection, pair: str, now: datetime) -> PairResult:
        result = PairResult(mismatched=None)
        try:
            plan = plan_pair(conn, pair, live_source=self._live, history_source=self._history,
                             base_interval=self._base, reconcile=self._reconcile, now=now)
            result.held_blocks, result.mismatched = plan.held, plan.mismatched
            if plan.rows:
                width = timedelta(minutes=interval_minutes(self._base))
                start = datetime.fromisoformat(plan.rows[0][2])
                end = datetime.fromisoformat(plan.rows[-1][2]) + width
                admission = (StopAwareAdmission(self._admission, self._stopped)
                             if self._admission is not None else None)
                outcome = run_series(
                    conn, SeriesSpec(source=self._history, interval=self._base, symbol=pair,
                                     requested_start=start, requested_end=end,
                                     effective_end=end, fetch=lambda rows=plan.rows: rows),
                    origin="live_compare", admission=admission, new_only=True)
                result.inserted = outcome.inserted
                if outcome.status != "ok":
                    result.result = PARTIAL if outcome.inserted else FAILED
                    result.reason = outcome.failure or outcome.status
            row = conn.execute(
                "SELECT MAX(bar_time) FROM ohlcv_history WHERE symbol=? AND interval=? "
                "AND source=?", (pair, self._base, self._history)).fetchone()
            result.last_bar = row[0] if row else None
        except Exception as exc:  # noqa: BLE001 - 1 pair の失敗で他を止めない
            _log.warning("history promote %s failed: %s", pair, safe_error_text(exc))
            result.result, result.reason = FAILED, EXCEPTION_REASON
            if conn.in_transaction:
                conn.rollback()
        return result

    # ---- 記録 --------------------------------------------------------------------

    def _record(self, conn: sqlite3.Connection, results: dict[str, PairResult],
                now: datetime) -> bool:
        """状態を書く。譲歩で書けなかったら False (次の実行を早める)。"""
        previous = self._load(conn)
        old_pairs = {p: v for p, v in (previous or {}).get("pairs", {}).items()
                     if isinstance(v, dict)}
        before = {p: v["mismatched"] for p, v in old_pairs.items()
                  if type(v.get("mismatched")) is int}
        all_ok = len(results) == len(self._pairs) and all(
            r.result == OK for r in results.values())
        last_ok = now.isoformat() if all_ok else (previous or {}).get("last_ok_at")
        pairs: dict[str, dict] = {}
        after: dict[str, int] = {}
        for pair in self._pairs:
            r = results.get(pair)
            if r is None:
                if pair in old_pairs:
                    pairs[pair] = old_pairs[pair]
                    after[pair] = before.get(pair, 0)
                continue
            mismatched = before.get(pair, 0) if r.mismatched is None else r.mismatched
            after[pair] = mismatched
            pairs[pair] = {"result": r.result, "reason": r.reason, "inserted": r.inserted,
                           "held_blocks": r.held_blocks, "mismatched": mismatched,
                           "last_bar": r.last_bar}
        state = {"version": STATE_VERSION, "last_run_at": now.isoformat(),
                 "last_ok_at": last_ok, "pairs": pairs}
        try:
            with self._scope():
                alert_state.set(conn, alert_state.HISTORY_PROMOTE_STATE_KEY,
                                json.dumps(state, sort_keys=True), now=now)
        except WriteDeferred:
            _log.info("history promote state deferred: writer busy")
            return False
        changed = any(after.get(p, 0) != before.get(p, 0) for p in {*after, *before})
        if changed and self._activity is not None:
            self._activity.write(Category.SYSTEM, "history_promote_mismatch",
                                 f"既にある足と違う: {sum(after.values())} 本")
        return True

    def _load(self, conn: sqlite3.Connection) -> dict | None:
        try:
            value = json.loads(alert_state.get(conn, alert_state.HISTORY_PROMOTE_STATE_KEY))
        except (TypeError, ValueError):
            return None
        return value if isinstance(value, dict) and value.get("version") == STATE_VERSION else None
