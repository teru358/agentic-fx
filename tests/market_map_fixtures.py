"""見取り図の test が共有する、決まった形の 1 時間足。"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

from agentic_fx.core.market_hours import is_market_open
from agentic_fx.store.market_map_bars import Progress, insert_bars, save_progress

SYMBOLS = {"EUR": "EURUSD", "JPY": "USDJPY", "GBP": "GBPUSD", "AUD": "AUDUSD",
           "NZD": "NZDUSD", "CAD": "USDCAD", "CHF": "USDCHF"}
#: 対ドルの銘柄ごとの (起点の値, 1 時間の傾き)
SHAPE = {"EURUSD": (1.10, 0.00006), "USDJPY": (150.0, 0.00009), "GBPUSD": (1.27, 0.00002),
         "AUDUSD": (0.66, -0.00003), "NZDUSD": (0.60, -0.00007), "USDCAD": (1.36, 0.00001),
         "USDCHF": (0.88, -0.00002)}
AS_OF = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)      # 水曜
_HOUR = timedelta(hours=1)
_EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)


def price(symbol: str, t: datetime) -> float:
    base, slope = SHAPE[symbol]
    hours = (t - _EPOCH) / _HOUR
    return base * math.exp(slope * hours + 0.002 * math.sin(hours / 7 + len(symbol)))


def bar(symbol: str, t: datetime) -> tuple:
    """(ts, open, high, low, close, volume, spread)。"""
    o, c = price(symbol, t), price(symbol, t + _HOUR)
    return (t.isoformat(), o, max(o, c) * 1.0005, min(o, c) * 0.9995, c, 100.0, None)


def open_hours(end: datetime, count: int) -> list[datetime]:
    """`end` より前に始まる、開場している 1 時間足の始まりを古い順に。"""
    found, t = [], end
    while len(found) < count:
        t -= _HOUR
        if is_market_open(t):
            found.append(t)
    return found[::-1]


def seed_bars(conn, *, end: datetime = AS_OF, count: int = 60 * 24, symbols=SYMBOLS.values()):
    for symbol in symbols:
        progress = Progress(symbol)
        insert_bars(conn, progress, [bar(symbol, t) for t in open_hours(end, count)],
                    received_at=end.isoformat())
        save_progress(conn, progress)
    conn.commit()


def seed_history(conn, pair: str, *, end: datetime = AS_OF, hours: int = 120,
                 per_hour: int = 60, interval: str = "1m"):
    """評価用の履歴の足。1 時間を `per_hour` 本に分ける。"""
    step = _HOUR / per_hour
    rows = []
    for start in open_hours(end, hours):
        for i in range(per_hour):
            t = start + step * i
            p = price(pair, t)
            rows.append((pair, interval, t.isoformat(), p, p * 1.0001, p * 0.9999, p, 10.0,
                         "mt5"))
    conn.executemany(
        "INSERT INTO ohlcv_history (symbol, interval, bar_time, open, high, low, close, "
        "volume, source) VALUES (?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
