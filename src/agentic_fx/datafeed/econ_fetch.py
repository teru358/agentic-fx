"""経済指標カレンダーの通信と読み取り。DB には触らない。"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Callable

from agentic_fx.datafeed import guarded_fetch
from agentic_fx.datafeed.econ_calendar import CalendarFetch
from agentic_fx.datafeed.guarded_fetch import FetchCancelled, GuardedFetchError

_log = logging.getLogger("agentic_fx.econ")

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
        fetched = CalendarFetch(events=[_event(row) for row in result['events']],
                                dropped=int(result['dropped']))
        unknown = sum(event['importance'] == 0 for event in fetched.events)
    except (KeyError, TypeError, ValueError):
        raise GuardedFetchError('fetch_failed', guarded_fetch.OTHER_REASON) from None
    # 子の警告は届かない。重要度の書き方が変わると重要な予定を見落とすので、ここで出す
    if unknown or fetched.dropped:
        _log.warning("econ calendar: %d event(s) with unknown impact, %d dropped",
                     unknown, fetched.dropped)
    return fetched
