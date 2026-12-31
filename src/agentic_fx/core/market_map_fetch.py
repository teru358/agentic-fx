"""相場の見取り図の価格 (対ドル銘柄の 1 時間足と気配) を bridge から取る独自 tick。

scheduler の tick からは `poll` を呼ぶだけで、仕事は専用の 1 本の thread と自分の接続で行う
(`core_lock` は取らない)。開場中の毎時 2 分に 1 回、足を全銘柄、次に気配を全銘柄、残りで過去の
1 か月分を古い方へ取り、専用の表 (`store.market_map_bars`) だけに書く。

- 足は直近 48 本。取り終えた所がそれより古ければ、そこから 1 回に 1 か月までの範囲で追いつく。
- 窓の右端の足が応答に無ければ、最後の足は途中の値かもしれないので入れない。
- 同じ時刻の足が違う値で来たら上書きせず、数だけを残す。
- 追いつきと過去の分の窓は、暦で開いている時間の足がそろうまで位置を進めない。同じ窓への
  3 回目の応答でも欠けていれば、欠けたまま進める。
- 要求は単一 in-flight・開始間隔 5 秒以上で、時間切れ・接続失敗・409・503・遅い応答はその回を終える。
  1 回は 10 分まで。銘柄が無い・応答が壊れている場合は、その銘柄だけを飛ばす。
- 1 回の間は `history-fetch.lock` を持ち、履歴の取得と重ならない。取れなければ 10 分後。
"""
from __future__ import annotations

import logging
import math
import sqlite3
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import quote

import httpx

from agentic_fx._safe_error import safe_error_text
from agentic_fx.backtest.history_sync_plan import has_open_time
from agentic_fx.backtest.mt5_import import _validated_window_rows, _window_url
from agentic_fx.core.market_hours import is_market_open
from agentic_fx.core.polled_tick import PolledTick, RequestRound, immediate_write
from agentic_fx.core.writer_admission import WriteDeferred
from agentic_fx.datafeed import bridge_observe
from agentic_fx.datafeed.history_request import (
    ERROR_CODE_HEADER, BridgeBusy, RequestAbort, history_fetch)
from agentic_fx.datafeed.sources import (
    BridgeTimeRuleMismatch, BridgeTimeUnverified, parse_mt5_quote)
from agentic_fx.store.history_fetch_lock import (
    MARKET_MAP_ROUND_LIMIT_SEC, HistoryFetchBusy, history_fetch_lock)
from agentic_fx.store.market_map_bars import (
    first_bar_since, insert_bars, load_progress, save_progress)

_log = logging.getLogger(__name__)

AFTER_HOUR = timedelta(minutes=2)
LOCK_RETRY = timedelta(minutes=10)
ROUND_LIMIT_SEC = MARKET_MAP_ROUND_LIMIT_SEC
REQUEST_SPACING_SEC = 5.0
HTTP_TIMEOUT_SEC = 5.0
SLOW_RESPONSE_SEC = 2.0
WRITE_RETRY_WAIT_SEC = 1.0
WRITE_RETRY_LIMIT_SEC = 300.0
STATE_BUSY_TIMEOUT_MS = 250
# `afx status` が lock を一瞬だけ覗くのとぶつかっても、使用中と取り違えない長さ。
FETCH_LOCK_WAIT_SEC = 0.5
RECENT_BARS = 48
WINDOW = timedelta(days=31)
BACKFILL_REQUESTS = 7
BACKFILL_FLOOR = datetime(2025, 5, 1, tzinfo=timezone.utc)
ANSWER_LIMIT = 3        # 同じ窓を頼む回数の上限
_HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class MarketQuote:
    symbol: str
    bid: float
    ask: float
    quote_time: datetime
    received_at: datetime


@dataclass(frozen=True)
class FetchResult:
    """足と気配を取り終えた回。`quotes` は取れた銘柄だけ。`deadline` は回の期限 (monotonic)。"""
    started_at: datetime
    quotes: dict[str, MarketQuote]
    deadline: float


def eligible(settings) -> bool:
    """取得が動く構成: 見取り図の銘柄があり、MT5 が有効で bridge の宛先がある。"""
    mt5 = settings.datafeed.mt5
    return bool(settings.market_map.symbols and mt5.enabled and mt5.bridge_url)


