"""起動の配線: 控えを使う起動、印を書く失敗、正常な周の控え。"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_fx import service as service_mod
from agentic_fx.activity import ActivityLog, Category
from agentic_fx.config import load_settings_text
from agentic_fx.core import time_cutover
from agentic_fx.core.unit_admission import RestartCheck
from agentic_fx.setup import last_good as L
from agentic_fx.setup import settings_change
from agentic_fx.setup.preflight import PreflightFailure
from agentic_fx.setup.running_settings import RunningSettings
from agentic_fx.setup.settings_exchange import digest
from agentic_fx.store.db import connect, init_db
from agentic_fx.store.enroll_marker import EnrollInProgress
from agentic_fx.store.instance_lock import InstanceAlreadyRunning
from agentic_fx.store.setup_marker import SetupInProgress

TEXT = (Path(__file__).parent / "fixtures/settings_examples/v10.yaml").read_text()
GOOD = settings_change.candidate_text(TEXT, {"alert.consecutive_gate_reject": 99}).text
NOW = datetime(2026, 12, 27, 3, 0, tzinfo=timezone.utc)
FROM_FILE = RunningSettings(TEXT, load_settings_text(TEXT))


@pytest.fixture
def root(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "config" / "settings.yaml").write_text(TEXT)
    return tmp_path


def run(root, build, attach=None):
    with patch.object(service_mod, "ensure_initialized", lambda _root: None), \
         patch.object(service_mod, "load_env_file", lambda _path: None), \
         patch.object(service_mod, "setup_technical_logging", lambda *a, **k: None), \
         patch.object(service_mod.signal, "signal"), \
         patch.object(service_mod.unit_admission, "check_restart",
                      lambda: RestartCheck(None, True)), \
         patch.object(service_mod, "_attach_settings", attach or (lambda *_a: None)), \
         patch.object(service_mod, "build_app", build):
        return service_mod.run_service(root, daemon=True)


def failing(exc):
    def build(_root, **_kw):
        raise exc
    return build


class Enough(Exception):
    pass


@pytest.mark.parametrize("exc, code", [
    (PreflightFailure("llm_unreachable", "x", "runner"), 1), (RuntimeError("x"), RuntimeError)])
def test_a_failed_build_is_marked_and_the_next_start_uses_the_record(root, exc, code):
    L.write_record(root, GOOD, NOW)
    if code == 1:
        assert run(root, failing(exc)) == 1
    else:
        with pytest.raises(code):
            run(root, failing(exc))
    assert L.read_mark(root).sha256 == digest(TEXT)
    used = []

    def build(_root, *, settings, settings_differ, **_kw):
        used.append(settings_differ())
        raise Enough
    with pytest.raises(Enough):
        run(root, build)
    assert used == [True]


@pytest.mark.parametrize("exc, code", [
    (EnrollInProgress("x"), 75), (SetupInProgress("x"), 76),
    (PreflightFailure(time_cutover.MARKER_MISSING, "x", "x"), time_cutover.EXIT_MARKER_MISSING),
    (InstanceAlreadyRunning("x"), InstanceAlreadyRunning)])
@pytest.mark.parametrize("broken", [False, True])
def test_a_failure_that_settings_do_not_cause_is_not_marked(root, exc, code, broken):
    L.write_record(root, GOOD, NOW)
    if broken:
        (root / "config" / "settings.yaml").write_text("broken: [\n")
    if isinstance(code, int):
        assert run(root, failing(exc)) == code
    else:
        with pytest.raises(code):
            run(root, failing(exc))
    assert L.read_mark(root) is None


def test_a_failure_after_the_build_is_marked_too(root):
    L.write_record(root, GOOD, NOW)

    def attach(*_a):
        raise Enough
    with pytest.raises(Enough):
        run(root, lambda *_a, **_kw: SimpleNamespace(), attach)
    assert L.read_mark(root).reasons == (L.Reason("start_failed", "Enough"),)


def test_the_unusable_file_is_marked_before_earlier_applies_are_decided(root):
    L.write_record(root, GOOD, NOW)
    (root / "config" / "settings.yaml").write_text("broken: [\n")
    seen = []

    def attach(_app, _root, running, *_a):
        seen.append((L.read_mark(root).sha256, running.fallback.failed_sha256))
        raise Enough
    with pytest.raises(Enough):
        run(root, lambda *_a, **_kw: SimpleNamespace(), attach)
    assert seen == [(digest("broken: [\n"),) * 2]


def test_marking_does_not_hide_the_failure(root):
    L.write_record(root, GOOD, NOW)
    with patch.object(L, "write_mark", side_effect=OSError("disk")), pytest.raises(Enough):
        run(root, failing(Enough()))


def test_a_start_from_the_file_builds_exactly_as_before(root):
    seen = []

    def build(*_a, **kw):
        seen.append(set(kw))
        raise Enough
    with pytest.raises(Enough):
        run(root, build)
    assert seen == [{"settings", "stop_event"}]


@pytest.mark.parametrize("same, word", [(False, "新しい取引は止めています"), (True, "取引も続けます")])
def test_the_notice_tells_what_is_running(root, same, word):
    running = RunningSettings(GOOD, load_settings_text(GOOD),
                              L.Fallback(digest("x"), (L.Reason("settings_invalid", "a.b"),), NOW))
    if same:
        (root / "config" / "settings.yaml").write_text(GOOD)
    sent = []
    app = SimpleNamespace(settings=running.settings, activity=ActivityLog(root / "a.log"),
                          notifier=SimpleNamespace(send=sent.append))
    service_mod._notify_fallback(app, root, running)
    assert word in sent[0] and "a.b" in sent[0] and "12-27" in sent[0].replace("/", "-")
    assert "settings_fallback_started" in (root / "a.log").read_text()


# ------------------------------------------------------------------ 正常な周の控え

@pytest.fixture
def app(root):
    conn = connect(root / "t.db")
    init_db(conn)
    yield SimpleNamespace(
        good_settings=service_mod._GoodSettings(root, FROM_FILE), settings_apply=None,
        activity=ActivityLog(root / "a.log"), core_lock=threading.RLock(), conn_core=conn,
        clock=SimpleNamespace(now=lambda: NOW), protection_unverified=(),
        scheduler=SimpleNamespace(snapshot_recorded=True, snapshot_in_tick=True,
                                  state_fn=lambda: "ready"),
        executor=SimpleNamespace(last_spread_fn=lambda _pair: None))
    conn.close()


def tick(app, event=None, raises=False):
    def once(_app):
        if event:
            app.activity.write(Category.SYSTEM, event, "x")
        if raises:
            raise Enough
    with patch.object(service_mod, "_scheduler_tick_once", once):
        service_mod._tick_noting_first(app)


def order(app, status):
    app.conn_core.execute(
        "INSERT INTO orders (pair,direction,entry_type,horizon,status,created_at,updated_at) "
        "VALUES ('EURUSD','long','market','day',?,'t','t')", (status,))
    app.conn_core.commit()


def test_a_good_cycle_is_recorded_once(app, root):
    L.write_mark(root, digest("x"), ())
    tick(app)
    assert L.read_record(root) == L.Record(TEXT, digest(TEXT), NOW)
    assert L.read_mark(root) is None
    (root / "data" / L.RECORD_NAME).unlink()
    tick(app)
    assert L.read_record(root) is None


@pytest.mark.parametrize("state", ["outage", "app_state_unavailable"])
def test_a_cycle_without_data_is_not_recorded_and_a_later_one_is(app, root, state):
    app.scheduler.state_fn = lambda: state
    tick(app)
    assert L.read_record(root) is None
    app.scheduler.state_fn = lambda: "ready"
    tick(app)
    assert L.read_record(root) is not None


def test_a_cycle_without_its_own_snapshot_is_not_recorded(app, root):
    app.scheduler.snapshot_in_tick = False  # 閉場中や、前の周だけが記録したとき
    tick(app)
    assert L.read_record(root) is None
    app.scheduler.snapshot_in_tick = True
    tick(app)
    assert L.read_record(root) is not None


def test_a_cycle_with_a_fault_is_not_recorded(app, root):
    tick(app, event="exit_check_error")
    with pytest.raises(Enough):
        tick(app, raises=True)
    assert L.read_record(root) is None
    tick(app, event="news_source_failed")
    assert L.read_record(root) is not None


@pytest.mark.parametrize("status, recorded", [
    ("open", False), ("closing", False), ("submitting", False), ("closed", True), (None, True)])
def test_a_position_that_cannot_be_checked_holds_the_record(app, root, status, recorded):
    app.protection_unverified = ("EURUSD",)
    if status:
        order(app, status)
    tick(app)
    assert (L.read_record(root) is not None) is recorded
    app.executor.last_spread_fn = lambda _pair: 1.0
    tick(app)
    assert L.read_record(root) is not None, "spread が分かれば確かめられる"


def test_a_record_that_cannot_be_written_is_tried_again_and_does_not_stop_the_tick(app, root):
    with patch.object(L, "write_record", side_effect=OSError):
        tick(app)
    app.core_lock = None
    tick(app)
    assert L.read_record(root) is None
    app.core_lock = threading.RLock()
    tick(app)
    assert L.read_record(root) is not None


def test_the_first_cycle_is_still_told_to_the_apply(app, root):
    noted = []
    app.settings_apply = SimpleNamespace(cycle_noted=False,
                                         note_cycle=lambda **kw: noted.append(kw))
    app.protection_unverified = ("EURUSD",)
    tick(app)
    assert noted == [{"ok": False, "marked": True}] and L.read_record(root) is not None


@pytest.mark.parametrize("started, marked", [(False, True), (True, False)])
def test_only_a_failure_before_the_protection_runs_is_marked(root, started, marked):
    L.write_record(root, GOOD, NOW)

    def serve(*_a, protecting, **_kw):
        if started:
            protecting.set()
        raise Enough
    with patch.object(service_mod, "_serve", serve), pytest.raises(Enough):
        run(root, None)
    assert (L.read_mark(root) is not None) is marked


def test_the_scheduler_tells_whether_this_tick_took_a_snapshot(tmp_path):
    from tests.core.test_app_state_health import SAT, WED, Env, _tick
    env = Env(tmp_path, base=WED)
    assert env.sched.snapshot_in_tick is False
    _tick(env)
    assert env.sched.snapshot_in_tick is True
    env.sched.tick(SAT)
    assert (env.sched.snapshot_in_tick, env.sched.snapshot_recorded) == (False, True)


def test_the_real_app_records_after_a_real_cycle(tmp_path, monkeypatch, caplog):
    """控える役は例外を出さないので、本物の部品がそろっていることを確かめる。"""
    from tests.test_app_state_wiring import _build, _ready_account
    app = _build(tmp_path)
    try:
        monkeypatch.setattr(type(app.outage), "state", property(lambda self: "ready"))
        monkeypatch.setattr(app.scheduler, "_trade_mission_due", lambda _now: None)
        for name in ("on_news_cycle", "on_econ_cycle", "on_improve_tick"):
            assert hasattr(app.scheduler, name)
            monkeypatch.setattr(app.scheduler, name, None)
        _ready_account(app)
        app.good_settings = service_mod._GoodSettings(tmp_path, FROM_FILE)
        app.protection_unverified = ("EURUSD",)
        service_mod._tick_noting_first(app)
        assert "were not considered" not in caplog.text
        assert L.read_record(tmp_path) == L.Record(TEXT, digest(TEXT), app.clock.now())
    finally:
        app.close()
