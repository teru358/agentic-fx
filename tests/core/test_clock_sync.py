"""時計の同期の見張り。kernel の呼び出しは差し替える。"""
import ctypes
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.core import clock_sync
from agentic_fx.store import alert_state
from agentic_fx.store.db import connect, init_db

NOW = datetime(2026, 7, 10, 12, tzinfo=timezone.utc)


class Rig:
    def __init__(self, conn, value=True):
        self.value, self.mono = value, 1000.0
        self.sent, self.logged = [], []
        self.conn = conn
        self.monitor = self.restart()

    def restart(self):
        return clock_sync.ClockSyncMonitor(
            conn=self.conn, activity=self, notify=self.sent.append,
            read=lambda: self.value, monotonic=lambda: self.mono)

    def write(self, category, event, summary, ref_id=None):
        self.logged.append(event)

    def observe(self, after_sec=0.0, wall=NOW):
        self.mono += after_sec
        self.monitor.observe(wall)


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "c.db")
    init_db(c)
    return c


def _mark(conn):
    return alert_state.get(conn, alert_state.CLOCK_SYNC_NOTIFIED_KEY)


def test_reports_only_after_an_hour_and_notifies_once(conn):
    rig = Rig(conn)
    rig.observe()
    rig.observe(3599, wall=NOW + timedelta(days=5))     # 壁時計は判定に使わない
    assert rig.monitor.status() is None and rig.sent == [] and _mark(conn) is None
    rig.observe(1)
    assert rig.monitor.status()["code"] == "clock_sync_unconfirmed"
    assert rig.monitor.status()["since"] == NOW.isoformat()
    rig.observe(60)
    assert len(rig.sent) == 1 and rig.logged == ["clock_sync_unconfirmed"]
    assert all(w in rig.sent[0] for w in ("timedatectl", "chronyc tracking", "rtcsync"))
    assert _mark(conn) is not None


def test_recovery_clears_state_and_mark_and_the_next_loss_notifies_again(conn):
    rig = Rig(conn)
    rig.observe()
    rig.observe(3600)
    rig.value = False
    rig.observe(60)
    assert rig.monitor.status() is None and _mark(conn) is None
    assert rig.logged[-1] == "clock_sync_restored"
    rig.value = True
    rig.observe(60)
    rig.observe(3599)
    assert rig.monitor.status() is None
    rig.observe(1)
    assert len(rig.sent) == 2


def test_a_short_loss_restarts_the_hour_and_logs_nothing(conn):
    rig = Rig(conn)
    rig.observe()
    rig.value = False
    rig.observe(1800)
    rig.value = True
    rig.observe(1800)
    rig.observe(3599)
    assert rig.monitor.status() is None and rig.logged == [] and rig.sent == []


def test_restart_shows_the_state_again_without_a_second_notification(conn):
    rig = Rig(conn)
    rig.observe()
    rig.observe(3600)
    rig.monitor = rig.restart()
    rig.observe()
    rig.observe(3600)
    assert rig.monitor.status() is not None
    assert len(rig.sent) == 1 and rig.logged == ["clock_sync_unconfirmed"]


def test_synced_after_restart_clears_the_mark(conn):
    rig = Rig(conn)
    rig.observe()
    rig.observe(3600)
    rig.monitor = rig.restart()
    rig.value = False
    rig.observe()
    assert _mark(conn) is None and rig.logged[-1] == "clock_sync_restored"


def test_unknown_reading_is_not_a_fault_and_changes_nothing(conn):
    rig = Rig(conn, value=None)
    rig.observe()
    rig.observe(7200)
    assert rig.monitor.status() is None and rig.sent == []
    rig.value = True
    rig.observe()
    rig.value = None
    rig.observe(1800)
    rig.value = True
    rig.observe(1800)
    assert rig.monitor.status() is None and rig.sent == []   # 不明を挟んだら計り直す
    rig.observe(3600)
    assert rig.monitor.status() is not None
    rig.value = None
    rig.observe(60)
    assert rig.monitor.status() is not None and _mark(conn) is not None


def _fake_adjtimex(monkeypatch, *, ret, status):
    seen = []

    def fake(buf):
        seen.append(buf.modes)
        buf.status = status
        return ret

    monkeypatch.setattr(clock_sync, "_adjtimex", fake)
    return seen


@pytest.mark.parametrize("ret,status,expected", [
    (0, 0x0, False), (5, 0x0, False), (0, 0x40, True), (5, 0x2041, True), (-1, 0x40, None)])
def test_reading_uses_the_unsync_bit_and_never_adjusts(monkeypatch, ret, status, expected):
    seen = _fake_adjtimex(monkeypatch, ret=ret, status=status)
    assert clock_sync.read_unsync() is expected
    assert seen == [0]


def test_reading_failure_is_unknown(monkeypatch):
    def boom(buf):
        raise OSError("nope")

    monkeypatch.setattr(clock_sync, "_adjtimex", boom)
    assert clock_sync.read_unsync() is None


@pytest.mark.skipif(not sys.platform.startswith("linux") or ctypes.sizeof(ctypes.c_long) != 8,
                    reason="64bit Linux の構造体の形")
def test_timex_layout_matches_the_kernel():
    assert ctypes.sizeof(clock_sync._Timex) == 208
    assert clock_sync._Timex.status.offset == 40


def test_restart_restores_the_state_at_the_first_observation(conn):
    rig = Rig(conn)
    rig.observe()
    rig.observe(3600)
    before = rig.monitor.status()
    rig.monitor = rig.restart()
    rig.observe(60)
    assert rig.monitor.status() == before
    assert len(rig.sent) == 1


def test_a_failed_mark_is_retried_at_the_next_observation(conn, monkeypatch):
    rig = Rig(conn)
    rig.observe()
    real = clock_sync.alert_state.set

    def broken(*args, **kwargs):
        raise OSError("disk")

    monkeypatch.setattr(clock_sync.alert_state, "set", broken)
    with pytest.raises(OSError):
        rig.observe(3600)
    assert rig.sent == []
    monkeypatch.setattr(clock_sync.alert_state, "set", real)
    rig.observe(60)
    rig.observe(60)
    assert len(rig.sent) == 1 and _mark(conn) is not None


def test_unknown_after_a_failed_mark_starts_the_hour_again(conn, monkeypatch):
    rig = Rig(conn)
    rig.observe()

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(alert_state, "set", broken)
        with pytest.raises(sqlite3.OperationalError):
            rig.observe(3600)
    rig.value = None
    rig.observe(60)
    rig.value = True
    rig.observe(60)
    assert rig.sent == [] and rig.monitor.status() is None
    rig.observe(3600)
    assert len(rig.sent) == 1 and _mark(conn) is not None
