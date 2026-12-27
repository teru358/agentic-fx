"""本物の daemon での反映: 終了コード・正常終了の印・次の起動での決着。"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_fx import service as service_mod
from agentic_fx.activity import ActivityLog, Category
from agentic_fx.config import load_settings
from agentic_fx.store import supervise_requests as store
from agentic_fx.store.db import connect

from ._daemon import _no_core, base_env, init_root

CHILD = Path(__file__).with_name("_settings_child.py")


@pytest.fixture
def root(tmp_path):
    return init_root(tmp_path / "d", socket_path="data/run/a.sock")


def run(root, mode):
    result = subprocess.run([sys.executable, str(CHILD), str(root), mode], cwd=str(root),
                            env=base_env(), stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, timeout=180, preexec_fn=_no_core)
    assert "DRIVER FAILED" not in result.stdout, result.stdout + result.stderr
    return result


def state(root):
    conn = connect(root / "data" / "agentic.db")
    try:
        row = store.get(conn, 1)
        marker = conn.execute(
            "SELECT value FROM alert_state WHERE key='service_run.state'").fetchone()
        return ((row["state"], row["stage"], row["outcome"]),
                json.loads(marker["value"])["running"])
    finally:
        conn.close()


def reject_count(root):
    return load_settings(root / "config" / "settings.yaml").alert.consecutive_gate_reject


def test_an_applied_change_exits_77_and_is_settled_by_the_next_start(root):
    result = run(root, "apply")
    assert result.returncode == 77, result.stdout + result.stderr
    assert state(root) == (("running", "handed_off", None), False), "正常な停止の印"
    assert reject_count(root) == 7
    assert (root / "config" / "settings.yaml.apply-1").exists()

    result = run(root, "settle")
    assert result.returncode == 0, "普通の停止は 77 にしない"
    (row_state, _stage, outcome), running = state(root)
    assert (row_state, running) == ("done", False)
    assert outcome in ("applied_protected", "applied_unverified")
    assert not (root / "config" / "settings.yaml.apply-1").exists()


def test_changed_models_are_run_with_the_candidate_before_the_file_changes(root):
    result = run(root, "models")
    assert result.returncode == 77, result.stdout + result.stderr
    tried = [line for line in result.stdout.splitlines() if line.startswith("TRIED")]
    assert tried == ["TRIED improve new-improve", "TRIED trade new-trade"]
    runner = load_settings(root / "config" / "settings.yaml").runner
    assert (runner.trade.model, runner.improve.model) == ("new-trade", "new-improve")


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_the_running_text_matches_the_file_whatever_its_newlines(root, newline):
    path = root / "config" / "settings.yaml"
    path.write_bytes(path.read_text().replace("\n", newline).encode())
    seen = []

    class Enough(Exception):
        pass

    def attach(_app, _root, running, *_args):
        seen.append(running.sha256)
        raise Enough
    with patch.object(service_mod, "build_app", lambda *_a, **_kw: None), \
         patch.object(service_mod.signal, "signal"), \
         patch.object(service_mod, "_attach_settings", attach), pytest.raises(Enough):
        service_mod.run_service(root, daemon=True)
    assert seen == [hashlib.sha256(path.read_bytes()).hexdigest()]


def test_a_stop_while_waiting_is_an_ordinary_stop(root):
    result = run(root, "sigterm")
    assert result.returncode == 0, result.stdout + result.stderr
    assert state(root) == (("running", "draining", None), False)
    assert reject_count(root) != 7
    run(root, "settle")
    assert state(root)[0] == ("failed", "draining", "stopped_before_apply")


def test_a_hung_shutdown_still_ends_and_the_next_start_settles(root):
    result = run(root, "hang")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Timeout (0:00:02)!" in result.stderr
    assert state(root) == (("running", "handed_off", None), True)
    run(root, "settle")
    assert state(root)[0][0] == "done"


# ---------------------------------------------------------------- 配線の細部

class Stop:
    def __init__(self, already=False):
        self.log, self.stopped = [], already

    def is_set(self):
        return self.stopped

    def set(self):
        self.log.append("stop")
        self.stopped = True


def test_the_exit_deadline_is_set_before_the_stop_and_only_once():
    stop = Stop()
    restart = service_mod._SettingsRestart(stop)
    with patch.object(service_mod, "_arm_stall_exit", lambda: stop.log.append("arm")):
        restart.request()
        restart.request()
    assert stop.log == ["arm", "stop"] and restart.claimed


def test_an_earlier_stop_is_not_claimed():
    stop = Stop(already=True)
    restart = service_mod._SettingsRestart(stop)
    with patch.object(service_mod, "_arm_stall_exit", lambda: stop.log.append("arm")):
        restart.request()
    assert stop.log == [] and not restart.claimed


def test_an_ordinary_stop_decided_first_is_not_taken_for_a_restart():
    """進行役が停止の合図を読んだ後、理由を書く前に、利用者の停止が割り込んだ場合。"""
    stop = Stop()
    restart = service_mod._SettingsRestart(stop)
    stop.is_set = lambda: restart.ordinary_stop() or False
    with patch.object(service_mod, "_arm_stall_exit", lambda: stop.log.append("arm")):
        restart.request()
    assert stop.log == [] and not restart.claimed


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
def test_the_signal_handler_decides_the_reason(root, number):
    handlers, claimed = {}, []

    class Enough(Exception):
        pass

    def attach(_app, _root, _running, restart, stop_event):
        handlers[number]()
        assert stop_event.is_set()
        stop_event.clear()  # 進行役が、合図の立つ前に読んだ場合
        restart.request()
        claimed.append(restart.claimed)
        raise Enough
    with patch.object(service_mod, "build_app", lambda *_a, **_kw: None), \
         patch.object(service_mod.signal, "signal", handlers.__setitem__), \
         patch.object(service_mod, "_arm_stall_exit", lambda: None), \
         patch.object(service_mod, "_attach_settings", attach), pytest.raises(Enough):
        service_mod.run_service(root, daemon=True)
    assert claimed == [False]


def test_a_later_ordinary_stop_does_not_undo_the_restart():
    stop = Stop()
    restart = service_mod._SettingsRestart(stop)
    with patch.object(service_mod, "_arm_stall_exit", lambda: None):
        restart.request()
    restart.ordinary_stop()
    assert restart.claimed


def test_a_model_check_that_ignores_the_stop_does_not_hold_the_process(root):
    """自己試験の mission は停止の合図を受け取らない。進行役も読み手も daemon thread なので、
    process は試験の終わりを待たずに終わり、残った子は unit の停止が片付ける。"""
    result = run(root, "deaf_trial")
    lines = dict(line.split(" ", 1) for line in result.stdout.splitlines() if " " in line)
    worker = int(lines["WORKER"])
    try:
        assert result.returncode == 0, result.stdout + result.stderr
        assert float(lines["STOPPED_AT"]) > 0
        assert time.monotonic() - float(lines["STOPPED_AT"]) < 30
        assert state(root) == (("running", "draining", None), False)
        assert os.path.exists(f"/proc/{worker}"), "試験がまだ走っている間に終わった"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(worker, signal.SIGKILL)


@pytest.mark.parametrize("event, raises, unverified, ok", [
    ("news_source_failed", False, (), True), ("exit_check_error", False, (), False),
    ("ingest_prepare_failed", False, (), False), (None, True, (), False),
    (None, False, ("EURUSD",), False)])
def test_only_a_first_cycle_without_protection_faults_is_ok(
        tmp_path, event, raises, unverified, ok):
    noted = []
    apply = SimpleNamespace(cycle_noted=False, note_cycle=lambda **kw: noted.append(kw))
    app = SimpleNamespace(settings_apply=apply, activity=ActivityLog(tmp_path / "a.log"),
                          scheduler=SimpleNamespace(snapshot_recorded=True),
                          protection_unverified=unverified)

    def tick(_app):
        if event:
            app.activity.write(Category.SYSTEM, event, "x")
        if raises:
            raise RuntimeError
    with patch.object(service_mod, "_scheduler_tick_once", tick):
        if raises:
            with pytest.raises(RuntimeError):
                service_mod._tick_noting_first(app)
        else:
            service_mod._tick_noting_first(app)
        assert noted == [{"ok": ok, "marked": True}]
        apply.cycle_noted, event, raises = True, None, False
        service_mod._tick_noting_first(app)
    assert len(noted) == 1


def test_every_protection_fault_is_a_known_activity_event():
    from agentic_fx.ops.activity_events import ANOMALY
    from agentic_fx.ops.settings_apply import PROTECTION_FAULTS
    assert PROTECTION_FAULTS <= ANOMALY
