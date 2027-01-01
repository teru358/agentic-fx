"""裏のニュース・経済指標の取得と、scheduler の tick・停止の関係。"""
from __future__ import annotations

import sqlite3
import threading
from unittest.mock import patch

import pytest

from agentic_fx.datafeed.econ_calendar import CalendarFetch
from agentic_fx.datafeed.econ_fetch import FetchCancelled
from agentic_fx.ops import news_freshness_notices
from agentic_fx.service import _busy_resources_after_join, _scheduler_tick_once, build_app
from agentic_fx.store import fetch_attempts, news_sources
from agentic_fx.store.instance_lock import InstanceAlreadyRunning, acquire_instance_lock
from tests.test_service_app import (
    NOW, FakeRunner, _no_real_network, _seam_app, _settle_startup)
from tests.test_service_econ_worker import _FakeMeasurer, _FakeWorker, _serve

WAIT = 30


def _add_source(app):
    news_sources.add(app.conn_core, name="slow", fetcher="feed",
                     url="https://example.invalid/slow", added_by="user",
                     now=NOW, enabled=True)


def _fetch_threads():
    return [t for t in threading.enumerate() if t.name.startswith("fetch-")]


def test_ticks_go_on_and_the_core_lock_is_free_while_a_news_source_does_not_answer(tmp_path):
    app = _settle_startup(_seam_app(tmp_path, FakeRunner([])))
    _add_source(app)
    entered, release = threading.Event(), threading.Event()

    def hang(*_a, **_kw):
        entered.set()
        release.wait(WAIT)
        return []

    try:
        with _no_real_network(), patch("agentic_fx.datafeed.fetchers.fetch_feed", hang):
            _scheduler_tick_once(app)
            assert entered.wait(WAIT)
            for _ in range(3):
                _scheduler_tick_once(app)
                taken = threading.Event()

                def take():
                    if app.core_lock.acquire(timeout=1):
                        taken.set()
                        app.core_lock.release()

                probe = threading.Thread(target=take)
                probe.start()
                probe.join(WAIT)
                assert taken.is_set()
            assert app.scheduler.on_news_cycle.running
    finally:
        release.set()
        for fetch in app.fetches:
            fetch.join(WAIT)
        app.close()


def test_build_app_hands_the_collector_the_stop_event_and_the_writers_turn(tmp_path):
    app = _seam_app(tmp_path, FakeRunner([]))
    try:
        assert app.collector._stop_event is app.stop_event
        assert app.collector._write_scope == app.writer_admission.deferred_write
        assert app.collector._record_freshness is news_freshness_notices.record
        assert app.fetches == (app.scheduler.on_news_cycle, app.scheduler.on_econ_cycle)
    finally:
        app.close()


def test_the_calendar_fetch_is_told_about_a_stop(tmp_path):
    app = _seam_app(tmp_path, FakeRunner([]))
    seen = []

    def fetch_calendar(*, timeout_sec, cancelled):
        seen.append(cancelled())
        app.stop_event.set()
        seen.append(cancelled())
        return CalendarFetch(events=[], dropped=0)

    try:
        with patch("agentic_fx.service.fetch_calendar", fetch_calendar):
            app.scheduler.on_econ_cycle.start()
            assert app.scheduler.on_econ_cycle.join(WAIT)
        assert seen == [False, True]
    finally:
        app.close()


@pytest.mark.parametrize("stuck", [("news",), ("econ",), ("news", "econ")])
def test_a_fetch_that_does_not_stop_keeps_the_rag_and_the_instance_lock(tmp_path, stuck):
    app = _seam_app(tmp_path, FakeRunner([]))
    stop_event = app.stop_event
    release = threading.Event()
    written = []
    closed = []
    original_write = app.activity.write

    def spy_write(category, kind, *args, **kwargs):
        written.append((kind, args))
        return original_write(category, kind, *args, **kwargs)

    def measure(stop):
        for kind in stuck:
            fetch = app.fetches[("news", "econ").index(kind)]
            fetch._work = lambda: release.wait(WAIT)
            fetch.start()
        stop_event.set()

    real_close = app.rag.close
    app.rag.close = lambda: closed.append("rag") or real_close()
    app.activity.write = spy_write
    app.econ_measurer = _FakeMeasurer(measure)
    app.econ_worker = _FakeWorker()
    app.scheduler.on_news_cycle = app.scheduler.on_econ_cycle = None
    try:
        with patch("agentic_fx.service._FETCH_JOIN_TIMEOUT_SEC", 0.3):
            assert _serve(tmp_path, app, stop_event) == 1
        assert closed == []
        with pytest.raises(InstanceAlreadyRunning):
            acquire_instance_lock(tmp_path / "data")
        assert [a for k, a in written if k == "service_stopped"][0][0].startswith(
            "shutdown_timeout")
        skipped = [a[0] for k, a in written if k == "close_skipped_resources"][0]
        assert "'rag'" in skipped and "'instance_lock'" in skipped
    finally:
        release.set()
        for t in _fetch_threads():
            t.join(WAIT)
        app.rag.close = real_close
        app.instance_lock.close()