def _floor_hour(t: datetime) -> datetime:
    return t.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def _time(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


class MarketMapFetchTick(PolledTick):
    thread_name = "market-map-fetch"
    log_name = "market map fetch"
    log = _log

    def __init__(self, *, open_conn: Callable[[], sqlite3.Connection], symbols: list[str],
                 base_url: str, state_fn: Callable[[sqlite3.Connection], str],
                 grace: timedelta, fetch_lock_dir: Path | None = None,
                 write_scope: Callable | None = None,
                 stop_event: threading.Event | None = None,
                 clock: Callable[[], datetime] | None = None,
                 monotonic: Callable[[], float] = time.monotonic,
                 is_open: Callable[[datetime], bool] = is_market_open,
                 request: Callable | None = None, wait: Callable[[float], bool] | None = None,
                 after_fetch: Callable[[sqlite3.Connection, FetchResult], None] | None = None
                 ) -> None:
        super().__init__(write_scope=write_scope, stop_event=stop_event, clock=clock,
                         monotonic=monotonic, wait=wait)
        self._open_conn = open_conn
        self._symbols = list(symbols)
        self._base_url = base_url.rstrip("/")
        self._state_fn = state_fn
        self._grace = grace
        self._fetch_lock_dir = fetch_lock_dir
        self._is_open = is_open
        self._request = request or bridge_observe.bridge_get
        self._after_fetch = after_fetch
        self._next_due = self._next_after(True)

    def _next_after(self, settled: bool) -> datetime:
        now = self._clock()
        if not settled:
            return now + LOCK_RETRY
        due = _floor_hour(now) + AFTER_HOUR
        return due if due > now else due + _HOUR

    # ---- 1 回の実行 --------------------------------------------------------------

    def run_once(self) -> bool:
        """1 回処理する。False (lock が取れなかった) なら 10 分後にやり直す。"""
        if self._stopped() or not self._symbols:
            return True
        conn = self._open_conn()
        try:
            conn.execute(f"PRAGMA busy_timeout={STATE_BUSY_TIMEOUT_MS}")
            started_at = self._clock()
            ctx = RequestRound(started=self._monotonic())
            if self._gate(conn, ctx) is not None:
                return True
            lock = (nullcontext() if self._fetch_lock_dir is None else
                    history_fetch_lock(self._fetch_lock_dir, wait_sec=FETCH_LOCK_WAIT_SEC))
            try:
                with lock:
                    result = self._run_round(conn, ctx, started_at)
            except HistoryFetchBusy:
                return False
            if ctx.reason is not None:
                _log.info("market map fetch ended early: %s", ctx.reason)
            if result is not None:
                self._hand_over(conn, result)
            return True
        finally:
            conn.close()

    def _hand_over(self, conn, result: FetchResult) -> None:
        """受け手の失敗はその回だけを飛ばす (取り直さない)。"""
        if self._after_fetch is None or self._stopped():
            return
        try:
            self._after_fetch(conn, result)
        except Exception as exc:  # noqa: BLE001
            _log.warning("market map hand over failed: %s", safe_error_text(exc))
            if conn.in_transaction:
                conn.rollback()

    def _run_round(self, conn, ctx: RequestRound, started_at: datetime) -> FetchResult | None:
        """足・気配・遅れた足・過去の分の順に取る。足と気配を全銘柄分終えた回だけ結果を返す。"""
        offset = int(started_at.timestamp() // 3600) % len(self._symbols)
        symbols = self._symbols[offset:] + self._symbols[:offset]
        quotes: dict[str, MarketQuote] = {}
        attempted = 0
        for step in (self._recent, self._quote):
            for symbol in symbols:
                if ctx.reason is not None:
                    break
                attempted += 1
                got = self._guarded(conn, symbol, step, ctx)
                if got is not None:
                    quotes[symbol] = got
        complete = attempted == 2 * len(symbols) and ctx.reason in (None, "slow_response")
        for symbol in symbols:
            if ctx.reason is not None:
                break
            self._guarded(conn, symbol, self._recent_if_late, ctx)
        if ctx.reason is None:
            self._guarded(conn, "backfill", lambda c, _, x: self._backfill(c, x), ctx)
        if not complete:
            return None
        return FetchResult(started_at, quotes, ctx.started + ROUND_LIMIT_SEC)

    def _guarded(self, conn, symbol: str, step: Callable, ctx: RequestRound):
        """1 銘柄の失敗で他を止めない。"""
        try:
            return step(conn, symbol, ctx)
        except Exception as exc:  # noqa: BLE001
            _log.warning("market map fetch %s failed: %s", symbol, safe_error_text(exc))
            if conn.in_transaction:
                conn.rollback()
            return None

    def _gate(self, conn: sqlite3.Connection, ctx: RequestRound) -> str | None:
        return self._gate_within(conn, ctx, ROUND_LIMIT_SEC)

    # ---- 足 ----------------------------------------------------------------------

    def _open_hours_back(self, end: datetime, count: int) -> datetime:
        """`end` より前の開場している 1 時間を `count` 本ぶん遡った時刻。"""
        t = end
        while count > 0 and end - t < WINDOW:
            t -= _HOUR
            if self._is_open(t):
                count -= 1
        return t

    def _recent(self, conn, symbol: str, ctx: RequestRound) -> None:
        end = _floor_hour(self._clock())
        start = self._open_hours_back(end, RECENT_BARS)
        progress = load_progress(conn, symbol)
        # 取り終えた所。追いつきの途中は `forward_from`、ふだんは一番新しい足
        position = _time(progress.forward_from or progress.newest_ts)
        stop = end
        catching_up = position is not None and position < start
        if catching_up:
            start, stop = position, min(position + WINDOW, end)
            while stop < end and not self._is_open(stop):
                stop += _HOUR           # 右端の足がある時刻で区切る
        fetched = self._bars(conn, symbol, ctx, start, stop)
        if fetched is None:
            return
        rows, received_at = fetched

        def apply(p) -> None:
            insert_bars(conn, p, rows, received_at=received_at.isoformat())
            if not catching_up:
                if p.forward_from and p.newest_ts and p.newest_ts >= p.forward_from:
                    p.forward_from = None
                p.forward_empty = 0
            elif self._window_done(rows, start, stop, p.forward_empty):
                p.forward_from, p.forward_empty = stop.isoformat(), 0
            else:
                p.forward_from, p.forward_empty = start.isoformat(), p.forward_empty + 1

        self._write(conn, ctx, symbol, apply)

    def _recent_if_late(self, conn, symbol: str, ctx: RequestRound) -> None:
        """直近の足が無い銘柄だけ、もう一度頼む。MT5 は、普段使わない銘柄の最初の要求に手元の
        古い履歴で答え、新しい足はその後に読み込む。追いつきの途中は頼み直さない。"""
        end = _floor_hour(self._clock())
        progress = load_progress(conn, symbol)
        newest = _time(progress.newest_ts)
        if newest is None or (progress.forward_from is None
                              and self._open_hours_back(end, RECENT_BARS) <= newest
                              < self._open_hours_back(end, 1)):
            self._recent(conn, symbol, ctx)

    def _window_done(self, rows: list[tuple], start: datetime, end: datetime,
                     answered: int) -> bool:
        """[start, end) を終えてよいか。開いている時間の足がそろったか、これが上限の回の応答。"""
        if answered + 1 >= ANSWER_LIMIT:
            return True
        have = {row[0] for row in rows}
        t = start
        while t < end:
            if t.isoformat() not in have and self._is_open(t):
                return False
            t += _HOUR
        return True

    def _backfill(self, conn, ctx: RequestRound) -> None:
        """取り終えた所から 1 か月ずつ遡る。1 回の実行で銘柄ごとに 1 要求まで、
        新しい側が足りない銘柄から。"""
        pending: list[tuple[datetime, str]] = []
        for symbol in self._symbols:
            progress = load_progress(conn, symbol)
            if progress.backfill_done or progress.oldest_ts is None:
                continue
            anchor = self._backfill_position(progress)
            if has_open_time(BACKFILL_FLOOR, anchor, is_open=self._is_open):
                pending.append((anchor, symbol))
            else:
                self._write(conn, ctx, symbol, self._finish_backfill)
        pending.sort(key=lambda item: item[0], reverse=True)
        for anchor, symbol in pending[:BACKFILL_REQUESTS]:
            if ctx.reason is not None:
                return
            self._guarded(conn, symbol,
                          lambda c, s, x, anchor=anchor: self._backfill_one(c, s, x, anchor), ctx)

    @staticmethod
    def _backfill_position(progress) -> datetime:
        """過去の分を終えた所。まだ 1 つも窓を頼んでいなければ、一番古い足。"""
        return _time(progress.backfill_to or progress.oldest_ts)

    @staticmethod
    def _finish_backfill(progress) -> None:
        progress.backfill_done = 1

    def _backfill_one(self, conn, symbol: str, ctx: RequestRound, position: datetime) -> None:
        start = max(position - WINDOW, BACKFILL_FLOOR)
        # 窓の右端は、応答が届いたと分かる取得済みの足
        edge = _time(first_bar_since(conn, symbol, position.isoformat())) or position
        fetched = self._bars(conn, symbol, ctx, start, edge)
        if fetched is None:
            return
        rows, received_at = fetched

        def apply(p) -> None:
            insert_bars(conn, p, rows, received_at=received_at.isoformat())
            if not self._window_done(rows, start, position, p.backfill_empty):
                p.backfill_to, p.backfill_empty = position.isoformat(), p.backfill_empty + 1
                return
            p.backfill_to, p.backfill_empty = start.isoformat(), 0
            if not has_open_time(BACKFILL_FLOOR, start, is_open=self._is_open):
                self._finish_backfill(p)

        self._write(conn, ctx, symbol, apply)

    def _bars(self, conn, symbol: str, ctx: RequestRound, start: datetime,
              end: datetime) -> tuple[list[tuple], datetime] | None:
        """[start, end) の確定した足と受け取った時刻。取れない・壊れていれば None。"""
        got = self._ask(conn, ctx, _window_url(self._base_url, symbol, start, end, "1h"),
                        symbol, history_id=True)
        if got is None:
            return None
        payload, received_at = got
        try:
            rows, right_edges = _validated_window_rows(
                payload, symbol=symbol, interval="1h", current=start, window_end=end,
                now=received_at, grace=self._grace, width_sec=3600)
        except ValueError as exc:
            _log.warning("market map bars of %s refused: %s", symbol, safe_error_text(exc))
            return None
        if not right_edges:     # 右端まで届いていない応答の最後の足は、途中の値かもしれない
            rows = rows[:-1]
        return [row[2:] for row in rows], received_at

    # ---- 気配 ----------------------------------------------------------------------

    def _quote(self, conn, symbol: str, ctx: RequestRound) -> MarketQuote | None:
        got = self._ask(conn, ctx, f"{self._base_url}/quote/{quote(symbol, safe='')}",
                        symbol, history_id=False)
        if got is None:
            return None
        payload, received_at = got
        try:
            if payload["symbol"] != symbol:
                raise ValueError("symbol mismatch")
            q = parse_mt5_quote(symbol, payload)
            if not (math.isfinite(q.ask) and 0 < q.bid <= q.ask):
                raise ValueError("bid/ask out of range")
        except (KeyError, TypeError, ValueError) as exc:
            _log.warning("market map quote of %s refused: %s", symbol, safe_error_text(exc))
            return None
        return MarketQuote(symbol, q.bid, q.ask, q.ts, received_at)

    # ---- 要求と書込み ----------------------------------------------------------------

    def _ask(self, conn, ctx: RequestRound, url: str, symbol: str, *,
             history_id: bool) -> tuple[object, datetime] | None:
        """間隔と開始の条件を見て 1 回要求する。回を終える失敗は `ctx` に理由を残す。"""
        if self._pace_within(ctx, REQUEST_SPACING_SEC, ROUND_LIMIT_SEC):
            return None
        reason = self._gate(conn, ctx)
        if reason is not None:
            ctx.end(reason)
            return None
        began = ctx.last_start = self._monotonic()
        answer = None
        try:
            payload = history_fetch(url, request=self._request, timeout=HTTP_TIMEOUT_SEC,
                                    history_id=history_id)
        except BridgeBusy:
            ctx.end("bridge_busy")
        except RequestAbort as exc:
            ctx.end(exc.code)
        except BridgeTimeRuleMismatch:
            ctx.end("time_rule_mismatch")
        except BridgeTimeUnverified:
            ctx.end("time_rule_unverified")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                ctx.end("bridge_error")
            else:
                _log.warning("market map %s is not served by the bridge: %s", symbol,
                             safe_error_text(exc.response.headers.get(ERROR_CODE_HEADER, "404")))
        except ValueError:
            _log.warning("market map response of %s is not JSON", symbol)
        else:
            answer = payload, self._clock()
        if self._monotonic() - began > SLOW_RESPONSE_SEC:     # 失敗の応答も遅ければ打ち切る
            ctx.end("slow_response")
        return answer

    def _write(self, conn, ctx: RequestRound, symbol: str, apply: Callable) -> bool:
        """銘柄の進みを読んで `apply` し、1 つの transaction で残す。保護の書込みに譲り、
        `WRITE_RETRY_LIMIT_SEC` か回の期限で諦めて回を終える。"""
        began = self._monotonic()
        while not self._stopped():
            try:
                with self._scope(), immediate_write(conn):
                    progress = load_progress(conn, symbol)
                    apply(progress)
                    save_progress(conn, progress)
                return True
            except WriteDeferred:
                pass
            except sqlite3.OperationalError as exc:
                _log.info("market map write not done: %s", safe_error_text(exc))
            after = self._monotonic() + WRITE_RETRY_WAIT_SEC
            if after - began > WRITE_RETRY_LIMIT_SEC or after - ctx.started >= ROUND_LIMIT_SEC:
                ctx.end("database_busy")
                return False
            if self._wait(WRITE_RETRY_WAIT_SEC):
                break
        ctx.end("stopped")
        return False
