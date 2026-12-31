"""相場の見取り図の 1 時間足と、銘柄ごとの取得の進み。

読むのは見取り図だけ。取引判断・振り返り・改善・発注・評価の経路から import しない。
書込みは呼び出し側の transaction で行う (ここでは commit しない)。
"""
from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass

from agentic_fx.store.db import values_match


@dataclass
class Progress:
    symbol: str
    oldest_ts: str | None = None
    newest_ts: str | None = None
    backfill_done: int = 0
    mismatch_count: int = 0
    backfill_to: str | None = None      # 過去の分を終えた所。ここより前を次に取る
    backfill_empty: int = 0             # その窓への、足が足りなかった応答の回数
    forward_from: str | None = None     # 追いつきを終えた所。ここより後を次に取る
    forward_empty: int = 0              # その窓への、足が足りなかった応答の回数


def load_progress(conn: sqlite3.Connection, symbol: str) -> Progress:
    cursor = conn.execute("SELECT * FROM market_map_progress WHERE symbol=?", (symbol,))
    row = cursor.fetchone()
    if row is None:
        return Progress(symbol)
    return Progress(**{d[0]: value for d, value in zip(cursor.description, row)})


def save_progress(conn: sqlite3.Connection, progress: Progress) -> None:
    values = asdict(progress)
    conn.execute(
        f"INSERT OR REPLACE INTO market_map_progress ({', '.join(values)}) "
        f"VALUES ({', '.join('?' * len(values))})", tuple(values.values()))


def first_bar_since(conn: sqlite3.Connection, symbol: str, ts: str) -> str | None:
    return conn.execute("SELECT MIN(ts) FROM market_map_bars WHERE symbol=? AND ts>=?",
                        (symbol, ts)).fetchone()[0]


def insert_bars(conn: sqlite3.Connection, progress: Progress, rows: list[tuple],
                *, received_at: str) -> int:
    """無い足だけを足し、足した本数を返す。`rows` は (ts, open, high, low, close, volume, spread)。

    同じ時刻で 4 本値か出来高が違う足は上書きせず、`progress.mismatch_count` に届いた回数を
    足す (同じ足が次の回にも違えば、また数える)。`progress` の新旧の端も進める。"""
    inserted = 0
    for ts, o, h, low, c, volume, spread in rows:
        old = conn.execute(
            "SELECT open, high, low, close, volume FROM market_map_bars "
            "WHERE symbol=? AND ts=?", (progress.symbol, ts)).fetchone()
        if old is not None:
            if not all(values_match(a, b) for a, b in zip(old, (o, h, low, c, volume))):
                progress.mismatch_count += 1
            continue
        conn.execute(
            "INSERT INTO market_map_bars (symbol, ts, open, high, low, close, volume, "
            "spread, received_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (progress.symbol, ts, o, h, low, c, volume, spread, received_at))
        inserted += 1
    ends = conn.execute("SELECT MIN(ts), MAX(ts) FROM market_map_bars WHERE symbol=?",
                        (progress.symbol,)).fetchone()
    progress.oldest_ts, progress.newest_ts = ends[0], ends[1]
    return inserted
