from datetime import datetime, timedelta, timezone

from agentic_fx.core.failure_backoff import FailureBackoff


def test_failure_reporting_doubles_intervals_caps_and_resets():
    limiter = FailureBackoff()
    start = datetime(2026, 11, 18, tzinfo=timezone.utc)
    emitted = [minute for minute in range(245)
               if limiter.due("order:1", start + timedelta(minutes=minute))]
    assert emitted == [0, 1, 3, 7, 15, 31, 63, 123, 183, 243]
    assert limiter.due("order:2", start + timedelta(minutes=244))
    limiter.recovered("order:1")
    assert limiter.due("order:1", start + timedelta(minutes=244))
