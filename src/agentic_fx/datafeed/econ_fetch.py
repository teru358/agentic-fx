"""経済指標カレンダーの通信と読み取り。DB には触らない。"""
from __future__ import annotations

from typing import Callable

from agentic_fx.datafeed.econ_calendar import CalendarFetch, fetch_ff_calendar


class FetchCancelled(Exception):
    """停止の指示で取得をやめた。失敗としては数えない。"""


def fetch_calendar(*, timeout_sec: float,
                   cancelled: Callable[[], bool] = lambda: False) -> CalendarFetch:
    """今週の予定を取る。失敗は `GuardedFetchError` (決まった語と待つ秒数)。"""
    if cancelled():
        raise FetchCancelled()
    return fetch_ff_calendar(timeout_sec=timeout_sec)
