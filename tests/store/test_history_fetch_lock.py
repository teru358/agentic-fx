"""history-fetch.lock: 取得の排他。別 process との実 flock、待ち・待ち始めの通知・落ちた process。"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from agentic_fx.store.history_fetch_lock import (
    FETCH_LOCK_FILE, HistoryFetchBusy, history_fetch_lock)

REPO = Path(__file__).resolve().parents[2]

_HOLDER = """
import sys
from pathlib import Path
from agentic_fx.store.history_fetch_lock import history_fetch_lock
with history_fetch_lock(Path(sys.argv[1])):
    print("locked", flush=True)
    sys.stdin.readline()
"""


def _hold_in_another_process(db_dir: Path) -> subprocess.Popen:
    proc = subprocess.Popen([sys.executable, "-c", _HOLDER, str(db_dir)], cwd=REPO,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "locked"
    return proc


def _release(proc: subprocess.Popen) -> None:
    proc.stdin.write("\n")
    proc.stdin.flush()
    assert proc.wait(timeout=30) == 0


def test_a_free_lock_is_taken_and_released(tmp_path):
    with history_fetch_lock(tmp_path):
        with pytest.raises(HistoryFetchBusy):
            with history_fetch_lock(tmp_path):
                pass
    with history_fetch_lock(tmp_path):
        pass
    assert (tmp_path / FETCH_LOCK_FILE).exists()


def test_it_does_not_wait_by_default_and_never_announces(tmp_path):
    proc = _hold_in_another_process(tmp_path)
    try:
        announced = []
        with pytest.raises(HistoryFetchBusy):
            with history_fetch_lock(tmp_path, on_wait=lambda: announced.append(1)):
                pass
        assert announced == []
    finally:
        _release(proc)


def test_a_waiter_announces_once_and_enters_after_another_process_releases(tmp_path):
    proc = _hold_in_another_process(tmp_path)
    announced = threading.Event()
    entered = []

    def waiter():
        with history_fetch_lock(tmp_path, wait_sec=30, on_wait=announced.set):
            entered.append(True)

    thread = threading.Thread(target=waiter)
    thread.start()
    try:
        assert announced.wait(timeout=10)            # 待ち始めに 1 回
        assert entered == []                          # 保持者がいる間は入れない
    finally:
        _release(proc)
    thread.join(timeout=30)
    assert entered == [True]


def test_the_wait_is_bounded_by_the_injected_clock(tmp_path):
    proc = _hold_in_another_process(tmp_path)
    try:
        now = [0.0]
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds
        calls = []
        with pytest.raises(HistoryFetchBusy):
            with history_fetch_lock(tmp_path, wait_sec=720.0, on_wait=lambda: calls.append(1),
                                    monotonic=lambda: now[0], sleep=sleep):
                pass
        assert calls == [1]
        assert 720.0 <= now[0] < 721.0 and len(sleeps) > 100
    finally:
        _release(proc)


def test_a_killed_holder_frees_the_lock_at_once(tmp_path):
    proc = _hold_in_another_process(tmp_path)
    with pytest.raises(HistoryFetchBusy):
        with history_fetch_lock(tmp_path):
            pass
    os.kill(proc.pid, signal.SIGKILL)
    proc.wait(timeout=30)
    with history_fetch_lock(tmp_path):                # 落ちた process の lock は OS が放す
        pass


def test_the_lock_is_not_inherited_by_a_child_process(tmp_path):
    child = None
    try:
        with history_fetch_lock(tmp_path):
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        with history_fetch_lock(tmp_path):            # 子が生きていても、親が放せば取れる
            pass
    finally:
        if child is not None:
            child.kill()
            child.wait(timeout=30)


def test_an_unopenable_lock_file_is_not_swallowed(tmp_path, monkeypatch):
    monkeypatch.setattr("builtins.open", lambda *a, **k: (_ for _ in ()).throw(OSError("no")))
    with pytest.raises(OSError):
        with history_fetch_lock(tmp_path):
            pass
