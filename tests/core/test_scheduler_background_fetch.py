from datetime import timedelta
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from agentic_fx.core.background_fetch import BackgroundFetch
from tests.core.test_scheduler import Env, WED
from tests.core.test_scheduler_protection import World, T, M


@pytest.mark.parametrize("kind", ["news", "econ"])
def test_ticks_and_core_lock_progress_while_fetch_is_blocked(tmp_path, kind):
    env = Env(tmp_path)
    entered, release = Event(), Event()
    calls = []

    def work():
        calls.append(1)
        entered.set()
        release.wait()

    fetch = BackgroundFetch(kind, work, clock=env.executor.clock)
    setattr(env.sched, f"on_{kind}_cycle", fetch)
    try:
        for i in range(3):
            with env.lock:
                env.sched.tick(WED + timedelta(seconds=i))
            acquired = Event()

            def acquire():
                with env.lock:
                    acquired.set()

            probe = Thread(target=acquire)
            probe.start()
            probe.join(1)
            assert acquired.is_set()
        assert entered.wait(1) and fetch.running
        assert calls == [1]
    finally:
        release.set()
        fetch.join(1)


@pytest.mark.parametrize("signal", [False, True])
@pytest.mark.parametrize("fail", [False, True])
def test_same_decision_starts_after_econ_result_is_applied(tmp_path, signal, fail):
    env = Env(tmp_path)
    release, entered = Event(), Event()
    applied = []
    if signal:
        env.conn.execute("DELETE FROM ohlcv_cache WHERE interval='1h'")
        env.conn.commit()
        env.sched.signal_due_fn = lambda now: True
    before = dict(env.sched._cron_watermarks)

    def work():
        entered.set()
        release.wait()
        if fail:
            raise RuntimeError("unavailable")
        return "calendar"

    fetch = BackgroundFetch("econ", work, clock=env.executor.clock)
    env.sched.on_econ_cycle = fetch
    env.sched.on_econ_result = lambda result: applied.append(result)
    try:
        env.sched.tick(WED)
        assert entered.wait(1)
        env.sched.tick(WED + timedelta(seconds=1))
        assert env.trade_calls == 0
        assert env.sched._cron_watermarks == before
        release.set()
        fetch.join(1)
        env.sched.tick(WED + timedelta(seconds=2))
        assert len(applied) == 1
        assert (applied[0].error is not None) == fail
        assert env.trade_calls == 1
        assert env.trade_reasons == ["signal" if signal else "cron"]
    finally:
        release.set()
        fetch.join(1)


def test_econ_wait_expires_after_two_minutes_of_monotonic_time(tmp_path):
    env = Env(tmp_path)
    release = Event()
    mono = [100.]
    fetch = BackgroundFetch("econ", lambda: release.wait(), clock=env.executor.clock,
                            monotonic=lambda: mono[0])
    env.sched.on_econ_cycle = fetch
    env.sched._monotonic = lambda: mono[0]
    try:
        env.sched.tick(WED)
        mono[0] = 219.999
        env.sched.tick(WED + timedelta(seconds=1))
        assert env.trade_calls == 0
        mono[0] = 220.
        env.sched.tick(WED + timedelta(seconds=2))
        assert env.trade_calls == 1 and fetch.running
    finally:
        release.set()
        fetch.join(1)


def test_protection_and_limit_fills_continue_during_econ_fetch(tmp_path):
    w = World(tmp_path)
    held = w.held(sl=148.0)
    pending = w.place_limit()
    release = Event()
    fetch = BackgroundFetch("econ", lambda: release.wait(), clock=w.executor.clock)
    w.sched.on_econ_cycle = fetch
    try:
        w.add(T, 148.3)
        w.tick(T + M)
        assert w.trade_calls == 0
        w.add(T + M, 148.1, low=147.9)
        w.tick(T + 2 * M)
        assert w.row(held)["close_reason"] == "sl"
        assert w.row(pending)["status"] == "open"
        assert w.trade_calls == 0 and fetch.running
    finally:
        release.set()
        fetch.join(1)


def test_news_can_stay_blocked_while_econ_is_saved(tmp_path):
    from agentic_fx.datafeed.econ_calendar import CalendarFetch, EconCalendar

    env = Env(tmp_path)
    release, econ_done = Event(), Event()
    mono, wall = [100.], [WED]
    clock = SimpleNamespace(now=lambda: wall[0])
    cal = EconCalendar(env.conn, env.sched.activity, clock, timeout_sec=1,
                       monotonic=lambda: mono[0])
    event = dict(ts=WED + timedelta(hours=1), country="USD", name="CPI",
                 importance=3, forecast=None, previous=None)

    def econ_work():
        econ_done.set()
        return CalendarFetch([event], 0)

    news = BackgroundFetch("news", lambda: release.wait(), clock=clock)
    econ = BackgroundFetch("econ", econ_work, clock=clock, monotonic=lambda: mono[0])
    env.sched.on_news_cycle, env.sched.on_econ_cycle = news, econ
    env.sched.on_econ_result = cal.apply
    try:
        env.sched.tick(WED)
        assert econ_done.wait(1)
        econ.join(1)
        env.sched.tick(WED + timedelta(seconds=1))
        assert env.conn.execute("SELECT name FROM econ_events").fetchone()[0] == "CPI"
        assert news.running and env.trade_calls == 1
    finally:
        release.set()
        news.join(1)
        econ.join(1)


