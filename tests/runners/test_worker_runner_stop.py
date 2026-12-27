"""停止・時間切れ・異常終了の区別を、実の子 process で確かめる。

子は mission の protocol を話すだけの小さな script で、起こし方は本番と同じ
(別 session、stdin/stdout の pipe)。"""
from __future__ import annotations

import subprocess
import sys
import threading
import time

import pytest

from agentic_fx.runners import worker_runner as wr_mod
from agentic_fx.runners.worker_runner import WorkerRunner
from tests.runners.test_worker_runner import (
    SETTINGS, FixedClock, NOW, _mission, _rag, _root)

_CHILD = r"""
import json, os, signal, sys, time
mode = sys.argv[1]
def send(frame):
    sys.stdout.write(json.dumps(frame) + "\n")
    sys.stdout.flush()
sys.stdin.readline()
if mode == "hang_startup":
    time.sleep(60)
send({"type": "ready", "seq": 1, "ok": True})
if mode == "exit3":
    sys.exit(3)
if mode == "sigterm":
    os.kill(os.getpid(), signal.SIGTERM)
if mode == "bad_seq":
    send({"type": "result", "seq": 9, "status": "failed"})
if mode in ("completed", "failed"):
    send({"type": "result", "seq": 2, "status": mode, "output": {"k": 1}})
time.sleep(60)
"""


class _SeenOnlyAfterChild(threading.Event):
    """待ちの loop では未停止に見え、子の死を調べる時点では届いている合図
    (systemd が子と親へ同時に SIGTERM を送り、親の合図が後になる順)。"""

    def is_set(self):
        return False

    def wait(self, timeout=None):
        return True


def _run(tmp_path, monkeypatch, mode, *, profile, stop, startup=30.0, timeout=30.0):
    real_popen = subprocess.Popen
    children = []

    def popen(_argv, **kwargs):
        proc = real_popen([sys.executable, "-c", _CHILD, mode], **kwargs)
        children.append(proc)
        return proc

    monkeypatch.setattr(wr_mod.subprocess, "Popen", popen)
    settings = SETTINGS.model_copy(update={"worker": SETTINGS.worker.model_copy(update={
        "worker_startup_timeout_sec": startup, "worker_grace_sec": 0.1,
        "worker_terminate_grace_sec": 1.0})})
    runner = WorkerRunner(root=_root(tmp_path), settings=settings, clock=FixedClock(NOW),
                          rag=_rag(tmp_path), stop_event=stop)
    runner._worker_profile = profile
    mission = _mission()
    object.__setattr__(mission, "timeout_sec", timeout)
    try:
        return runner, runner.run(mission)
    finally:
        for proc in children:
            assert proc.poll() is not None


@pytest.mark.parametrize("profile", ["trade", "improve"])
def test_a_mission_cut_off_by_the_stop_is_marked_stopped(tmp_path, monkeypatch, profile):
    stop = threading.Event()
    waits = []
    real = WorkerRunner._wait_with_stop

    def stop_at_result_wait(self, q, **kwargs):
        waits.append(1)
        if len(waits) == 2:  # 起動の次の、結果の待ち
            stop.set()
        return real(self, q, **kwargs)

    monkeypatch.setattr(WorkerRunner, "_wait_with_stop", stop_at_result_wait)

    _, result = _run(tmp_path, monkeypatch, "hang", profile=profile, stop=stop)

    assert (result.status, result.stopped) == ("timeout", True)


@pytest.mark.parametrize("profile", ["trade", "improve"])
def test_a_stop_during_startup_is_marked_stopped(tmp_path, monkeypatch, profile):
    stop = threading.Event()
    stop.set()

    _, result = _run(tmp_path, monkeypatch, "hang_startup", profile=profile, stop=stop)

    assert (result.status, result.stopped) == ("failed", True)


@pytest.mark.parametrize("profile", ["trade", "improve"])
def test_a_deadline_is_not_a_stop(tmp_path, monkeypatch, profile):
    _, result = _run(tmp_path, monkeypatch, "hang", profile=profile,
                     stop=threading.Event(), timeout=0.3)

    assert (result.status, result.stopped) == ("timeout", False)


@pytest.mark.parametrize("profile", ["trade", "improve"])
@pytest.mark.parametrize("mode,stop_type,expected", [
    # 子が先に停止の SIGTERM で終わり、親の合図が後から届く
    ("sigterm", _SeenOnlyAfterChild, ("worker eof", True)),
    ("sigterm", threading.Event, ("worker eof", False)),
    ("exit3", _SeenOnlyAfterChild, ("worker eof", False)),
    ("bad_seq", _SeenOnlyAfterChild, ("worker protocol_error", False)),
])
def test_an_abnormal_end_is_not_a_stop_unless_the_stop_killed_the_child(
        tmp_path, monkeypatch, profile, mode, stop_type, expected):
    _, result = _run(tmp_path, monkeypatch, mode, profile=profile, stop=stop_type())

    assert result.status == "failed"
    assert (result.reason, result.stopped) == expected


@pytest.mark.parametrize("profile,status,expected", [
    ("improve", "completed", ("completed", False)),
    ("improve", "failed", ("failed", False)),
    # 取引の判断は停止中に執行へ進めない
    ("trade", "completed", ("timeout", True)),
    ("trade", "failed", ("failed", False)),
])
def test_a_result_already_delivered_when_the_stop_is_noticed(
        tmp_path, monkeypatch, profile, status, expected):
    stop = threading.Event()
    calls = []
    real = WorkerRunner._wait_with_stop

    def stop_after_delivery(self, q, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            limit = time.monotonic() + 10
            while q.empty() and time.monotonic() < limit:
                time.sleep(0.01)
            assert not q.empty()
            stop.set()
        return real(self, q, **kwargs)

    monkeypatch.setattr(WorkerRunner, "_wait_with_stop", stop_after_delivery)

    _, result = _run(tmp_path, monkeypatch, status, profile=profile, stop=stop)

    assert (result.status, result.stopped) == expected
