"""ペーパー約定判定 (純関数) — 1 分足 high/low、SL 優先、ギャップ滑り。設計書 §5。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from typing import Sequence

from agentic_fx.core.contracts import BID_ASK_SOURCES, Bar
from agentic_fx.core import market_hours
from agentic_fx.store import ohlcv_slices, signal_shadow


PriceOffsets = tuple[float, float]


def price_offsets(source: str, spread: float) -> PriceOffsets:
    """源の価格から bid・ask への差。未知の源は中間値とみなす。"""
    return (0.0, spread) if source in BID_ASK_SOURCES else (-spread / 2, spread / 2)


def check_limit_fill(order: dict, bar: Bar, offsets: PriceOffsets = (0.0, 0.0)) -> float | None:
    price = order["requested_price"]
    bid, ask = offsets
    if order["direction"] == "long":
        if bar.open + ask <= price:
            return bar.open + ask
        if bar.low + ask <= price:
            return price
    else:
        if bar.open + bid >= price:
            return bar.open + bid
        if bar.high + bid >= price:
            return price
    return None


def exit_hits(order: dict, bar: Bar, offsets: PriceOffsets) -> tuple[bool, bool]:
    """この足が SL / TP の価格に届いたか (sl, tp)。決済価格は計算しない。"""
    sl, tp = order["stop_loss"], order["take_profit"]
    bid, ask = offsets
    if order["direction"] == "long":
        sl_hit = bar.low + bid <= sl or bar.open + bid <= sl
        tp_hit = tp is not None and bar.high + bid >= tp
    else:
        sl_hit = bar.high + ask >= sl or bar.open + ask >= sl
        tp_hit = tp is not None and bar.low + ask <= tp
    return sl_hit, tp_hit


def check_exit(order: dict, bar: Bar, offsets: PriceOffsets, *,
               entry_same_bar: bool = False) -> tuple[str, float] | None:
    sl, tp = order["stop_loss"], order["take_profit"]
    long = order["direction"] == "long"
    bid, ask = offsets
    sl_hit, tp_hit = exit_hits(order, bar, offsets)
    if sl_hit:
        # 始値が SL を越えたときだけ決済側の始値で滑る。
        return ("sl", min(bar.open + bid, sl) if long else max(bar.open + ask, sl))
    if tp_hit and not entry_same_bar:
        return ("tp", tp)
    return None


@dataclass(frozen=True, slots=True)
class LimitEntrySelection:
    fill_bar: object | None
    entry_price: float | None
    range_end: datetime
    indeterminate: bool = False
    insufficient_reason: str | None = None
    gap_bars: int = 0
    gap_longest: int = 0


@dataclass(frozen=True, slots=True)
class ShadowResolution:
    state: str
    result_code: str
    entry_price: float | None
    entry_at: datetime | None
    exit_price: float | None
    exit_at: datetime | None
    range_end: datetime
    pnl_pips: float | None = None
    insufficient_reason: str | None = None
    gap_bars: int = 0
    gap_longest: int = 0


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return dt.astimezone(timezone.utc)


def _as_bar(row) -> Bar:
    if isinstance(row, Bar):
        return row
    return Bar("econ", "1m", row.bar_time, row.open, row.high, row.low,
               row.close, row.volume or 0.0)


def _is_marker(row) -> bool:
    return (not isinstance(row, Bar)
            and row.quality == ohlcv_slices.QUALITY_OUTAGE)


class _Gaps:
    """開場中の欠けの本数と最長連続を集計する。"""

    def __init__(self, bars=0, longest=0):
        self.bars, self.longest, self.pending = bars, longest, 0

    def visit(self, row):
        if _is_marker(row):
            reason = getattr(row, "gap_reason", None)
            if reason == "missing":
                self.pending += 1
                return None
            return {"conflict": signal_shadow.INSUFFICIENT_CONFLICT,
                    "invalid": signal_shadow.INSUFFICIENT_INVALID}.get(
                        reason, signal_shadow.INSUFFICIENT_UNKNOWN_GAP)
        self.bars += self.pending
        self.longest = max(self.longest, self.pending)
        self.pending = 0
        return None

    def end_reason(self):
        return signal_shadow.INSUFFICIENT_DEADLINE_GAP if self.pending else None


def day_close_deadline(origin: datetime, before: timedelta) -> datetime:
    """起点の次の区切りから、銘柄の精算の時刻の分を引いた期限。"""
    return market_hours.next_rollover(origin) - before


def _range_rows(rows, start: datetime, end: datetime) -> list:
    """区間 [start,end) の開場 minute が 1 行ずつ揃っていることを確かめ、区間内の行を返す。

    正規化結果 (`range_start` / `range_end` を持つもの) は区間が要求を覆うことも
    確かめる。読み戻した行の列などの素の列も同じ網羅を要求する。
    """
    if hasattr(rows, "range_start") or hasattr(rows, "range_end"):
        if rows.range_start is None or rows.range_end is None:
            raise ValueError("normalized bars must include range_start and range_end")
        if _utc(rows.range_start) > start or _utc(rows.range_end) < end:
            raise ValueError("normalized range does not cover requested interval")
    raw = rows.rows if hasattr(rows, "rows") else rows
    if start >= end:
        return []
    selected = [row for row in raw if start <= _utc(
        row.ts if isinstance(row, Bar) else row.bar_time) < end]
    stamps = [_utc(row.ts if isinstance(row, Bar) else row.bar_time)
              for row in selected]
    present = set(stamps)
    if len(present) != len(stamps):
        duplicate = next(at for at in stamps if stamps.count(at) > 1)
        raise ValueError(f"duplicate minute {duplicate.isoformat()}")
    missing = next((minute for minute in ohlcv_slices.open_minutes(start, end)
                    if minute not in present), None)
    if missing is not None:
        raise ValueError(f"missing open minute {missing.isoformat()}")
    return selected


def select_limit_entry(rows: Sequence, *, t0: datetime, requested_price: float,
                       direction: str, spread: float, before: timedelta) -> LimitEntrySelection:
    """[t0,t0+4h) の開場 minute を順に見て、最初の約定か marker を返す。

    入力は約定 (または marker) の足までの開場 minute を 1 行ずつ全部持つこと。約定も
    marker も無ければ [t0,t0+4h) 全体を要求する。欠け・重複は `ValueError`。
    """
    t0 = _utc(t0)
    if direction not in ("long", "short"):
        raise ValueError(f"unknown direction: {direction!r}")
    expiry = t0 + timedelta(hours=4)
    if hasattr(rows, "range_start") or hasattr(rows, "range_end"):
        if rows.range_start is None or rows.range_end is None:
            raise ValueError("normalized bars must include range_start and range_end")
        if _utc(rows.range_start) > t0:
            raise ValueError("normalized range does not cover requested interval")
        covered_until = _utc(rows.range_end)
    else:
        covered_until = None
    raw = rows.rows if hasattr(rows, "rows") else rows
    by_minute: dict[datetime, object] = {}
    for row in raw:
        at = _utc(row.ts if isinstance(row, Bar) else row.bar_time)
        if not t0 <= at < expiry:
            continue
        if at in by_minute:
            raise ValueError(f"duplicate minute {at.isoformat()}")
        by_minute[at] = row
    order = {"direction": direction, "requested_price": requested_price}
    gaps = _Gaps()
    for at in ohlcv_slices.open_minutes(t0, expiry):
        if covered_until is not None and at >= covered_until:
            raise ValueError("normalized range does not cover requested interval")
        row = by_minute.get(at)
        if row is None:
            raise ValueError(f"missing open minute {at.isoformat()}")
        reason = gaps.visit(row)
        if reason:
            return LimitEntrySelection(None, None, expiry, True, reason, gaps.bars, gaps.longest)
        if _is_marker(row):
            continue
        price = check_limit_fill(order, _as_bar(row), price_offsets(getattr(row, "source", ""), spread))
        if price is not None:
            deadline = day_close_deadline(at, before)
            bar_end = at + timedelta(minutes=1)
            return LimitEntrySelection(row, price,
                                       bar_end if bar_end > deadline else deadline,
                                       gap_bars=gaps.bars, gap_longest=gaps.longest)
    reason = gaps.end_reason()
    return LimitEntrySelection(None, None, expiry, bool(reason), reason, gaps.bars, gaps.longest)


def _result(result_code: str, *, direction: str, entry_price: float | None,
            entry_at: datetime | None, exit_price: float | None,
            exit_at: datetime | None, range_end: datetime,
            pip_size: float, insufficient_reason: str | None = None,
            gap_bars: int = 0, gap_longest: int = 0) -> ShadowResolution:
    pnl = None
    if exit_price is not None and entry_price is not None:
        pnl = signal_shadow.pnl_pips(direction, entry=entry_price,
                                      exit_price=exit_price, pip_size=pip_size)
    state = (signal_shadow.STATE_EXPIRED if result_code == signal_shadow.RESULT_NO_FILL
             else signal_shadow.STATE_RESOLVED)
    return ShadowResolution(state, result_code, entry_price, entry_at,
                            exit_price, exit_at, range_end, pnl, insufficient_reason, gap_bars, gap_longest)


def _insufficient(direction: str, pip_size: float, range_end: datetime, *,
                  entry_price: float | None = None,
                  entry_at: datetime | None = None, reason: str = signal_shadow.INSUFFICIENT_UNKNOWN_GAP,
                  gap_bars: int = 0, gap_longest: int = 0) -> ShadowResolution:
    return _result(signal_shadow.RESULT_DATA_INSUFFICIENT, direction=direction,
                   entry_price=entry_price, entry_at=entry_at, exit_price=None,
                   exit_at=None, range_end=range_end, pip_size=pip_size,
                   insufficient_reason=reason, gap_bars=gap_bars, gap_longest=gap_longest)


def resolve_shadow(rows: Sequence, *, direction: str, kind: str,
                   requested_price: float | None, stop_loss: float,
                   take_profit: float | None, spread: float, t0: datetime,
                   pip_size: float, before: timedelta,
                   stored_entry: tuple[float, datetime] | None = None
                   ) -> ShadowResolution:
    """前段 (`select_limit_entry`) は [t0,t0+4h)、解決は [t0,区間終端) の正規化結果を渡す。

    limit の区間終端が t0+4h より前 (約定後の day close が早い) なら、解決の入力は
    [t0,区間終端) だけでよい。
    """
    t0 = signal_shadow.observation_start(_utc(t0))
    if kind not in ("market", "limit"):
        raise ValueError(f"unknown entry kind: {kind!r}")
    if direction not in ("long", "short"):
        raise ValueError(f"unknown direction: {direction!r}")
    if (not isinstance(pip_size, (int, float)) or not math.isfinite(pip_size)
            or pip_size <= 0):
        raise ValueError("pip_size must be finite and > 0")
    if kind == "limit" and requested_price is None:
        raise ValueError("limit entry requires requested_price")
    unrecoverable = bool(getattr(rows, "unrecoverable", False))
    if unrecoverable:
        end = (max(day_close_deadline(stored_entry[1], before), stored_entry[1] + timedelta(minutes=1))
               if stored_entry is not None else
               day_close_deadline(t0, before) if kind == "market" else t0 + timedelta(hours=4))
        return _insufficient(direction, pip_size, end,
                             entry_price=None if stored_entry is None else stored_entry[0],
                             entry_at=None if stored_entry is None else stored_entry[1],
                             reason=signal_shadow.INSUFFICIENT_NOT_RETAINED)
    times = lambda row: _utc(row.ts if isinstance(row, Bar) else row.bar_time)
    gaps = _Gaps()
    entry_row = None
    entry_price = None
    if stored_entry is not None:
        entry_price, entry_at = stored_entry
        entry_at = _utc(entry_at)
        deadline = max(day_close_deadline(entry_at, before), entry_at + timedelta(minutes=1))
    elif kind == "limit":
        selection = select_limit_entry(rows, t0=t0, requested_price=requested_price,
                                       direction=direction, spread=spread, before=before)
        gaps = _Gaps(selection.gap_bars, selection.gap_longest)
        if selection.indeterminate:
            return _insufficient(direction, pip_size, selection.range_end,
                                 reason=selection.insufficient_reason,
                                 gap_bars=gaps.bars, gap_longest=gaps.longest)
        if selection.fill_bar is None:
            return _result(signal_shadow.RESULT_NO_FILL, direction=direction,
                           entry_price=None, entry_at=None, exit_price=None, exit_at=None,
                           range_end=selection.range_end, pip_size=pip_size,
                           gap_bars=gaps.bars, gap_longest=gaps.longest)
        entry_row, entry_price = selection.fill_bar, selection.entry_price
        entry_at = times(entry_row)
        deadline = selection.range_end
    else:
        entry_at = None
        deadline = day_close_deadline(t0, before)
    ordered = sorted(_range_rows(rows, t0, deadline), key=times)
    if stored_entry is not None and not any(times(row) == entry_at for row in ordered):
        return _insufficient(direction, pip_size, deadline, entry_price=entry_price,
                             entry_at=entry_at)
    order = {"direction": direction, "requested_price": requested_price,
             "stop_loss": stop_loss, "take_profit": take_profit}
    last = None
    for row in ordered:
        at = times(row)
        if at + timedelta(minutes=1) > deadline:
            continue
        if entry_at is not None and at < entry_at:
            continue
        # 指値の入り以前は選択時に集計済み。
        if kind == "limit" and stored_entry is None and at == entry_at:
            reason = None
        else:
            reason = gaps.visit(row)
        if reason:
            return _insufficient(direction, pip_size, deadline,
                                 entry_price=entry_price, entry_at=entry_at,
                                 reason=reason, gap_bars=gaps.bars, gap_longest=gaps.longest)
        if _is_marker(row):
            continue
        if entry_at is None:
            entry_row, entry_at = row, at
            bid, ask = price_offsets(getattr(row, "source", ""), spread)
            entry_price = _as_bar(row).open + (ask if direction == "long" else bid)
        last = row
        hit = check_exit(order, _as_bar(row), price_offsets(getattr(row, "source", ""), spread),
                         entry_same_bar=(at == entry_at and kind == "limit"))
        if hit is not None:
            code, price = hit
            return _result(code, direction=direction, entry_price=entry_price,
                           entry_at=entry_at, exit_price=price,
                           exit_at=at + timedelta(minutes=1), range_end=deadline,
                           pip_size=pip_size, gap_bars=gaps.bars, gap_longest=gaps.longest)
    if gaps.end_reason():
        return _insufficient(direction, pip_size, deadline, entry_price=entry_price,
                             entry_at=entry_at, reason=gaps.end_reason(),
                             gap_bars=gaps.bars, gap_longest=gaps.longest)
    if last is None:
        if stored_entry is not None:
            return _insufficient(direction, pip_size, deadline, entry_price=entry_price,
                                 entry_at=entry_at, gap_bars=gaps.bars, gap_longest=gaps.longest)
        return _result(signal_shadow.RESULT_NO_FILL, direction=direction, entry_price=None,
                       entry_at=None, exit_price=None, exit_at=None, range_end=deadline,
                       pip_size=pip_size, gap_bars=gaps.bars, gap_longest=gaps.longest)
    close = _as_bar(last).close
    bid, ask = price_offsets(getattr(last, "source", ""), spread)
    close_price = close + (bid if direction == "long" else ask)
    return _result(signal_shadow.RESULT_DAY_CLOSE, direction=direction,
                   entry_price=entry_price, entry_at=entry_at, exit_price=close_price,
                   exit_at=times(last) + timedelta(minutes=1), range_end=deadline,
                   pip_size=pip_size, gap_bars=gaps.bars, gap_longest=gaps.longest)
