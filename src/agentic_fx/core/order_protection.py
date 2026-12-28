"""注文 1 件に、まだ判定していない足を古い順に当て、次の 1 手を決める (純関数)。

足・期限・約定・決済を時刻の順に見る。DB も時計も読まず、書込みもしない。足の SL/TP と指値の
到達の式は `paper_fills` のものを使う。時刻の向き:
- 期限以前に終わる足は、期限より先に判定する。
- 期限以後に始まる最初の足は、open だけを使う (高値・安値は期限の後の値動き)。
- 期限をまたぐ足は、期限の後の値動きを含むので判定に使わない。
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from agentic_fx.core import market_hours
from agentic_fx.core.contracts import Bar
from agentic_fx.core.paper_fills import PriceOffsets, check_exit, check_limit_fill

REASON_DAY = "day_rollover"
BASIS_BAR = "bar"
BASIS_DEADLINE = "deadline_bar"
BASIS_LATE = "late_bar"
BASIS_QUOTE = "live_quote"


@dataclass(frozen=True, slots=True)
class Close:
    """決済する。`price_at` は価格の時刻 (足の開始)。"""

    reason: str
    price: float
    price_at: datetime
    basis: str


@dataclass(frozen=True, slots=True)
class Fill:
    """指値が約定する。約定した足は、続けて保有中の注文として判定する。"""

    bar: Bar
    price: float


@dataclass(frozen=True, slots=True)
class Expire:
    """期限までの足を全部見たが約定しなかった。"""


@dataclass(frozen=True, slots=True)
class Plan:
    """`action` が None なら、渡された足の中では何も起きない。

    `applied_through` は判定し終えた最後の足。1 本も終えていなければ None (水位を変えない)。
    決済・約定の足は含まない。欠けた足は、前の足との間の開場中の足数で数える。
    """

    action: Close | Fill | Expire | None
    applied_through: datetime | None
    missing_bars: int = 0
    missing_from: datetime | None = None


class _Progress:
    """足を進めながら、順序と欠けを確かめる。"""

    def __init__(self, after: datetime | None, width: timedelta) -> None:
        self._previous, self._width = after, width
        self.applied: datetime | None = None
        self.missing, self.missing_from = 0, None

    def enter(self, bar: Bar) -> None:
        if self._previous is not None:
            if bar.ts <= self._previous:
                raise ValueError("bars must be in ascending order without duplicates")
            expected = market_hours.next_expected_trading_time(self._previous, self._width)
            if expected < bar.ts:
                self.missing += int(
                    market_hours.open_time_between(expected, bar.ts) / self._width)
                self.missing_from = self.missing_from or expected
        self._previous = bar.ts

    def done(self, bar: Bar) -> None:
        self.applied = bar.ts

    def plan(self, action) -> Plan:
        return Plan(action, self.applied, self.missing, self.missing_from)


def plan_open(order: dict, bars: Sequence[Bar], *, width: timedelta, offsets_fn: Callable[[Bar], PriceOffsets],
              deadline: datetime | None, fill_bar_time: datetime | None = None,
              after: datetime | None = None) -> Plan:
    """保有中の注文。`deadline` は日次決済の期限 (無ければ None)、`after` は前回までの水位。

    `fill_bar_time` の足は約定と TP の順序が分からないので、TP だけでは決済しない。
    """
    progress = _Progress(after, width)
    for bar in bars:
        progress.enter(bar)
        if deadline is not None and bar.ts >= deadline:
            return progress.plan(close_at_open(order, bar, offsets_fn(bar), deadline, width))
        if deadline is None or bar.ts + width <= deadline:
            hit = check_exit(order, bar, offsets_fn(bar), entry_same_bar=bar.ts == fill_bar_time)
            if hit is not None:
                return progress.plan(Close(*hit, bar.ts, BASIS_BAR))
        progress.done(bar)
    return progress.plan(None)


def plan_late(order: dict, bars: Sequence[Bar], *, width: timedelta, offsets_fn: Callable[[Bar], PriceOffsets],
              first: datetime, applied_through: datetime | None,
              deadline: datetime | None, fill_bar_time: datetime | None) -> Close | None:
    """保有中の注文に、水位が通り過ぎた後に届いた足を当てる。水位より新しい足は `plan_open` が見る。"""
    if applied_through is None or applied_through < first:
        return None
    for bar in sorted(bars, key=lambda item: item.ts):
        if not first <= bar.ts <= applied_through:
            continue
        if deadline is not None and bar.ts + width > deadline:
            continue
        hit = check_exit(order, bar, offsets_fn(bar), entry_same_bar=bar.ts == fill_bar_time)
        if hit is not None:
            return Close(*hit, bar.ts, BASIS_BAR)
    return None


def close_at_open(order: dict, bar: Bar, offsets: PriceOffsets, deadline: datetime,
                  width: timedelta) -> Close:
    """期限以後の最初の足の open で決済する。open が SL/TP を越えていれば理由だけが変わる。"""
    long = order["direction"] == "long"
    bid, ask = offsets
    price = bar.open + (bid if long else ask)
    sl, tp = order["stop_loss"], order["take_profit"]
    if price <= sl if long else price >= sl:
        reason = "sl"
    elif tp is not None and (price >= tp if long else price <= tp):
        reason = "tp"
    else:
        reason = REASON_DAY
    basis = BASIS_DEADLINE if bar.ts - deadline < width else BASIS_LATE
    return Close(reason, price, bar.ts, basis)


def plan_pending(order: dict, bars: Sequence[Bar], *, width: timedelta, offsets_fn: Callable[[Bar], PriceOffsets],
                 expires_at: datetime | None, may_fill: Callable[[Bar, float], bool],
                 after: datetime | None = None) -> Plan:
    """約定待ちの指値。`may_fill` は指値に届いた足についてだけ、約定を許すかを尋ねる。"""
    progress = _Progress(after, width)
    for bar in bars:
        progress.enter(bar)
        if expires_at is not None and bar.ts + width > expires_at:
            return progress.plan(Expire())
        price = check_limit_fill(order, bar, offsets_fn(bar))
        if price is not None and may_fill(bar, price):
            return progress.plan(Fill(bar, price))
        progress.done(bar)
    return progress.plan(None)
