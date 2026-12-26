"""経済指標カレンダーの通信と読み取り。DB には触らない。"""
from __future__ import annotations

from datetime import datetime
from typing import Callable

from agentic_fx.datafeed import guarded_fetch
from agentic_fx.datafeed.econ_calendar import CalendarFetch
from agentic_fx.datafeed.guarded_fetch import FetchCancelled, GuardedFetchError

__all__ = ['FetchCancelled', 'fetch_calendar']


def _event(row) -> dict:
    ts = datetime.fromisoformat(row['ts'])
    if ts.tzinfo is None:
        raise ValueError('naive datetime')
    return {**row, 'ts': ts}


def fetch_calendar(*, timeout_sec: float,
                   cancelled: Callable[[], bool] = lambda: False) -> CalendarFetch:
    """今週の予定を取る。失敗は `GuardedFetchError` (決まった語と待つ秒数)。"""
    result = guarded_fetch.fetch_calendar_rows(timeout_sec=timeout_sec, cancelled=cancelled)
    try:
        return CalendarFetch(events=[_event(row) for row in result['events']],
                             dropped=int(result['dropped']))
    except (KeyError, TypeError, ValueError):
        raise GuardedFetchError('fetch_failed', guarded_fetch.OTHER_REASON) from None
