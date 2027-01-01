"""取得の回の後に、相場の見取り図を 1 行作る。取得の thread の中で、その接続を使う。

読み取りと計算の間は transaction を持たない。書込みは保護の書込みに譲り、塞がったままなら
`WRITE_RETRY_LIMIT_SEC` か回の期限で諦める。期限を過ぎた結果は残さない。失敗した回は飛ばす。
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from typing import Callable

import pandas as pd

from agentic_fx.core import world_moves
from agentic_fx.core.market_hours import is_market_open, open_time_between
from agentic_fx.core.market_map import DOLLAR_POSITION, calculate_market_map, volume_profile
from agentic_fx.core.market_map_fetch import FetchResult
from agentic_fx.core.polled_tick import immediate_write
from agentic_fx.core.writer_admission import WriteDeferred
from agentic_fx.store import market_maps
from agentic_fx.store import world_moves as world_closes
from agentic_fx.store.ohlcv import load_history_bars

_log = logging.getLogger(__name__)

_HOUR = timedelta(hours=1)
#: 流れと普段の値動き (60 営業日) に要る足が入る暦の長さ
BARS_SPAN = timedelta(days=110)
#: 価格帯に使う履歴の長さ (開場している時間)
PROFILE_HOURS = 120
#: 履歴の足がこの割合に満たなければ価格帯を出さない
PROFILE_COVERAGE = 0.9
PROFILE_MAX_LAG = timedelta(hours=3)
WRITE_RETRY_WAIT_SEC = 1.0
#: 世界の値動きの計算が、回の期限の前に空けておく保存の時間
SAVE_ROOM_SEC = 10.0
WRITE_RETRY_LIMIT_SEC = 300.0

_CURRENCIES = ("USD", *DOLLAR_POSITION)
_DOLLAR_PAIRS = {currency: currency + "USD" if position == "quote" else "USD" + currency
                 for currency, position in DOLLAR_POSITION.items()}


def _open_hours_back(end: datetime, count: int) -> datetime:
    """`end` より前の開場している 1 時間を `count` 本ぶん遡った時刻。"""
    t = end
    while count > 0:
        t -= _HOUR
        if is_market_open(t):
            count -= 1
    return t


def as_of_for(started_at: datetime) -> datetime:
    """`started_at` までに確定した、最後の開場している 1 時間足の終わり。"""
    end = started_at.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    return _open_hours_back(end, 1) + _HOUR


def _frame(rows: list[tuple]) -> pd.DataFrame:
    return pd.DataFrame(
        [row[1:] for row in rows], columns=["open", "high", "low", "close"],
        index=pd.to_datetime([row[0] for row in rows], utc=True, format="ISO8601"))


def _pair_like(pair: str) -> bool:
    return (len(pair) == 6 and pair[:3] in _CURRENCIES and pair[3:] in _CURRENCIES
            and pair[:3] != pair[3:])


def _calculate(conn, as_of: datetime, currencies: dict[str, str], pairs: list[str]
               ) -> tuple[dict, datetime] | None:
    """計算の結果と、使った最後の足の終わり。足が 1 本も無ければ None。"""
    since, before = (as_of - BARS_SPAN).isoformat(), as_of.isoformat()
    frames = {currency: _frame(market_maps.load_hourly(conn, symbol, since=since, before=before))
              for currency, symbol in currencies.items()}
    ends = [frame.index.max() for frame in frames.values() if len(frame)]
    if not ends:
        return None
    # 流れは銘柄ごと。対ドルの 7 銘柄と取引する銘柄のうち、足の無いものは不明になる
    charts = {pair: _frame([]) for pair in [*_DOLLAR_PAIRS.values(), *pairs]}
    charts.update({_DOLLAR_PAIRS[currency]: frame for currency, frame in frames.items()})
    result = calculate_market_map({**frames, **charts}, as_of,
                                  [pair for pair in pairs if _pair_like(pair)])
    result["trends"] = {pair: result["trends"][pair] for pair in charts}
    return result, max(ends).to_pydatetime() + _HOUR


def _profile(conn, pair: str, as_of: datetime, base_interval: str,
             pip_size_fn: Callable[[str], float]) -> dict:
    try:
        pip_size = pip_size_fn(pair)
    except Exception:  # noqa: BLE001 - 仕様の無い銘柄は価格帯だけを出さない
        return {"reason": "no_instrument_spec"}
    since = _open_hours_back(as_of, PROFILE_HOURS)
    width = pd.Timedelta(base_interval).to_pytimedelta()
    bars = [b for b in load_history_bars(conn, pair, base_interval, source="mt5",
                                         since=since, until=as_of)
            if b.ts < as_of]
    if not bars:
        return {"reason": "no_bars"}
    if open_time_between(bars[-1].ts + width, as_of) >= PROFILE_MAX_LAG:
        return {"reason": "stale_bars"}
    if len(bars) < PROFILE_COVERAGE * (PROFILE_HOURS * _HOUR / width):
        return {"reason": "insufficient_bars"}
    frame = pd.DataFrame([(b.low, b.high, b.volume) for b in bars],
                         columns=["low", "high", "volume"])
    try:
        zones = volume_profile(frame, pip_size, bars[-1].close, len(frame))
    except ValueError:
        return {"reason": "invalid_bars"}
    return {"zones": zones}


def _assets(conn, *, watch_symbols: list[str], currencies: dict[str, str], interval: str,
            now: datetime, run_deadline: float, monotonic: Callable[[], float]) -> dict:
    """世界の値動き。失敗しても見取り図は残すので、理由の固定語を返す。"""
    try:
        deadline = min(monotonic() + world_moves.LIMIT_SEC, run_deadline - SAVE_ROOM_SEC)

        def expired() -> bool:
            return monotonic() >= deadline

        def check() -> None:
            if expired():
                raise TimeoutError

        with world_closes.closes(conn, interval=interval, expired=expired) as (asset, currency):
            return world_moves.calculate(
                asset, currency, watch_symbols=watch_symbols, currencies=currencies,
                now=now, check=check)
    except Exception as exc:  # noqa: BLE001 - この節だけを出さない
        reason = "deadline" if isinstance(exc, TimeoutError) else "read_failed"
        _log.warning("market map assets not built: %s (%s)", reason, type(exc).__name__)
        return {"version": world_moves.VERSION, "reason": reason}


def _save(conn, row: dict, *, clock: Callable[[], datetime], deadline: float, write_scope, stop_event: threading.Event,
          monotonic: Callable[[], float], wait: Callable[[float], bool]) -> str | None:
    """残せなかった理由 (固定の語)。残せたら None。"""
    began = monotonic()
    while not stop_event.is_set():
        if monotonic() >= deadline:
            return "deadline"
        try:
            with write_scope() if write_scope is not None else nullcontext(), \
                    immediate_write(conn):
                # 書込みを待った分も入れる。採点は、この時刻より後の値動きだけを見る
                market_maps.insert(conn, created_at=clock().isoformat(), **row)
            return None
        except (WriteDeferred, sqlite3.OperationalError):
            pass
        after = monotonic() + WRITE_RETRY_WAIT_SEC
        if after - began > WRITE_RETRY_LIMIT_SEC or after >= deadline:
            return "database_busy"
        if wait(WRITE_RETRY_WAIT_SEC):
            break
    return "stopped"


def build_market_map(
        conn: sqlite3.Connection, result: FetchResult, *, currencies: dict[str, str],
        pairs: list[str], watch_symbols: list[str], base_interval: str,
        pip_size_fn: Callable[[str], float],
        write_scope: Callable | None, stop_event: threading.Event,
        clock: Callable[[], datetime], monotonic: Callable[[], float] = time.monotonic,
        wait: Callable[[float], bool] | None = None) -> None:
    """`MarketMapFetchTick` の `after_fetch`。`currencies` は通貨 → 業者での銘柄の名前。"""
    try:
        as_of = as_of_for(result.started_at)
        calculated = _calculate(conn, as_of, currencies, pairs)
        if calculated is None:
            reason = "no_bars"
        else:
            market_map, last_bar_at = calculated
            market_map["profiles"] = {
                pair: _profile(conn, pair, as_of, base_interval, pip_size_fn) for pair in pairs}
            market_map["assets"] = _assets(
                conn, watch_symbols=watch_symbols, currencies=currencies,
                interval=base_interval, now=result.started_at, run_deadline=result.deadline,
                monotonic=monotonic)
            quotes = {symbol: {"bid": q.bid, "ask": q.ask,
                               "quote_time": q.quote_time.isoformat(),
                               "received_at": q.received_at.isoformat()}
                      for symbol, q in result.quotes.items()}
            reason = _save(
                conn, {"last_bar_at": last_bar_at.isoformat(), "result": market_map,
                       "quotes": quotes},
                clock=clock, deadline=result.deadline, write_scope=write_scope, stop_event=stop_event,
                monotonic=monotonic, wait=wait or stop_event.wait)
        if reason is not None:
            _log.warning("market map not built: %s", reason)
    except Exception as exc:  # noqa: BLE001 - その回を飛ばす
        _log.warning("market map not built: build_failed (%s)", type(exc).__name__)
        if conn.in_transaction:
            conn.rollback()
