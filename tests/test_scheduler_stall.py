"""scheduler の停滞の検出と、固まった process の終了。"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agentic_fx import service as service_mod
from agentic_fx.core.scheduler import SchedulerProgress
from agentic_fx.service import _scheduler_stall_limit_sec, _scheduler_tick_once, _watchdog_check
from agentic_fx.store.db import connect
from agentic_fx.store.instance_lock import acquire_instance_lock
from agentic_fx.runners.fake_runner import FakeRunner
from tests.test_service_app import _no_real_network, _seam_app, _settle_startup

CHILD = Path(__file__).with_name("_stall_child.py")


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _bound(clock: _Clock) -> SchedulerProgress:
    progress = SchedulerProgress(clock)
    progress.bind()
    return progress


def test_progress_is_unknown_before_the_scheduler_thread_binds():
    progress = SchedulerProgress(_Clock())
    assert progress.idle_sec() is None
    progress.mark()
    assert progress.idle_sec() is None


def test_only_the_bound_thread_moves_progress():
    clock = _Clock()
    progress = _bound(clock)
    clock.now += 50
    other = threading.Thread(target=progress.mark)
    other.start()
    other.join()
    assert progress.idle_sec() == 50
    progress.mark()
    assert progress.idle_sec() == 0


def _check(progress, *, limit=600.0, stop=False, on_stall=None):
    app = MagicMock(fatal_reason=None)
    app.supervisor.is_alive.return_value = True
    app.supervisor.heartbeat = time.monotonic()
    app.supervisor.busy_since = None
    app.mission_watch.breached.return_value = None
    stop_event = threading.Event()
    if stop:
        stop_event.set()
    alive = SimpleNamespace(ident=1, is_alive=lambda: True)
    _watchdog_check(app, alive, stop_event, dispatch_ceiling_sec=1e9,
                    progress=progress, stall_limit_sec=limit, on_stall=on_stall)
    return app, stop_event


@pytest.mark.parametrize("idle, stalled", [(599, False), (600, False), (601, True)])
def test_stall_is_fatal_only_past_the_limit(idle, stalled):
    clock = _Clock()
    progress = _bound(clock)
    clock.now += idle
    armed = []
    app, stop_event = _check(progress, on_stall=lambda: armed.append(1))
    assert stop_event.is_set() is stalled
    assert app.fatal_reason == ("scheduler thread is stalled" if stalled else None)
    assert armed == ([1] if stalled else [])


def test_unbound_progress_is_not_a_stall():
    app, stop_event = _check(SchedulerProgress(_Clock()), limit=0.0)
    assert not stop_event.is_set() and app.fatal_reason is None


def test_stall_is_not_judged_while_stopping():
    clock = _Clock()
    progress = _bound(clock)
    clock.now += 10_000
    app, _ = _check(progress, stop=True)
    assert app.fatal_reason is None


def test_deadline_is_armed_before_the_record_and_its_failure_does_not_block_the_stop():
    clock = _Clock()
    progress = _bound(clock)
    clock.now += 10_000
    order = []
    with patch.object(service_mod, "_record_fatal",
                      side_effect=lambda *_a: order.append("record")):
        def arm():
            order.append("arm")
            raise OSError("no stderr")
        _check(progress, on_stall=arm)
    assert order == ["arm", "record"]


def _settings(sandbox=10.0, hook=30.0, ingest=10.0, rpc=15.0, name_lock=2.0, reconcile=30.0):
    return SimpleNamespace(
        plugin=SimpleNamespace(sandbox_timeout_sec=sandbox),
        worker=SimpleNamespace(data_hook_timeout_sec=hook, rpc_timeout_sec=rpc,
                               plugin_lock_timeout_sec=name_lock,
                               reconcile_lock_timeout_sec=reconcile),
        datafeed=SimpleNamespace(ingest_budget_sec=ingest))


def test_stall_limit_is_ten_minutes_and_grows_with_the_configured_stage_limits():
    assert _scheduler_stall_limit_sec(_settings()) == 600
    assert _scheduler_stall_limit_sec(_settings(sandbox=300)) == 1082
    assert _scheduler_stall_limit_sec(_settings(hook=400)) == 820
    assert _scheduler_stall_limit_sec(_settings(ingest=500)) == 1060
    assert _scheduler_stall_limit_sec(_settings(rpc=400)) == 980
    assert _scheduler_stall_limit_sec(_settings(name_lock=500)) == 710
    assert _scheduler_stall_limit_sec(_settings(reconcile=400)) == 980


# ---- 進みの記録の場所 ------------------------------------------------


class _Marks:
    def __init__(self) -> None:
        self.count = 0

    def mark(self) -> None:
        self.count += 1


def test_build_app_wires_one_progress_into_the_tick_stages(tmp_path):
    app = _seam_app(tmp_path, FakeRunner([]))
    try:
        app.progress.bind()
        for mark in (app.scheduler._progress, app.collector.progress):
            assert mark == app.progress.mark
        producer = next(c.cell_contents for c in app.scheduler.on_signal_maintenance.__closure__
                        if type(c.cell_contents).__name__ == "SignalProducer")
        assert producer.progress == app.progress.mark
    finally:
        app.close()


def test_tick_marks_after_fetch_commit_and_each_deferred_stage(tmp_path):
    app = _settle_startup(_seam_app(tmp_path, FakeRunner([])))
    try:
        seen: list[str] = []
        app.progress = SimpleNamespace(mark=lambda: seen.append("mark"))
        report = app.ingest.prepare
        app.ingest.prepare = lambda now: (seen.append("prepare"), (0, None))[1]
        app.ingest.commit = lambda conn: seen.append("commit")
        app.outage.observe = lambda now, result: None
        app.ingest.prepare = lambda now: (seen.append("prepare"),
                                          (0, SimpleNamespace()))[1]

        def tick(now):
            app.executor.notifier.send = lambda text: seen.append("send")
            app.executor._notify("x")
            seen.append("tick")
            return [lambda: seen.append("hook")]
        app.scheduler.tick = tick
        _scheduler_tick_once(app)
        assert seen == ["prepare", "mark", "commit", "mark", "tick", "send", "mark",
                        "hook", "mark"]
    finally:
        app.close()


def test_a_tick_that_keeps_raising_is_not_a_stall(tmp_path):
    """時計は tick の中でだけ進める。合計が閾値を超えても、例外の後に記録が残れば停滞でない。"""
    app = _seam_app(tmp_path, FakeRunner([]))
    clock = _Clock()
    app.progress = SchedulerProgress(clock)
    stop_event, looked = threading.Event(), threading.Event()
    calls: list[int] = []
    original_check = service_mod._watchdog_check

    def check(*args, **kwargs):
        seen = len(calls)
        original_check(*args, **kwargs)
        if seen >= 3:
            looked.set()

    def failing_tick(_app):
        calls.append(1)
        if len(calls) > 3:
            assert looked.wait(30)
            stop_event.set()
            return
        clock.now += 400
        raise RuntimeError("tick keeps failing")

    with _no_real_network(), \
         patch.object(service_mod, "build_app", return_value=app), \
         patch.object(service_mod.signal, "signal"), \
         patch.object(service_mod, "TICK_INTERVAL_SEC", 0.0), \
         patch.object(service_mod, "_WATCHDOG_INTERVAL_SEC", 0.01), \
         patch.object(service_mod, "_watchdog_check", check), \
         patch.object(service_mod, "_arm_stall_exit") as arm, \
         patch.object(service_mod, "_scheduler_tick_once", failing_tick):
        code = service_mod.run_service(tmp_path, daemon=True, _stop_event=stop_event)
    assert (code, app.fatal_reason) == (0, None) and len(calls) == 4
    arm.assert_not_called()


def test_exit_fallback_runs_when_the_dump_timer_cannot_be_installed():
    exited = threading.Event()
    codes: list[int] = []
    with patch.object(service_mod.faulthandler, "dump_traceback_later",
                      side_effect=ValueError("stderr is closed")), \
         patch.object(service_mod, "_STALL_EXIT_DEADLINE_SEC", 0.05), \
         patch.object(service_mod.os, "_exit",
                      side_effect=lambda code: (codes.append(code), exited.set())):
        service_mod._arm_stall_exit()
        assert codes == []
        assert exited.wait(10)
    assert codes == [1]


def test_exit_is_immediate_when_not_even_the_fallback_thread_starts():
    codes: list[int] = []
    with patch.object(service_mod.faulthandler, "dump_traceback_later",
                      side_effect=ValueError("stderr is closed")), \
         patch.object(service_mod.threading, "Thread", side_effect=RuntimeError("no thread")), \
         patch.object(service_mod.os, "_exit", side_effect=codes.append):
        service_mod._arm_stall_exit()
    assert codes == [1]


def test_stuck_process_exits_even_without_the_dump_timer(tmp_path):
    _seam_app(tmp_path, FakeRunner([])).close()
    result = subprocess.run(
        [sys.executable, str(CHILD), str(tmp_path), "main_blocked", "3", "4", "no-dump-timer"],
        capture_output=True, text=True, timeout=100, stdin=subprocess.DEVNULL)
    assert "HANGING" in result.stdout, result.stderr
    assert result.returncode == 1, result.stderr
    assert "Timeout (" not in result.stderr
    acquire_instance_lock(tmp_path / "data").close()


@pytest.mark.parametrize("mode, deadline", [("core_lock", 90), ("main_blocked", 4)])
def test_process_with_a_stuck_scheduler_exits_nonzero_and_frees_the_lock(
        tmp_path, mode, deadline):
    _seam_app(tmp_path, FakeRunner([])).close()
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, str(CHILD), str(tmp_path), mode, "3", str(deadline)],
        capture_output=True, text=True, timeout=150, stdin=subprocess.DEVNULL)
    elapsed = time.monotonic() - started
    assert "HANGING" in result.stdout, result.stderr
    assert result.returncode == 1, result.stderr
    activity = (tmp_path / "logs" / "activity.log").read_text(encoding="utf-8")
    assert "scheduler thread is stalled" in activity
    if mode == "main_blocked":
        # 期限が終わらせた (main は supervisor の join の中で待ったまま)
        assert "Timeout (0:00:04)!" in result.stderr
        assert elapsed < 60
    else:
        assert "停止タイムアウト" in result.stdout
        assert "Timeout (0:01:30)!" not in result.stderr
    acquire_instance_lock(tmp_path / "data").close()
    conn = connect(tmp_path / "data" / "agentic.db")
    try:
        row = conn.execute("SELECT value FROM alert_state WHERE key='service_run.state'")
        assert json.loads(row.fetchone()["value"])["running"] is True
    finally:
        conn.close()


def test_connections_stay_open_while_the_scheduler_is_stuck_outside_the_tick(tmp_path):
    app = _seam_app(tmp_path, FakeRunner([]))
    entered, release, stop_event = threading.Event(), threading.Event(), threading.Event()
    skipped: list = []
    close = app.close

    def spy_close(**kwargs):
        skipped.extend(close(**kwargs))
        return skipped
    app.close = spy_close

    def stuck(_app):
        entered.set()
        stop_event.set()
        release.wait(60)
    try:
        with _no_real_network(), \
             patch.object(service_mod, "build_app", return_value=app), \
             patch.object(service_mod.signal, "signal"), \
             patch.object(service_mod, "_SCHEDULER_JOIN_TIMEOUT_SEC", 0.2), \
             patch.object(service_mod, "_scheduler_tick_once", lambda _app: None), \
             patch.object(service_mod, "_sweep_improve_notices", stuck):
            code = service_mod.run_service(tmp_path, daemon=True, _stop_event=stop_event)
    finally:
        release.set()
    assert entered.is_set() and code == 1
    assert {"conn_core", "instance_lock"} <= set(skipped)
