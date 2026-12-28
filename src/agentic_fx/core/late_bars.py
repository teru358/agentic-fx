"""注文の処理が通り過ぎた後に届いた足 (後着足) と、既に確定した処理との食い違いを探す (純関数)。

保有中の注文の SL/TP は見ない (後着足の価格で決済する側が見る)。食い違っても注文は変えない。
"""
from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from agentic_fx.core.contracts import Bar
from agentic_fx.core.order_protection import (
    BASIS_BAR, BASIS_DEADLINE, BASIS_LATE, BASIS_QUOTE, close_at_open)
from agentic_fx.core.paper_fills import PriceOffsets, check_exit, check_limit_fill, exit_hits

KIND_BOTH, KIND_LIMIT = "both", "limit"
KIND_DEADLINE, KIND_UNKNOWN = "deadline", "unknown"
_SETTLED = frozenset({"closed", "closing"})
_UNFILLED = frozenset({"pending_fill", "expired", "cancelled"})
_TERMINAL = frozenset({"closed", "expired", "cancelled"})
_NEVER_LIVE = frozenset({"approval_pending", "rejected", "invalidated"})
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True, slots=True)
class Difference:
    """`decided_*` は保存済みの処理 (決済、指値なら約定) の価格と時刻。無ければ None。"""

    order_id: int
    pair: str
    bar: Bar
    kind: str
    decided_price: float | None
    decided_at: datetime | None


def _time(value) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime) or value.tzinfo is None:
        return None
    return value.astimezone(timezone.utc)


def _finite(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def late_differences(order: dict, bars: Sequence[Bar], *, width: timedelta, offsets_fn: Callable[[Bar], PriceOffsets],
                     first: datetime | None, deadline: datetime | None,
                     fill_bar_time: datetime | None, mark: dict) -> list[Difference]:
    """指値の約定前と決済まで、それぞれ最初に食い違う足だけを返す。

    `first` は保有中の判定を始めた足 (決めきれなければ None)、`mark` は保護の記録。
    """
    status = str(order.get("status"))
    if not bars or status in _NEVER_LIVE:
        return []
    bars = sorted(bars, key=lambda bar: bar.ts)
    created = _time(order.get("created_at"))
    end = _time(order.get("closed_at") or order.get("updated_at")) if status in _TERMINAL else None

    def found(bar: Bar, kind: str, price=None, at=None) -> Difference:
        return Difference(order["id"], order["pair"], bar, kind, price, at)

    def unknown() -> list[Difference]:
        alive = (bar for bar in bars if (created is None or bar.ts + width > created)
                 and (end is None or bar.ts < end))
        bar = next(alive, None)
        return [] if bar is None else [found(bar, KIND_UNKNOWN)]

    if created is None or (status in _TERMINAL and end is None):
        return unknown()
    if end is not None and end < created:
        return [found(bars[0], KIND_UNKNOWN)]     # 逆転した生存期間は、窓の外として消さない
    if status not in _SETTLED | _UNFILLED | {"open"} \
            or order.get("direction") not in ("long", "short"):
        return unknown()

    result: list[Difference] = []
    filled = _time(order.get("filled_at"))
    if order.get("entry_type") == "limit":
        expires = _time(order.get("expires_at"))
        if (not _finite(order.get("requested_price"))
                or (order.get("expires_at") is not None and (expires is None or expires < created))
                or (status in _UNFILLED) != (order.get("filled_at") is None)):
            return unknown()

        def waiting(bar: Bar) -> bool:
            if expires is not None and bar.ts + width > expires:
                return False
            if status == "pending_fill":
                through = mark.get("applied_through")
                return through is not None and bar.ts <= through
            if status in _UNFILLED:
                return bar.ts + width <= end
            if fill_bar_time is not None:
                return bar.ts < fill_bar_time
            return filled is not None and bar.ts + width <= filled

        placed = created - (created - _EPOCH) % width
        placed = placed if placed == created else placed + width
        touched = next((bar for bar in bars if bar.ts >= placed and waiting(bar)
                        and check_limit_fill(order, bar, offsets_fn(bar)) is not None), None)
        if touched is not None:
            result.append(found(touched, KIND_LIMIT, order.get("avg_fill_price"), filled))

    if status not in _SETTLED:
        return result
    tp = order.get("take_profit")
    basis, decided_at = mark.get("close_basis"), mark.get("close_price_at")
    price = mark.get("close_price") if decided_at is not None else order.get("close_price")
    whole = basis not in (BASIS_BAR, BASIS_DEADLINE, BASIS_LATE)
    decided_at = decided_at or end
    if (first is None or filled is None or decided_at is None
            or not _finite(order.get("stop_loss")) or (tp is not None and not _finite(tp))):
        return result + unknown()

    for bar in bars:
        if bar.ts < first or (deadline is not None and bar.ts + width > deadline):
            continue
        # 決済に使った足は開始の時刻で、気配で決めた決済は足の終わりで比べる
        if bar.ts + width > decided_at if whole else bar.ts >= decided_at:
            continue
        entry = bar.ts == fill_bar_time
        hit = check_exit(order, bar, offsets_fn(bar), entry_same_bar=entry)
        if hit is not None:
            both = all(exit_hits(order, bar, offsets_fn(bar))) and not entry
            return result + [found(bar, KIND_BOTH if both else hit[0], price, decided_at)]
    if deadline is not None and basis in (BASIS_LATE, BASIS_QUOTE):
        bar = next((bar for bar in bars if deadline <= bar.ts < decided_at), None)
        if bar is not None:
            due = close_at_open(order, bar, offsets_fn(bar), deadline, width)
            if (due.price, due.reason) != (price, mark.get("close_reason")):
                kind = due.reason if due.reason in ("sl", "tp") else KIND_DEADLINE
                result.append(found(bar, kind, price, decided_at))
    return result