def test_the_two_fetches_share_one_stop_budget(tmp_path):
    app = _seam_app(tmp_path, FakeRunner([]))
    stop_event = app.stop_event
    waits = []

    class Fetch:
        kind = "news"

        def join(self, timeout=None):
            waits.append(timeout)
            threading.Event().wait(0.2)
            return True

    app.fetches = (Fetch(), Fetch())
    app.econ_measurer = _FakeMeasurer(lambda stop: stop_event.set())
    app.econ_worker = _FakeWorker()
    app.scheduler.on_news_cycle = app.scheduler.on_econ_cycle = None
    assert _serve(tmp_path, app, stop_event) == 0
    assert waits[0] <= 45.0 and waits[1] <= waits[0] - 0.15


def test_busy_fetches_hold_only_the_rag_and_the_instance_lock():
    assert _busy_resources_after_join(False, False, fetch_still_busy=True) == frozenset(
        {"rag", "instance_lock"})


def test_a_build_that_fails_after_the_fetches_are_made_leaves_no_thread_or_lock(tmp_path):
    from tests.test_service_app import _build_app_settings, _init
    from tests.store.test_rag import FakeEmbedding
    from agentic_fx.core.contracts import FixedClock

    _init(tmp_path)
    before = _fetch_threads()
    with patch("agentic_fx.service.EconSliceWorker", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError, match="boom"):
            build_app(tmp_path,
                      settings=_build_app_settings(tmp_path / "config" / "settings.yaml"),
                      runner=FakeRunner([]), clock=FixedClock(NOW),
                      embedding_fn=FakeEmbedding())
    assert _fetch_threads() == before
    lock = acquire_instance_lock(tmp_path / "data")
    lock.close()


def _stop_with_a_received_calendar(tmp_path, monkeypatch, *, error=None):
    """取得が終わり、次の tick が受け取る前に停止する。"""
    app = _seam_app(tmp_path, FakeRunner([]))
    event = {"ts": NOW, "country": "US", "name": "CPI", "importance": 3,
             "forecast": None, "previous": None}

    def fetch_calendar(**_kwargs):
        if error is not None:
            raise error
        return CalendarFetch(events=[event], dropped=0)

    monkeypatch.setattr("agentic_fx.service.fetch_calendar", fetch_calendar)
    fetch_attempts.record_attempt(app.conn_core, fetch_attempts.ECON_KEY, NOW)

    def measure(stop):
        app.scheduler.on_econ_cycle.start()
        assert app.scheduler.on_econ_cycle.join(WAIT)
        stop.set()

    app.econ_measurer = _FakeMeasurer(measure)
    app.econ_worker = _FakeWorker()
    app.scheduler.on_news_cycle = None
    monkeypatch.setattr(app.scheduler, "tick", lambda now: [])
    code = _serve(tmp_path, app, app.stop_event)
    conn = sqlite3.connect(tmp_path / "data" / "agentic.db")
    try:
        names = [r[0] for r in conn.execute("SELECT name FROM econ_events")]
        return code, names, fetch_attempts.econ_interval(conn, NOW)
    finally:
        conn.close()


def test_a_calendar_fetched_just_before_a_stop_is_stored(tmp_path, monkeypatch):
    code, names, interval = _stop_with_a_received_calendar(tmp_path, monkeypatch)
    assert (code, names, interval) == (0, ["CPI"], fetch_attempts.ECON_REFRESH_INTERVAL)


def test_a_cancelled_calendar_fetch_stores_nothing_on_stop(tmp_path, monkeypatch):
    code, names, interval = _stop_with_a_received_calendar(
        tmp_path, monkeypatch, error=FetchCancelled())
    assert (code, names, interval) == (0, [], fetch_attempts.ECON_RETRY_INTERVAL)
