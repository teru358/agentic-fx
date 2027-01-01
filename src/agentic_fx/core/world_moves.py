"""世界の値動きの計算。終値は、呼び出し側が渡す関数で読む。"""
from __future__ import annotations

import json
import math
import statistics
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from agentic_fx.core.market_hours import is_market_open, open_time_between
from agentic_fx.core.market_map import DOLLAR_POSITION

VERSION = 1
#: 銘柄 → (組の名前, 値段の通貨)
ASSETS = {"US500": ("株 (米)", "USD"), "JP225": ("株 (日)", "JPY"),
          "XAUUSD": ("金", "USD"), "USOIL": ("原油", "USD")}
PERIODS = (("24h", timedelta(days=1)), ("7d", timedelta(days=7)))
#: 計算の全体の期限
LIMIT_SEC = 2.0
MAX_BYTES = 4096

_MINUTE = timedelta(minutes=1)
_HOUR = timedelta(hours=1)
#: その時刻の足が無いときに、何時間前の終値まで使うか
_LOOKBACK = timedelta(hours=2)
#: 終わりの時刻を探す範囲 (開場している時間)
_END_SEARCH = timedelta(hours=24)
_USUAL_DAYS, _USUAL_MIN = 60, 40

Close = tuple[datetime, float]
#: (銘柄, 足の終わりの下限, 上限) → 範囲で一番新しい足の (終わり, 終値)
ReadClose = Callable[[str, datetime, datetime], "Close | None"]


def price_at(read: ReadClose, symbol: str, t: datetime) -> Close | None:
    """時刻 `t` の値段。`t` までが閉場なら、閉場した時刻の値段にする。

    値段は `t` に終わる足の終値なので、開場中かは `t` の直前で見る。
    """
    while not is_market_open(t - _MINUTE):
        t -= _HOUR
    return read(symbol, t - _LOOKBACK, t)


def weekdays_before(end: datetime) -> list[datetime]:
    """`end` より前の 60 個の平日の、同じ時刻。"""
    result, day = [], end
    while len(result) < _USUAL_DAYS:
        day -= timedelta(days=1)
        if day.weekday() < 5:
            result.append(day)
    return result


def _log_change(first: Close | None, last: Close | None) -> float | None:
    if first is None or last is None or first[1] <= 0 or last[1] <= 0:
        return None
    return math.log(last[1] / first[1])


def _average_change(change: float, currency: str, legs: dict[str, float]) -> float | None:
    """主要 8 通貨の平均で見た変化。`legs` は通貨の対ドルの対数変化率で、USD は含めない。"""
    if set(legs) != set(DOLLAR_POSITION):
        return None
    values = {"USD": 0.0, **legs}
    return change + values[currency] - sum(values.values()) / len(values)


def _usual(change: float, history: list[float]) -> dict:
    """普段との比と向き。"""
    unknown = {"vs_usual": None, "direction": None}
    if len(history) < _USUAL_MIN:
        return unknown | {"usual_reason": "insufficient_history"}
    median = statistics.median(abs(x) for x in history)
    if not median:
        return unknown | {"usual_reason": "zero_median"}
    ratio = abs(change) / median
    direction = "flat" if ratio < 0.5 else "up" if change > 0 else "down"
    return {"vs_usual": ratio, "direction": direction}


def movement(change: float | None, currency: str, legs: dict[str, float],
             history: list[float]) -> dict:
    """1 銘柄・1 期間の値。`change` は値段の通貨で測った対数変化率。"""
    if change is None:
        return {"reason": "missing_price"}
    average = _average_change(change, currency, legs)
    out = {"change": change, "average_change": average}
    if average is None:
        out["reason"] = "missing_currency"
    return out | _usual(change, history)


def _common_end(read_asset: ReadClose, read_currency: ReadClose, symbol: str,
                currencies: dict[str, str], now: datetime) -> datetime | None:
    """銘柄の足と 7 通貨の足がそろう、一番新しい正時。"""
    end = now.replace(minute=0, second=0, microsecond=0)
    while open_time_between(end, now) <= _END_SEARCH:
        if read_asset(symbol, end, end) is not None and all(
                read_currency(raw, end, end) is not None for raw in currencies.values()):
            return end
        end -= _HOUR
    return None


def _currency_legs(read: ReadClose, currencies: dict[str, str], start: datetime,
                   end: datetime) -> dict[str, float]:
    legs = {}
    for currency, raw in currencies.items():
        change = _log_change(price_at(read, raw, start), price_at(read, raw, end))
        if change is not None:
            legs[currency] = change if DOLLAR_POSITION[currency] == "quote" else -change
    return legs


def _history(read: ReadClose, symbol: str, end: datetime, span: timedelta) -> list[float]:
    changes = (_log_change(price_at(read, symbol, past - span), price_at(read, symbol, past))
               for past in weekdays_before(end))
    return [change for change in changes if change is not None]


def _period(read_asset: ReadClose, read_currency: ReadClose, symbol: str,
            currencies: dict[str, str], end: datetime, span: timedelta) -> dict:
    start = end - span
    first, last = price_at(read_asset, symbol, start), price_at(read_asset, symbol, end)
    entry = movement(_log_change(first, last), ASSETS[symbol][1],
                     _currency_legs(read_currency, currencies, start, end),
                     _history(read_asset, symbol, end, span))
    entry["start_price_at"] = None if first is None else first[0].isoformat()
    entry["end_price_at"] = None if last is None else last[0].isoformat()
    return entry


def _item(read_asset: ReadClose, read_currency: ReadClose, symbol: str,
          currencies: dict[str, str], now: datetime) -> dict:
    group, currency = ASSETS[symbol]
    item: dict = {"group": group, "currency": currency}
    if set(currencies) != set(DOLLAR_POSITION):
        return item | {"reason": "missing_currency"}
    end = _common_end(read_asset, read_currency, symbol, currencies, now)
    if end is None:
        return item | {"reason": "missing_common_end"}
    item["end"] = end.isoformat()
    item["periods"] = {
        label: _period(read_asset, read_currency, symbol, currencies, end, span)
        for label, span in PERIODS}
    return item


def _checked(read: ReadClose, check: Callable[[], None]) -> ReadClose:
    def checked(symbol: str, first_end: datetime, last_end: datetime) -> Close | None:
        check()
        return read(symbol, first_end, last_end)
    return checked


def calculate(read_asset: ReadClose, read_currency: ReadClose, *, watch_symbols: list[str],
              currencies: dict[str, str], now: datetime, check: Callable[[], None]) -> dict:
    """見取り図の `assets`。`currencies` は通貨 → 業者での銘柄の名前。

    `check` は期限を過ぎていれば例外を出す。終値を 1 つ読むたびに呼ぶ。
    """
    now = now.astimezone(timezone.utc)
    read_asset, read_currency = _checked(read_asset, check), _checked(read_currency, check)
    items = {symbol: _item(read_asset, read_currency, symbol, currencies, now)
             for symbol in ASSETS if symbol in watch_symbols}
    check()
    out = {"version": VERSION, "items": items}
    if len(json.dumps(out, ensure_ascii=False).encode()) > MAX_BYTES:
        return {"version": VERSION, "reason": "too_large"}
    return out
