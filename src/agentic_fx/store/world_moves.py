"""世界の値動きに使う終値を、決めた範囲だけ期限付きで読む。"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta

import pandas as pd

_HOUR = timedelta(hours=1)
#: この命令数ごとに期限を見る
_PROGRESS_OPS = 1000
_ASSET_SQL = ("SELECT bar_time, close FROM ohlcv_history WHERE symbol=? AND interval=? "
              "AND source='mt5' AND bar_time>=? AND bar_time<=? ORDER BY bar_time DESC LIMIT 1")
_CURRENCY_SQL = ("SELECT ts, close FROM market_map_bars WHERE symbol=? AND ts>=? AND ts<=? "
                 "ORDER BY ts DESC LIMIT 1")

#: (銘柄, 足の終わりの下限, 上限) → 範囲で一番新しい足の (終わり, 終値)
ReadClose = Callable[[str, datetime, datetime], "tuple[datetime, float] | None"]


def _latest(conn: sqlite3.Connection, sql: str, key: tuple, width: timedelta,
            first_end: datetime, last_end: datetime) -> tuple[datetime, float] | None:
    """足は始まりの時刻で持つので、終わりの範囲を足の長さだけ戻して引く。"""
    row = conn.execute(sql, (*key, (first_end - width).isoformat(),
                             (last_end - width).isoformat())).fetchone()
    return None if row is None else (datetime.fromisoformat(row[0]) + width, float(row[1]))


@contextmanager
def closes(conn: sqlite3.Connection, *, interval: str,
           expired: Callable[[], bool]) -> Iterator[tuple[ReadClose, ReadClose]]:
    """参照銘柄 (`interval` の足) と通貨 (1 時間足) の終値を読む関数。

    `expired` が真になった SQL は途中で止め、`TimeoutError` にする。時刻は UTC で渡す。
    """
    width = pd.Timedelta(interval).to_pytimedelta()
    if not timedelta(0) < width <= _HOUR:
        raise ValueError("unsupported interval")

    def asset(symbol: str, first_end: datetime, last_end: datetime):
        return _latest(conn, _ASSET_SQL, (symbol, interval), width, first_end, last_end)

    def currency(symbol: str, first_end: datetime, last_end: datetime):
        return _latest(conn, _CURRENCY_SQL, (symbol,), _HOUR, first_end, last_end)

    conn.set_progress_handler(lambda: int(expired()), _PROGRESS_OPS)
    try:
        yield asset, currency
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
            raise TimeoutError from None
        raise
    finally:
        conn.set_progress_handler(None, 0)
