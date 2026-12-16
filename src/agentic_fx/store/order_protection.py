"""注文ごとの保護の記録: どの足まで判定したか、約定した足、決済の証拠。

`applied_through` は後退させない。表に行が無い注文は、まだ 1 本も判定していない。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from agentic_fx.store.db import rollback_or_block

_TIMES = frozenset({"applied_through", "fill_bar_time", "filled_effective_at", "missing_from",
                    "deadline_at", "close_price_at"})
_FIELDS = _TIMES | {"missing_bars", "close_price", "close_reason", "close_basis"}


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("protection record times must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat()


def get(conn: sqlite3.Connection, order_id: int) -> dict | None:
    """1 行。時刻の列は UTC の datetime にして返す。"""
    row = conn.execute("SELECT * FROM order_protection WHERE order_id=?", (order_id,)).fetchone()
    if row is None:
        return None
    return {key: datetime.fromisoformat(value) if key in _TIMES and value is not None else value
            for key, value in dict(row).items()}


def write(conn: sqlite3.Connection, order_id: int, *, now: datetime, **fields) -> None:
    """渡した列だけを書く (行が無ければ作る)。commit は呼び出し元が行う。"""
    unknown = set(fields) - _FIELDS
    if unknown:
        raise ValueError(f"unknown protection fields: {sorted(unknown)}")
    through = fields.get("applied_through")
    if through is not None:
        before = get(conn, order_id)
        if before is not None and before["applied_through"] is not None \
                and through < before["applied_through"]:
            raise ValueError("applied_through must not go back")
    values = {key: _iso(value) if key in _TIMES and value is not None else value
              for key, value in fields.items()}
    values["updated_at"] = _iso(now)
    columns = ", ".join(("order_id", *values))
    marks = ", ".join("?" * (len(values) + 1))
    updates = ", ".join(f"{key}=excluded.{key}" for key in values)
    conn.execute(f"INSERT INTO order_protection ({columns}) VALUES ({marks}) "
                 f"ON CONFLICT(order_id) DO UPDATE SET {updates}",
                 (order_id, *values.values()))


def advance(conn: sqlite3.Connection, order_id: int, *, now: datetime, **fields) -> None:
    """`write` して commit する。失敗したら戻して例外を返す。"""
    try:
        write(conn, order_id, now=now, **fields)
        conn.commit()
    except BaseException:
        rollback_or_block(conn)
        raise
