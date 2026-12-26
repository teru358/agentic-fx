import json
from datetime import timedelta

import pytest

from agentic_fx.core.background_fetch import FetchOutcome
from agentic_fx.datafeed.econ_calendar import CalendarFetch
from agentic_fx.datafeed.econ_fetch import FetchCancelled
from agentic_fx.datafeed.guarded_fetch import GuardedFetchError
from agentic_fx.store import fetch_attempts
from tests.datafeed.test_econ_calendar_sets import NOW, T1, make


def outcome(*, error=None, started=NOW, finished=NOW, start_mono=10., finish_mono=10.):
    event = dict(ts=T1, country="USD", name="CPI", importance=3,
                 forecast=None, previous=None)
    return FetchOutcome(CalendarFetch([event], 0), error, started, finished,
                        start_mono, finish_mono)


def state(cal):
    row = cal.conn.execute("SELECT value FROM alert_state WHERE key=?",
                           (fetch_attempts.ECON_KEY,)).fetchone()
    return None if row is None else json.loads(row[0])


def test_success_uses_the_time_fetch_finished_and_preserves_start(tmp_path):
    cal, clock = make(tmp_path)
    clock.at += timedelta(minutes=5)
    cal._monotonic = lambda: 310.
    fetch_attempts.record_attempt(cal.conn, fetch_attempts.ECON_KEY, NOW)
    assert cal.apply(outcome(finished=NOW + timedelta(minutes=1), finish_mono=70.)) == 1
    assert state(cal)["attempted_at"] == NOW.isoformat()
    assert state(cal)["last_success_at"] == (NOW + timedelta(minutes=1)).isoformat()
    assert len(cal.upcoming()) == 0
    assert cal.conn.execute("SELECT COUNT(*) FROM econ_events").fetchone()[0] == 1
    assert cal.last_pass.sync.created


@pytest.mark.parametrize("finished,finish_mono,received,mono", [
    (NOW, 10., NOW + timedelta(minutes=10, microseconds=1), 610.000001),
    (NOW, 10., NOW + timedelta(minutes=1), 611.),
    (NOW - timedelta(seconds=30), 20., NOW - timedelta(seconds=29), 21.),
    (NOW + timedelta(seconds=10), 20., NOW - timedelta(seconds=30), 21.),
])
def test_old_or_clock_reversed_results_are_failures_without_saving(
        tmp_path, finished, finish_mono, received, mono):
    cal, clock = make(tmp_path)
    clock.at = received
    cal._monotonic = lambda: mono
    assert cal.apply(outcome(finished=finished, finish_mono=finish_mono)) == 0
    assert cal.conn.execute("SELECT COUNT(*) FROM econ_events").fetchone()[0] == 0
    assert state(cal)["last_outcome"] == "failure"
    assert fetch_attempts.econ_interval(cal.conn, received) == timedelta(hours=6)


@pytest.mark.parametrize("step", [timedelta(milliseconds=2), timedelta(seconds=4)])
def test_a_small_clock_adjustment_does_not_discard_the_calendar(tmp_path, step):
    cal, clock = make(tmp_path)
    clock.at = NOW + timedelta(seconds=20) - step
    cal._monotonic = lambda: 30.
    assert cal.apply(outcome(finished=NOW + timedelta(seconds=20), finish_mono=30.)) == 1
    assert state(cal)["last_success_at"] == clock.at.isoformat()
    assert fetch_attempts.freshness(cal.conn, fetch_attempts.ECON_KEY, clock.at) == "fresh"


def test_a_result_exactly_ten_minutes_old_is_saved(tmp_path):
    cal, clock = make(tmp_path)
    clock.at += timedelta(minutes=10)
    cal._monotonic = lambda: 610.
    assert cal.apply(outcome()) == 1


def test_typed_failure_persists_retry_after_without_http_exception(tmp_path):
    cal, _ = make(tmp_path)
    fetch_attempts.record_attempt(cal.conn, fetch_attempts.ECON_KEY, NOW)
    error = GuardedFetchError("fetch_failed", "HTTP 429", retry_after=32400)
    assert cal.apply(outcome(error=error)) == 0
    assert state(cal)["retry_after_sec"] == 32400
    assert state(cal)["last_outcome"] == "failure"
    anchor = fetch_attempts.due_anchor(cal.conn, fetch_attempts.ECON_KEY,
                                       now=NOW, interval=timedelta(hours=6))
    assert anchor + timedelta(hours=6) == NOW + timedelta(hours=9)


def test_cancelled_fetch_does_not_write_anything(tmp_path):
    cal, _ = make(tmp_path)
    fetch_attempts.record_attempt(cal.conn, fetch_attempts.ECON_KEY, NOW)
    before = state(cal)
    assert cal.apply(outcome(error=FetchCancelled())) == 0
    assert state(cal) == before
    assert cal.activity.tail(10) == []
