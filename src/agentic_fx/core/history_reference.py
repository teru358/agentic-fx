"""参照銘柄 (`datafeed.watch_symbols`) と換算だけに要る銘柄の評価用履歴を bridge から自動で取る独自 tick。

scheduler の tick からは `poll` を呼ぶだけで、仕事は専用の 1 本の thread と自分の接続で行う
(`core_lock` は取らない)。開場中に 1 時間に 1 回、銘柄ごとに UTC の 1 日ずつ bridge へ要求し、
履歴に**無い足だけ**を足す (`import_mt5(new_only=True)`)。既にある行・衝突の表・cursor・gap queue
には触らない。

- 前進: 足が 12 本以上ある直近の UTC 日の 0 時から終端 (now - 30 分) まで古い順に取る。最初の窓は
  既にある足と必ず重なり、重なりが足りなければ足さない。
- 見直し: 前進が終わった銘柄だけ、1 回に 1 日、直近 21 日の穴を巡って埋める。
- 要求は単一 in-flight・開始間隔 5 秒以上で、時間切れ・接続失敗・409・503・遅い応答はその回を終える。
  取得済みの応答は手元に持ち、書込みが busy なら要求し直さずに書込みだけやり直す。
- 手動の同期・mt5 取込と重ならないよう、1 回の間は `history-fetch.lock` を持つ (thread が終わるまで
  放さない)。0.5 秒で取れなければ、要求しないまま `manual_running` で 10 分後にやり直す。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from contextlib import nullcontext
from pathlib import Path
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable

import httpx

from agentic_fx._safe_error import safe_error_text
from agentic_fx.backtest.history_sync_plan import has_open_time
from agentic_fx.backtest.mt5_import import import_mt5
from agentic_fx.core.history_promote import (
    EXCEPTION_REASON, FAILED, INTERVAL_OK, INTERVAL_RETRY, OK, PARTIAL, REASONS as PROMOTE_REASONS,
    SETTLE, StopAwareAdmission, eligible, interval_minutes)
from agentic_fx.core.market_hours import is_market_open
from agentic_fx.core.writer_admission import WriteDeferred
from agentic_fx.datafeed import bridge_observe
from agentic_fx.datafeed.history_request import ERROR_CODE_HEADER, HISTORY_ID_HEADER
from agentic_fx.datafeed.price_provider import history_symbols
from agentic_fx.datafeed.sources import (
    BridgeTimeRuleMismatch, BridgeTimeUnverified, _mt5_headers, _raise_mt5_time_rule_error)
from agentic_fx.store import alert_state
from agentic_fx.store.history_fetch_lock import HistoryFetchBusy, history_fetch_lock

_log = logging.getLogger(__name__)

STATE_VERSION = 1
FIRST_DELAY = timedelta(minutes=10)
ROUND_LIMIT_SEC = 600.0
REQUEST_SPACING_SEC = 5.0
HTTP_TIMEOUT_SEC = 5.0
SLOW_RESPONSE_SEC = 2.0
WRITE_RETRY_WAIT_SEC = 30.0
WRITE_RETRY_LIMIT_SEC = 300.0
STATE_BUSY_TIMEOUT_MS = 250
CATCH_UP_DAYS = 60
REVIEW_DAYS = 21
MIN_OVERLAP = 12
SUPPORTED_INTERVALS = ("1m", "5m", "15m")
# `afx status` が lock を一瞬だけ覗くのとぶつかっても、手動が動いていると取り違えない長さ。
FETCH_LOCK_WAIT_SEC = 0.5
_DAY = timedelta(days=1)

SKIPPED = "skipped"

# 状態に書く理由の語。回の理由と銘柄の理由は同じ 1 つの許可集合で受ける。
ROUND_REASONS = frozenset({
    "stopped", "market_closed", "not_ready", "time_budget", "timeout", "bridge_unreachable",
    "bridge_busy", "bridge_unavailable", "bridge_error", "time_rule_mismatch",
    "time_rule_unverified", "slow_response", "database_busy", "manual_running"})
SYMBOL_REASONS = frozenset({
    "no_history", "too_old", "symbol_not_found", "inspection_insufficient",
    "response_unstable"})
REASONS = frozenset(PROMOTE_REASONS | ROUND_REASONS | SYMBOL_REASONS)
RESULTS = frozenset({OK, PARTIAL, FAILED, SKIPPED})


def reference_symbols(settings) -> list[str]:
    """bridge から取る銘柄。`watch_symbols` と、取引 pair の換算だけに要る銘柄を、
    並びのまま重複を除いて取引 pair を外したもの (換算の銘柄は判断足の取り込みが無い)。"""
    pairs = set(settings.pairs)
    needed = history_symbols(settings.pairs, settings.account_currency)
    return [s for s in dict.fromkeys([*settings.datafeed.watch_symbols, *needed])
            if s not in pairs]


def eligible_reference(settings) -> bool:
    """参照銘柄の取得が動く構成: 段 1 の条件に加え、参照銘柄・bridge の宛先があり、足幅が取れる。"""
    return (eligible(settings) and bool(reference_symbols(settings))
            and bool(settings.datafeed.mt5.bridge_url)
            and settings.backtest.base_interval in SUPPORTED_INTERVALS)


class _Abort(Exception):
    """取得を取りやめる (理由は `_Round` 側に持つ)。"""


@dataclass
class _Round:
    started: float
    last_start: float | None = None
    reason: str | None = None

    def end(self, reason: str) -> None:
        if self.reason is None:
            self.reason = reason


@dataclass
class _Held:
    """1 窓の最後に受けた応答。採られる応答は必ず最後のものなので、書込みだけをやり直すとき
    (`replay`) は何度呼ばれてもこれを返せば、読み直しがあった窓でも同じ判定になる。"""
    fetched: bool = False
    replay: bool = False
    payload: object = None
    slow: bool = False
    symbol_reason: str | None = None


@dataclass
class _Symbol:
    result: str = OK
    reason: str | None = None
    inserted: int = 0
    last_bar: str | None = None
    review_day: str | None = None
    mismatches: list[dict] = field(default_factory=list)     # 日ごとに 1 件、新しい日が先


def _newest_first(items) -> list[dict]:
    return sorted(items, key=lambda item: item["day"], reverse=True)[:REVIEW_DAYS]


def _mismatch_fields(items: list[dict]) -> dict:
    """状態に書く食い違い。`mismatch` は一覧を知らない読み手のための先頭の 1 件。"""
    return {"mismatch": items[0] if items else None, "mismatches": items}


def _floor(ts: float, minutes: int) -> datetime:
    width = 60 * minutes
    return datetime.fromtimestamp(ts // width * width, timezone.utc)


def _midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)


class HistoryReferenceTick:
    def __init__(self, *, open_conn: Callable[[], sqlite3.Connection], symbols: list[str],
                 base_interval: str, base_url: str, state_fn: Callable[[sqlite3.Connection], str],
                 admission=None, write_scope: Callable | None = None,
                 stop_event: threading.Event | None = None,
                 clock: Callable[[], datetime] | None = None,
                 monotonic: Callable[[], float] = time.monotonic,
                 is_open: Callable[[datetime], bool] = is_market_open,
                 request: Callable | None = None, wait: Callable[[float], bool] | None = None,
                 history_source: str = "mt5", fetch_lock_dir: Path | None = None) -> None:
        self._open_conn = open_conn
        self._symbols = list(symbols)
        self._base = base_interval
        self._base_url = base_url.rstrip("/")
        self._state_fn = state_fn
        self._admission = admission
        self._write_scope = write_scope
        self._stop_event = stop_event if stop_event is not None else threading.Event()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._monotonic = monotonic
        self._is_open = is_open
        self._request = request or bridge_observe.bridge_get
        self._wait_for = wait
        self._history = history_source
        self._fetch_lock_dir = fetch_lock_dir
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._next_due: datetime | None = self._clock() + FIRST_DELAY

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
                thread = threading.Thread(target=self._main, name="history-reference",
                                          daemon=True)
                self._thread = thread
                thread.start()
        except Exception as exc:  # noqa: BLE001 - 発注の tick を巻き込まない
            _log.warning("history reference poll failed: %s", safe_error_text(exc))

    def join(self, timeout: float | None = None) -> bool:
        with self._lock:
            thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    def _stopped(self) -> bool:
        return self._stop_event.is_set()

    def _wait(self, seconds: float) -> bool:
        """停止の合図で中断できる待ち。止められたら True。"""
        if self._wait_for is not None:
            return self._wait_for(seconds)
        return self._stop_event.wait(seconds)

    def _main(self) -> None:
        settled = False
        try:
            settled = self.run_once()
        except Exception as exc:  # noqa: BLE001
            _log.warning("history reference run failed: %s", safe_error_text(exc))
        finally:
            with self._lock:
                self._next_due = self._clock() + (INTERVAL_OK if settled else INTERVAL_RETRY)

    # ---- 1 回の実行 --------------------------------------------------------------

    def _scope(self):
        return self._write_scope() if self._write_scope is not None else nullcontext()

    def run_once(self) -> bool:
        """1 回処理する。True なら次は 1 時間後、False (始められなかった・記録できなかった) なら
        10 分後。"""
        if self._stopped() or not self._symbols:
            return False
        conn = self._open_conn()
        try:
            conn.execute(f"PRAGMA busy_timeout={STATE_BUSY_TIMEOUT_MS}")
            started_at = self._clock()
            if self._gate(conn, _Round(started=self._monotonic())) is not None:
                return False
            if self._fetch_lock_dir is None:
                return self._run_round(conn, started_at)
            try:
                with history_fetch_lock(self._fetch_lock_dir, wait_sec=FETCH_LOCK_WAIT_SEC):
                    return self._run_round(conn, started_at)
            except HistoryFetchBusy:
                return self._record_not_started(conn, started_at, "manual_running")
        finally:
            conn.close()

    def _record_not_started(self, conn, started_at: datetime, reason: str) -> bool:
        """要求しないまま終えた回を、理由つきで記録する (10 分後にやり直す)。"""
        ctx = _Round(started=self._monotonic(), reason=reason)
        previous = self._load(conn)
        old = {s: v for s, v in (previous or {}).get("symbols", {}).items()
               if isinstance(v, dict)}
        self._record(conn, {}, ctx, started_at, previous, old)
        return False

    def _run_round(self, conn: sqlite3.Connection, started_at: datetime) -> bool:
        """fetch lock を持った状態で (持たない構成なら直接)、銘柄を順に取る。"""
        ctx = _Round(started=self._monotonic())
        previous = self._load(conn)
        old = {s: v for s, v in (previous or {}).get("symbols", {}).items()
               if isinstance(v, dict)}
        results: dict[str, _Symbol] = {}
        offset = int(started_at.timestamp() // 3600) % len(self._symbols)
        for symbol in self._symbols[offset:] + self._symbols[:offset]:
            if ctx.reason is not None:
                break
            results[symbol] = self._run_symbol(conn, symbol, ctx, old.get(symbol, {}))
        return self._record(conn, results, ctx, started_at, previous, old)

    def _gate(self, conn: sqlite3.Connection, ctx: _Round) -> str | None:
        """要求の直前に見る: 停止の合図・開場中・outage が ready・残り時間。"""
        if self._stopped():
            return "stopped"
        if not self._is_open(self._clock()):
            return "market_closed"
        try:
            if self._state_fn(conn) != "ready":
                return "not_ready"
        except Exception:  # noqa: BLE001 - 読めなければ始めない
            return "not_ready"
        if self._monotonic() - ctx.started >= ROUND_LIMIT_SEC:
            return "time_budget"
        return None

    def _run_symbol(self, conn, symbol: str, ctx: _Round, prior: dict) -> _Symbol:
        result = _Symbol(review_day=prior.get("review_day"),
                         mismatches=self._kept_mismatches(prior))
        try:
            finished = self._forward_and_review(conn, symbol, ctx, result)
        except Exception as exc:  # noqa: BLE001 - 1 銘柄の失敗で他を止めない
            _log.warning("history reference %s failed: %s", symbol, safe_error_text(exc))
            result.result, result.reason = FAILED, EXCEPTION_REASON
            finished = False
            if conn.in_transaction:
                conn.rollback()
        if ctx.reason is not None and not finished and result.result == OK:
            result.result = PARTIAL if result.inserted else FAILED
            result.reason = ctx.reason
        try:
            row = conn.execute(
                "SELECT MAX(bar_time) FROM ohlcv_history WHERE symbol=? AND interval=? "
                "AND source=?", (symbol, self._base, self._history)).fetchone()
            result.last_bar = row[0] if row else None
        except sqlite3.Error:
            pass
        return result

    def _kept_mismatches(self, prior: dict) -> list[dict]:
        """前回までの食い違い。見直しが届かない日は直っても照合し直せないので、見つけてから
        見直しの範囲の日数がたったら消す。一覧の無い記録は `mismatch` の 1 件を引き継ぐ。"""
        values = prior.get("mismatches")
        if not isinstance(values, list):
            values = [prior.get("mismatch")]
        kept: dict[str, dict] = {}
        for value in values:
            try:
                count = value["count"]
                if type(count) is not int or count <= 0:
                    continue
                item = {"day": date.fromisoformat(value["day"]).isoformat(), "count": count,
                        "seen": date.fromisoformat(value["seen"]).isoformat()}
            except (TypeError, ValueError, KeyError):
                continue
            age = self._clock().date() - date.fromisoformat(item["seen"])
            if age <= timedelta(days=REVIEW_DAYS):
                kept.setdefault(item["day"], item)
        return _newest_first(kept.values())

    def _forward_and_review(self, conn, symbol: str, ctx: _Round, result: _Symbol) -> bool:
        """この回に要求する窓を全部処理できたら True。"""
        now = self._clock()
        end = _floor(now.timestamp() - SETTLE.total_seconds(), interval_minutes(self._base))
        day = self._last_dense_day(conn, symbol, end)
        if day is None:
            exists = conn.execute(
                "SELECT 1 FROM ohlcv_history WHERE symbol=? AND interval=? AND source=? LIMIT 1",
                (symbol, self._base, self._history)).fetchone()
            result.result = SKIPPED
            result.reason = "too_old" if exists else "no_history"
            return True
        first = True
        while True:
            start = _midnight(day)
            stop = min(start + _DAY, end)
            if start >= stop:
                break
            day += _DAY
            # 起点の日は照合に使うので、FX の閉場日に足がある銘柄でも飛ばさない。
            if not first and not has_open_time(start, stop, is_open=self._is_open):
                continue
            if not self._window(conn, symbol, ctx, result, start, stop, first=first):
                return False
            if ctx.reason is not None:
                return False
            first = False
        return self._review(conn, symbol, ctx, result, now)

    def _last_dense_day(self, conn, symbol: str, end: datetime) -> date | None:
        floor_day = (end - timedelta(days=CATCH_UP_DAYS)).date()
        row = conn.execute(
            "SELECT substr(bar_time, 1, 10) AS d FROM ohlcv_history WHERE symbol=? AND interval=? "
            "AND source=? AND bar_time>=? GROUP BY d HAVING COUNT(*)>=? ORDER BY d DESC LIMIT 1",
            (symbol, self._base, self._history, _midnight(floor_day).isoformat(),
             MIN_OVERLAP)).fetchone()
        return date.fromisoformat(row[0]) if row else None

    def _review(self, conn, symbol: str, ctx: _Round, result: _Symbol, now: datetime) -> bool:
        """前進が終わった銘柄の、直近 21 日のうち 1 日を取り直す (成功したときだけ次の日へ進める)。"""
        today = now.date()
        newest = today - timedelta(days=2)
        oldest = today - timedelta(days=REVIEW_DAYS)
        try:
            candidate = date.fromisoformat(result.review_day) + _DAY
        except (TypeError, ValueError):
            candidate = oldest
        if candidate > newest or candidate < oldest:
            candidate = oldest
        for _ in range(REVIEW_DAYS):
            start = _midnight(candidate)
            if has_open_time(start, start + _DAY, is_open=self._is_open):
                break
            candidate += _DAY
            if candidate > newest:
                candidate = oldest
        else:
            return True
        if not self._window(conn, symbol, ctx, result, start, start + _DAY, first=False):
            return False
        result.review_day = candidate.isoformat()
        return True

    # ---- 1 窓 --------------------------------------------------------------------

    def _window(self, conn, symbol: str, ctx: _Round, result: _Symbol, start: datetime,
                stop: datetime, *, first: bool) -> bool:
        """1 窓を取って書く。窓を最後まで処理できたら True (回が終わったかは `ctx.reason` で見る)。"""
        now = self._clock()
        held = _Held()
        admission = (StopAwareAdmission(self._admission, self._stopped)
                     if self._admission is not None else None)

        def attempt():
            return import_mt5(
                conn, symbol, start, stop, base_url=self._base_url,
                fetch=self._fetcher(conn, ctx, held), interval=self._base,
                clock=lambda: now, utc_day_windows=True, origin="live_compare",
                admission=admission, new_only=True, guard_circuit=True,
                min_overlap=MIN_OVERLAP if first else None,
                reread_wait=lambda: None)       # 間隔は `_pace` が空ける

        outcome = attempt()
        held.replay = held.fetched
        inserted, mismatched = outcome.inserted, outcome.mismatched
        retry_started = self._monotonic()
        while (outcome.failure == "database_busy" and held.fetched and ctx.reason is None
               and self._monotonic() - retry_started + WRITE_RETRY_WAIT_SEC
               <= WRITE_RETRY_LIMIT_SEC
               and self._monotonic() + WRITE_RETRY_WAIT_SEC - ctx.started < ROUND_LIMIT_SEC):
            if self._wait(WRITE_RETRY_WAIT_SEC):
                ctx.end("stopped")
                break
            outcome = attempt()
            inserted += outcome.inserted
            mismatched = max(mismatched, outcome.mismatched)
        result.inserted += inserted
        day = start.date().isoformat()
        others = [m for m in result.mismatches if m["day"] != day]
        if mismatched:
            result.mismatches = _newest_first(
                [*others, {"day": day, "count": mismatched, "seen": now.date().isoformat()}])
        elif (outcome.status == "ok" and len(others) < len(result.mismatches)
              and outcome.n_overlap >= self._count(conn, symbol, start, stop) - outcome.inserted):
            result.mismatches = others  # 前からある足を全部照合し直して一致した (手動の同期で直った)
        if held.slow:
            ctx.end("slow_response")
        if ctx.reason is not None and outcome.status != "ok":
            return False
        if held.symbol_reason is not None:
            result.result, result.reason = FAILED, held.symbol_reason
            return False
        if outcome.status == "ok":
            return True
        reason = outcome.deferred_reason or outcome.failure or outcome.status
        if reason == "database_busy":
            ctx.end("database_busy")
        result.result = PARTIAL if result.inserted else FAILED
        result.reason = reason
        return False

    def _count(self, conn, symbol: str, start: datetime, stop: datetime) -> int:
        return conn.execute(
            "SELECT COUNT(*) FROM ohlcv_history WHERE symbol=? AND interval=? AND source=? "
            "AND bar_time>=? AND bar_time<?",
            (symbol, self._base, self._history, start.isoformat(), stop.isoformat())).fetchone()[0]

    def _fetcher(self, conn, ctx: _Round, held: _Held) -> Callable[[str], object]:
        def fetch(url: str):
            if held.replay:
                return held.payload
            if held.slow:           # まだ採れる応答が無く、遅い応答の後なので次は要求しない
                ctx.end("slow_response")
                raise _Abort()
            if self._pace(ctx):
                raise _Abort()
            reason = self._gate(conn, ctx)
            if reason is not None:
                ctx.end(reason)
                raise _Abort()
            headers = {**_mt5_headers(), HISTORY_ID_HEADER: uuid.uuid4().hex}
            began = ctx.last_start = self._monotonic()
            try:
                with bridge_observe.caller_scope("history"):
                    response = self._request(url, headers=headers, timeout=HTTP_TIMEOUT_SEC)
            except httpx.TimeoutException:
                ctx.end("timeout")
                raise _Abort() from None
            except (httpx.HTTPError, OSError):
                ctx.end("bridge_unreachable")
                raise _Abort() from None
            elapsed = self._monotonic() - began
            status = response.status_code
            if status == 409:
                ctx.end("bridge_busy")
                raise _Abort()
            if status == 503:
                try:
                    _raise_mt5_time_rule_error(response)
                except BridgeTimeRuleMismatch:
                    ctx.end("time_rule_mismatch")
                except BridgeTimeUnverified:
                    ctx.end("time_rule_unverified")
                except httpx.HTTPError:
                    ctx.end("bridge_unavailable")
                ctx.end("bridge_unavailable")
                raise _Abort()
            if status == 404:
                code = response.headers.get(ERROR_CODE_HEADER)
                held.symbol_reason = ("symbol_not_found" if code == "symbol_unavailable"
                                      else "fetch_failed")
                raise _Abort()
            try:
                _raise_mt5_time_rule_error(response)
            except httpx.HTTPError:
                ctx.end("bridge_error")
                raise _Abort() from None
            try:
                payload = response.json()
            except ValueError:
                payload = None
            held.payload, held.fetched = payload, True
            held.slow = elapsed > SLOW_RESPONSE_SEC
            return payload
        return fetch

    def _pace(self, ctx: _Round) -> bool:
        """前の要求の開始から 5 秒空ける。停止・時間切れで待てなければ回を終えて True。"""
        if ctx.last_start is None:
            return False
        wait = REQUEST_SPACING_SEC - (self._monotonic() - ctx.last_start)
        if wait <= 0:
            return False
        if self._monotonic() + wait - ctx.started >= ROUND_LIMIT_SEC:
            ctx.end("time_budget")
            return True
        if self._wait(wait):
            ctx.end("stopped")
            return True
        return False

    # ---- 記録 --------------------------------------------------------------------

    def _record(self, conn, results: dict[str, _Symbol], ctx: _Round, started_at: datetime,
                previous: dict | None, old: dict) -> bool:
        """状態を書く。書けなかったら False (次の実行を早める)。"""
        symbols: dict[str, dict] = {}
        for name in self._symbols:
            r = results.get(name)
            if r is None:
                if name in old:
                    symbols[name] = {**old[name],
                                     **_mismatch_fields(self._kept_mismatches(old[name]))}
                continue
            symbols[name] = {"result": r.result, "reason": r.reason, "inserted": r.inserted,
                             "last_bar": r.last_bar, "review_day": r.review_day,
                             **_mismatch_fields(r.mismatches)}
        finished = self._clock()
        # 失敗した銘柄がある回は完走に数えない。要求しない銘柄 (skipped) は手動の案内が別に出る。
        # 最後の応答が遅くて回が終わっても、全銘柄を処理し終えていれば完走とする。
        complete = len(results) == len(self._symbols) and all(
            r.result in (OK, SKIPPED) for r in results.values())
        last_ok = finished.isoformat() if complete else (previous or {}).get("last_ok_at")
        try:
            first_run = datetime.fromisoformat((previous or {}).get("first_run_at")).isoformat()
        except (TypeError, ValueError):
            first_run = started_at.isoformat()
        state = {"version": STATE_VERSION,
                 "first_run_at": first_run,
                 "last_run_at": started_at.isoformat(),
                 "last_ok_at": last_ok, "reason": ctx.reason, "symbols": symbols}
        try:
            with self._scope():
                alert_state.set(conn, alert_state.HISTORY_REFERENCE_STATE_KEY,
                                json.dumps(state, sort_keys=True), now=finished)
        except WriteDeferred:
            _log.info("history reference state deferred: writer busy")
            return False
        except sqlite3.OperationalError as exc:
            _log.info("history reference state not written: %s", safe_error_text(exc))
            if conn.in_transaction:
                conn.rollback()
            return False
        return True

    def _load(self, conn) -> dict | None:
        try:
            value = json.loads(alert_state.get(conn, alert_state.HISTORY_REFERENCE_STATE_KEY))
        except (TypeError, ValueError, sqlite3.Error):
            return None
        # 壊れた記録は無かったものとして扱い、次の記録で置き換える。
        if not (isinstance(value, dict) and value.get("version") == STATE_VERSION
                and isinstance(value.get("symbols"), dict)):
            return None
        return value
