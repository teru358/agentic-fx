from datetime import datetime, timedelta, timezone
from threading import Event, Thread
from types import SimpleNamespace

NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)


def test_a_blocked_fetch_runs_once_and_returns_one_timed_result():
    from agentic_fx.core.background_fetch import BackgroundFetch

    entered, release = Event(), Event()
    calls = []
    wall, mono = [NOW], [10.0]

    def work():
        calls.append(1)
        entered.set()
        release.wait()
        return "calendar"

    fetch = BackgroundFetch("econ", work, monotonic=lambda: mono[0],
                            clock=SimpleNamespace(now=lambda: wall[0]))
    try:
        fetch.start()
        assert entered.wait(1)
        assert fetch.running and fetch.take() is None
        fetch.start()
        wall[0], mono[0] = NOW + timedelta(seconds=5), 15.0
        release.set()
        fetch.join(1)
        assert not fetch.running
        fetch.start()
        result = fetch.take()
        assert calls == [1]
        assert result.value == "calendar" and result.error is None
        assert (result.started_at, result.finished_at) == (NOW, wall[0])
        assert (result.started_mono, result.finished_mono) == (10.0, 15.0)
        assert fetch.take() is None
        fetch.start()
        fetch.join(1)
        assert calls == [1, 1]
    finally:
        release.set()
        fetch.join(1)


def test_worker_exceptions_are_delivered_as_results():
    from agentic_fx.core.background_fetch import BackgroundFetch

    error = RuntimeError("unavailable")

    def work():
        raise error

    fetch = BackgroundFetch("news", work, monotonic=lambda: 1.0,
                            clock=SimpleNamespace(now=lambda: NOW))
    fetch.start()
    fetch.join(1)
    result = fetch.take()
    assert result.value is None and result.error is error
    assert fetch.take() is None


def test_thread_start_failure_is_delivered_without_raising(monkeypatch):
    from agentic_fx.core.background_fetch import BackgroundFetch

    def broken(self):
        raise RuntimeError("no threads")

    monkeypatch.setattr(Thread, "start", broken)
    fetch = BackgroundFetch("news", lambda: None, monotonic=lambda: 1.0,
                            clock=SimpleNamespace(now=lambda: NOW))
    fetch.start()
    assert not fetch.running
    assert isinstance(fetch.take().error, RuntimeError)


def test_join_tells_whether_the_fetch_has_finished():
    from agentic_fx.core.background_fetch import BackgroundFetch

    release = Event()
    fetch = BackgroundFetch("news", lambda: release.wait())
    assert fetch.join(0) is True
    try:
        fetch.start()
        assert fetch.join(0.05) is False
    finally:
        release.set()
    assert fetch.join(1) is True
