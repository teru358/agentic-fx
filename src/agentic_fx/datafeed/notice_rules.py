"""状態遷移と導入時の補完が共有する開場時間の規則。"""
from datetime import datetime, timedelta

from agentic_fx.core import market_hours

READY_OPEN_TIME = timedelta(minutes=5)


def open_elapsed(start: str | None, now: datetime) -> timedelta | None:
    if not start:
        return None
    try:
        entered = datetime.fromisoformat(start)
        if entered.tzinfo is None:
            return None
        return market_hours.open_time_between(entered, now)
    except (TypeError, ValueError):
        return None


def stop_origin(state: str, entered: str | None, restricted_since: str | None) -> str | None:
    """停止の起点。旧い `restricted` の行の `entered` は、前の別の停止の時刻を残している。"""
    return (restricted_since or entered) if state == "restricted" else (entered or restricted_since)


def stop_after_open_minutes(start: str | None, now: datetime, *, flat: bool) -> bool:
    elapsed = open_elapsed(start, now)
    return elapsed is not None and elapsed >= timedelta(minutes=30 if flat else 10)


def same_stop(ready_since: str | None, now: datetime) -> bool:
    elapsed = open_elapsed(ready_since, now)
    return elapsed is not None and elapsed <= READY_OPEN_TIME


def resumed_after_open_minutes(ready_since: str | None, now: datetime) -> bool:
    elapsed = open_elapsed(ready_since, now)
    return elapsed is not None and elapsed >= READY_OPEN_TIME
