"""相場の見取り図の記録。作った時に見えていた値を 1 行ずつ足し、後から直さない。

読むのは見取り図の表示だけ。取引判断・振り返り・改善・発注・評価の経路から import しない。
書込みは呼び出し側の transaction で行う (ここでは commit しない)。
"""
from __future__ import annotations

import json
import sqlite3


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def load_hourly(conn: sqlite3.Connection, symbol: str, *, since: str, before: str) -> list[tuple]:
    """[since, before) に始まる 1 時間足を古い順に (ts, open, high, low, close)。"""
    return [tuple(row) for row in conn.execute(
        "SELECT ts, open, high, low, close FROM market_map_bars "
        "WHERE symbol=? AND ts>=? AND ts<? ORDER BY ts", (symbol, since, before))]


def insert(conn: sqlite3.Connection, *, created_at: str, last_bar_at: str, result: dict,
           quotes: dict) -> None:
    """足が進んでいない回も残す (気配は新しい)。"""
    included = {label: period["included"] for label, period in result["strength"].items()}
    conn.execute(
        "INSERT INTO market_maps (created_at, rules_version, last_bar_at, currencies_json, "
        "result_json, quotes_json) VALUES (?,?,?,?,?,?)",
        (created_at, result["rules_version"], last_bar_at, _json(included), _json(result),
         _json(quotes)))


def table_exists(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_maps'"
                        ).fetchone() is not None


def _load(row) -> dict | None:
    if row is None:
        return None
    return {"created_at": row[0], "rules_version": row[1], "last_bar_at": row[2],
            "result": json.loads(row[3])}


_SELECT = "SELECT created_at, rules_version, last_bar_at, result_json FROM market_maps "


def latest(conn: sqlite3.Connection) -> dict | None:
    return _load(conn.execute(_SELECT + "ORDER BY id DESC LIMIT 1").fetchone())


def at(conn: sqlite3.Connection, last_bar_at: str) -> dict | None:
    """その足までで作った最初の行。"""
    return _load(conn.execute(_SELECT + "WHERE last_bar_at=? ORDER BY id LIMIT 1",
                              (last_bar_at,)).fetchone())
