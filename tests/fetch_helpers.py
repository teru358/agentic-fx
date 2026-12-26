"""同期の取得と、カレンダーの通信を差し替えるための共通部品。"""
import time
from datetime import datetime, timezone
from types import SimpleNamespace

from agentic_fx.core.background_fetch import FetchOutcome


class SyncFetch:
    def __init__(self, work, *, clock=None):
        self.work = work
        self.clock = clock or SimpleNamespace(now=lambda: datetime.now(timezone.utc))
        self._outcome = None

    @property
    def running(self):
        return False

    def start(self):
        if self._outcome is not None:
            return
        started_at, started_mono = self.clock.now(), time.monotonic()
        value, error = None, None
        try:
            value = self.work()
        except BaseException as exc:
            error = exc
        self._outcome = FetchOutcome(value, error, started_at, self.clock.now(),
                                     started_mono, time.monotonic())

    def take(self):
        outcome, self._outcome = self._outcome, None
        return outcome

    def join(self, timeout=None):
        return True


def fetch_and_apply(cal):
    from agentic_fx.datafeed.econ_calendar import fetch_ff_calendar

    value, error = None, None
    try:
        value = fetch_ff_calendar(timeout_sec=cal.timeout_sec)
    except BaseException as exc:
        error = exc
    at, mono = cal.clock.now(), cal._monotonic()
    return cal.apply(FetchOutcome(value, error, at, at, mono, mono))