def test_next_fetch_is_timed_from_start_after_delayed_receipt(tmp_path):
    env = Env(tmp_path)
    release = Event()
    calls = []

    def work():
        calls.append(1)
        release.wait()

    fetch = BackgroundFetch("news", work, clock=env.executor.clock)
    env.sched.on_news_cycle = fetch
    try:
        env.sched.tick(WED)
        release.set()
        fetch.join(1)
        env.sched.tick(WED + timedelta(minutes=20))
        assert env.sched._last_news == WED
        env.sched.tick(WED + timedelta(minutes=30) - timedelta(microseconds=1))
        assert calls == [1]
        env.sched.tick(WED + timedelta(minutes=30))
        fetch.join(1)
        assert calls == [1, 1]
    finally:
        release.set()
        fetch.join(1)


def test_a_clock_reversal_observed_during_fetch_rejects_the_result(tmp_path):
    from agentic_fx.datafeed.econ_calendar import CalendarFetch, EconCalendar
    from agentic_fx.store import fetch_attempts

    env = Env(tmp_path)
    release = Event()
    mono, wall = [100.], [WED]
    clock = SimpleNamespace(now=lambda: wall[0])
    event = dict(ts=WED + timedelta(hours=1), country="USD", name="CPI",
                 importance=3, forecast=None, previous=None)

    def work():
        release.wait()
        return CalendarFetch([event], 0)

    cal = EconCalendar(env.conn, env.sched.activity, clock, timeout_sec=1,
                       monotonic=lambda: mono[0])
    fetch = BackgroundFetch("econ", work, clock=clock, monotonic=lambda: mono[0])
    env.sched.on_econ_cycle, env.sched.on_econ_result = fetch, cal.apply
    try:
        env.sched.tick(WED)
        wall[0], mono[0] = WED - timedelta(seconds=1), 101.
        env.sched.tick(wall[0])
        wall[0], mono[0] = WED + timedelta(seconds=10), 110.
        release.set()
        fetch.join(1)
        env.sched.tick(wall[0])
        assert env.conn.execute("SELECT COUNT(*) FROM econ_events").fetchone()[0] == 0
        assert fetch_attempts.econ_interval(env.conn, wall[0]) == timedelta(hours=6)
    finally:
        release.set()
        fetch.join(1)


def test_typed_retry_after_survives_receipt_and_restart(tmp_path):
    from agentic_fx.datafeed.econ_calendar import EconCalendar
    from agentic_fx.datafeed.guarded_fetch import GuardedFetchError
    from tests.core.test_scheduler_fetch_cooldown import _restart

    env = Env(tmp_path)
    release = Event()
    wall, mono = [WED], [100.]
    clock = SimpleNamespace(now=lambda: wall[0])
    cal = EconCalendar(env.conn, env.sched.activity, clock, timeout_sec=1,
                       monotonic=lambda: mono[0])

    def work():
        env.econ_calls += 1
        release.wait()
        raise GuardedFetchError("fetch_failed", "HTTP 429", retry_after=32400)

    fetch = BackgroundFetch("econ", work, clock=clock, monotonic=lambda: mono[0])
    env.sched.on_econ_cycle, env.sched.on_econ_result = fetch, cal.apply
    try:
        env.sched.tick(WED)
        release.set()
        fetch.join(1)
        wall[0] += timedelta(minutes=5)
        mono[0] += 300
        env.sched.tick(wall[0])
        _restart(env).tick(WED + timedelta(hours=9) - timedelta(microseconds=1))
        assert env.econ_calls == 1
        _restart(env).tick(WED + timedelta(hours=9))
        assert env.econ_calls == 2
        log = (tmp_path / "a.log").read_text()
        assert log.count("econ_refresh_failed") == 1
        assert "econ_cycle_error" not in log
    finally:
        release.set()
        fetch.join(1)


def test_a_worker_exit_is_logged_without_exiting_the_tick(tmp_path):
    from tests.fetch_helpers import SyncFetch

    env = Env(tmp_path)

    def work():
        raise SystemExit("worker stopped")

    env.sched.on_news_cycle = SyncFetch(work)
    env.sched.tick(WED)
    assert "news_cycle_error" in (tmp_path / "a.log").read_text()


def test_a_news_cycle_past_the_next_schedule_is_recorded_once(tmp_path):
    env = Env(tmp_path)
    release = Event()
    mono = [100.]
    env.sched._monotonic = lambda: mono[0]
    fetch = BackgroundFetch("news", lambda: release.wait(), clock=env.executor.clock)
    env.sched.on_news_cycle = fetch
    log = tmp_path / "a.log"
    records = lambda: [line for line in (log.read_text(encoding="utf-8").splitlines()
                                         if log.exists() else [])
                       if "news_cycle_overdue" in line]
    try:
        env.sched.tick(WED)
        mono[0] = 1900.
        env.sched.tick(WED + timedelta(minutes=30))
        assert records() == []
        mono[0] = 1900.001
        for i in range(3):
            env.sched.tick(WED + timedelta(minutes=31 + i))
        assert len(records()) == 1
        assert "\tSYSTEM\t" in records()[0]
        assert "ニュースの収集が終わっていない。afx の再起動が要る" in records()[0]
        # 次の回は改めて数える
        release.set()
        fetch.join(1)
        release.clear()
        env.sched.tick(WED + timedelta(minutes=40))
        env.sched.tick(WED + timedelta(minutes=70))
        assert fetch.running
        mono[0] = 3800.
        env.sched.tick(WED + timedelta(minutes=71))
        assert len(records()) == 2
    finally:
        release.set()
        fetch.join(1)
