"""参照銘柄の自動取得と history-fetch.lock: 持つ間・取れないときは要求せず 10 分後・停止しても放さない。"""
from __future__ import annotations

import fcntl
import threading
from datetime import timedelta

import pytest

from agentic_fx.core import history_reference as hr
from agentic_fx.store.history_fetch_lock import (
    FETCH_LOCK_FILE, HistoryFetchBusy, history_fetch_lock)
from tests.core.test_history_reference import NOW, Rig
from tests.store.test_history_fetch_lock import _hold_in_another_process, _release


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    r.seed(r.end())
    return r


def _tick(rig):
    return rig.tick(fetch_lock_dir=rig.path.parent)


def _is_held(directory) -> bool:
    try:
        with history_fetch_lock(directory):
            return False
    except HistoryFetchBusy:
        return True


def test_the_lock_is_held_while_the_requests_run_and_freed_when_the_round_ends(rig):
    seen = []
    rig.bridge.during = lambda: seen.append(_is_held(rig.path.parent))
    assert _tick(rig).run_once() is True
    assert seen and all(seen)
    assert not _is_held(rig.path.parent)


def test_a_round_that_fails_midway_still_frees_the_lock(rig):
    def boom():
        raise RuntimeError("boom")
    rig.bridge.during = boom
    t = _tick(rig)
    t.run_once()
    assert not _is_held(rig.path.parent)


def test_a_held_lock_means_no_request_and_the_round_is_recorded_as_another_fetch(rig):
    with history_fetch_lock(rig.path.parent):
        assert _tick(rig).run_once() is False
    assert rig.bridge.calls == []
    state = rig.state()
    assert state["reason"] == "fetch_in_progress" and state["last_ok_at"] is None


@pytest.mark.parametrize("word", ["fetch_in_progress", "manual_running"])
def test_the_word_of_a_held_lock_and_the_one_older_versions_left_are_known(word):
    assert word in hr.ROUND_REASONS and word in hr.REASONS


def test_a_manual_run_waits_longer_than_two_automatic_rounds():
    from agentic_fx.core import market_map_fetch as mm
    from agentic_fx.store.history_fetch_lock import MANUAL_WAIT_SEC

    assert MANUAL_WAIT_SEC > hr.ROUND_LIMIT_SEC + mm.ROUND_LIMIT_SEC


def test_after_a_manual_run_blocks_it_the_next_round_is_ten_minutes_later(rig):
    t = _tick(rig)
    with history_fetch_lock(rig.path.parent):
        rig.poll(t, 10)
    assert rig.bridge.calls == []
    rig.now = NOW + timedelta(minutes=19, seconds=59)
    t.poll(rig.now)
    assert t.join(5) and rig.bridge.calls == []
    rig.poll(t, 20)
    assert rig.bridge.calls


def test_a_lock_held_by_another_process_blocks_the_round_too(rig):
    proc = _hold_in_another_process(rig.path.parent)
    try:
        assert _tick(rig).run_once() is False
        assert rig.bridge.calls == []
    finally:
        _release(proc)
    assert _tick(rig).run_once() is True and rig.bridge.calls


def test_a_momentary_look_at_the_lock_does_not_postpone_the_round(rig):
    """`afx status` は共有 flock を一瞬だけ取って覗く。手動の取得と取り違えない。"""
    with open(rig.path.parent / FETCH_LOCK_FILE, "a") as peek:
        fcntl.flock(peek, fcntl.LOCK_SH | fcntl.LOCK_NB)
        timer = threading.Timer(0.1, lambda: fcntl.flock(peek, fcntl.LOCK_UN))
        timer.start()
        try:
            assert _tick(rig).run_once() is True
        finally:
            timer.join()
    assert rig.bridge.calls


def test_the_gate_conditions_come_before_the_lock(rig):
    """停止の合図・閉場・ready でないときは、lock の有無にかかわらず記録しない (今までどおり)。"""
    rig.state_value = "degraded"
    with history_fetch_lock(rig.path.parent):
        assert _tick(rig).run_once() is False
    assert rig.state() is None


def test_a_stop_during_a_request_does_not_free_the_lock_until_the_thread_finishes(rig):
    entered, release = threading.Event(), threading.Event()
    first = []

    def hold():
        if not first:
            first.append(1)
            entered.set()
            release.wait(20)
    rig.bridge.during = hold
    t = _tick(rig)
    rig.now = NOW + timedelta(minutes=10)
    t.poll(rig.now)
    assert entered.wait(10)
    rig.stop.set()                                   # daemon を止める合図
    assert _is_held(rig.path.parent)                 # 要求中の thread がまだ持っている
    announced = threading.Event()
    entered_manual = []

    def manual():
        with history_fetch_lock(rig.path.parent, wait_sec=30, on_wait=announced.set):
            entered_manual.append(True)
    waiter = threading.Thread(target=manual)
    waiter.start()
    assert announced.wait(10)                        # 手動は待たされる
    assert entered_manual == []
    release.set()
    assert t.join(30)
    waiter.join(timeout=30)
    assert entered_manual == [True]                  # thread が終わってから取れる
