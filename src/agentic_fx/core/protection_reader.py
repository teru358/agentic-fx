"""注文 1 件の「まだ判定していない足」を集め、純関数に当てた結果を返す。読むだけで書かない。

scheduler (決済・約定を実行する側) と executor (LLM の決済を通すか決める側) が同じものを使う。
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from agentic_fx.core import market_hours
from agentic_fx.core.contracts import Bar
from agentic_fx.core.late_bars import Difference
from agentic_fx.core.late_bars import late_differences as compare_late_bars
from agentic_fx.core.paper_fills import PriceOffsets
from agentic_fx.core.order_protection import Plan, plan_late, plan_open, plan_pending
from agentic_fx.core.time_cutover import FIXED_DAY_CLOSE_BEFORE
from agentic_fx.store import order_protection

# 1 注文が 1 回に読む足の上限。残りは水位を進めて次の回に続ける
BAR_LIMIT = 500
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

# (pair, 開始の下限 (含む), now, 上限) → now までに確定した足を古い順に
BarsFrom = Callable[[str, datetime, datetime, int], Sequence[Bar]]


@dataclass(frozen=True, slots=True)
class Look:
    """`more` は、上限を超えて残った足があること。`progress` は水位を進めるときに書く列。"""

    plan: Plan
    more: bool
    applied_through: datetime | None
    deadline: datetime | None
    progress: dict
    late_unread: bool = False    # 後着足を読めなかった (届いている足だけの判定)


def _floor(at: datetime, width: timedelta) -> datetime:
    return at - (at - _EPOCH) % width


def _ceil(at: datetime, width: timedelta) -> datetime:
    floor = _floor(at, width)
    return floor if floor == at else floor + width


def _utc(text: str) -> datetime:
    at = datetime.fromisoformat(text)
    if at.tzinfo is None:
        raise ValueError("order times must be timezone-aware")
    return at.astimezone(timezone.utc)


class ProtectionReader:
    def __init__(self, *, conn: sqlite3.Connection, bars_from_fn: BarsFrom,
                 offsets_fn: Callable[[Bar], PriceOffsets], width: timedelta,
                 before_fn: Callable[[str], timedelta],
                 deadline_fn: Callable[[datetime, datetime, timedelta], datetime],
                 late_fn: Callable[[str], Sequence[Bar]] | None = None) -> None:
        """`before_fn(pair)` は銘柄の精算の時刻 (区切りの何分前か)。
        `deadline_fn(約定の有効時刻, now, before)` は day の建玉を閉じる期限。`late_fn(pair)` は、
        まだ消費していない後着足 (無い構成では None)。"""
        self._conn = conn
        self._bars_from = bars_from_fn
        self._offsets = offsets_fn
        self._before = before_fn
        self._deadline = deadline_fn
        self._late = late_fn
        self.width = width

    def market_fill(self, now: datetime) -> dict:
        """成行の約定の記録。約定を途中に含む足は、TP だけでは決済しない。"""
        bar = _floor(now, self.width)
        return {"filled_effective_at": now, "fill_bar_time": None if bar == now else bar}

    def limit_fill(self, bar: Bar) -> dict:
        return {"filled_effective_at": bar.ts + self.width, "fill_bar_time": bar.ts}

    def held(self, row: dict, now: datetime) -> Look:
        """保有中の注文。記録の無い成行は約定時刻から導き、記録の無い指値は約定の処理の後に
        始まる足から見る (約定した足は分からない)。"""
        mark = order_protection.get(self._conn, row["id"]) or {}
        fill_bar, first, deadline = self._held_times(row, mark, now, self._before(row["pair"]))
        applied = mark.get("applied_through")
        late: Sequence[Bar] = ()
        late_unread = False
        if self._late is not None:
            try:
                late = self._late(row["pair"])
            except Exception:  # noqa: BLE001 — 読めない間も、届いている足による保護は続ける
                late_unread = True
        if late and applied is not None:
            close = plan_late(row, late, width=self.width,
                              offsets_fn=self._offsets, first=first,
                              applied_through=applied, deadline=deadline,
                              fill_bar_time=fill_bar)
            if close is not None:
                return Look(Plan(close, None), False, applied, deadline, {})
        # 約定より前の水位は、約定待ちの間に進めたもの
        start = first if applied is None or applied < first else applied + self.width
        bars, more = self._bars(row["pair"], start, now)
        plan = plan_open(row, bars, width=self.width, offsets_fn=self._offsets,
                         deadline=deadline, fill_bar_time=fill_bar, after=start - self.width)
        progress = self._progress(plan)
        if plan.missing_bars:
            progress["missing_bars"] = (mark.get("missing_bars") or 0) + plan.missing_bars
            progress["missing_from"] = mark.get("missing_from") or plan.missing_from
        return Look(plan, more, plan.applied_through or applied, deadline, progress, late_unread)

    def late_differences(self, row: dict, now: datetime) -> list[Difference]:
        """この注文の確定した処理と、未消費の後着足との食い違い。"""
        bars = self._late(row["pair"]) if self._late is not None else ()
        if not bars:
            return []
        mark = order_protection.get(self._conn, row["id"]) or {}
        try:
            # 決済を始めた注文の期限は、その時の保存が正しい。保存の無い決済済みの注文は、
            # 時刻が固定だった間のもの
            settled = row["status"] in ("closed", "closing", "close_unknown")
            before = FIXED_DAY_CLOSE_BEFORE if settled else self._before(row["pair"])
            fill_bar, first, deadline = self._held_times(row, mark, now, before)
            if row["horizon"] == "day" and mark.get("deadline_at") is not None:
                deadline = mark["deadline_at"]
        except (TypeError, ValueError, OverflowError):
            fill_bar = first = deadline = None    # 時刻を読めない注文は、比べずに不明とする
        return compare_late_bars(row, bars, width=self.width, offsets_fn=self._offsets,
                                 first=first, deadline=deadline, fill_bar_time=fill_bar,
                                 mark=mark)

    def _held_times(self, row: dict, mark: dict, now: datetime, before: timedelta
                    ) -> tuple[datetime | None, datetime, datetime | None]:
        """(約定した足、最初に判定する足、日次決済の期限)。"""
        effective = mark.get("filled_effective_at")
        fill_bar = mark.get("fill_bar_time")
        if effective is None:
            effective = _utc(row["filled_at"] or row["created_at"])
            if row["entry_type"] == "market":
                fill_bar = self.market_fill(effective)["fill_bar_time"]
        first = fill_bar if fill_bar is not None else _ceil(effective, self.width)
        deadline = None
        if row["horizon"] == "day":
            # 日境界で終わる足で約定しても当日の期限にするため、境界は足の開始から引く。
            # 期限の後に約定した建玉を、約定より前の価格で決済しない。
            opened = fill_bar if fill_bar is not None else effective
            deadline = max(self._deadline(opened, now, before), effective)
        return fill_bar, first, deadline

    def pending(self, row: dict, now: datetime, *, expires_at: datetime | None,
                may_fill: Callable[[Bar, float], bool]) -> Look:
        """約定待ちの指値。発注の後に始まる足から見る。"""
        mark = order_protection.get(self._conn, row["id"]) or {}
        applied = mark.get("applied_through")
        start = (_ceil(_utc(row["created_at"]), self.width) if applied is None
                 else applied + self.width)
        bars, more = self._bars(row["pair"], start, now)
        plan = plan_pending(row, bars, width=self.width, offsets_fn=self._offsets,
                            expires_at=expires_at, may_fill=may_fill,
                            after=start - self.width)
        return Look(plan, more, plan.applied_through or applied, None, self._progress(plan))

    def covers(self, look: Look, until: datetime) -> bool:
        """`until` までに終わる足を全部見たか。"""
        if look.more or look.applied_through is None:
            return False
        following = market_hours.next_expected_trading_time(look.applied_through, self.width)
        return following + self.width > until

    def _bars(self, pair: str, start: datetime, now: datetime) -> tuple[list[Bar], bool]:
        bars = list(self._bars_from(pair, start, now, BAR_LIMIT + 1))
        return bars[:BAR_LIMIT], len(bars) > BAR_LIMIT

    @staticmethod
    def _progress(plan: Plan) -> dict:
        return {} if plan.applied_through is None else {"applied_through": plan.applied_through}
