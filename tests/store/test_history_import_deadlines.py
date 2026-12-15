"""run_series の書込みの期限: lease を待つ・持つ時間・batch の間・stage_ttl・取込の上限。"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.backtest.mt5_import import import_mt5
from agentic_fx.store import history_import
from agentic_fx.store.db import connect, init_db
from agentic_fx.store.history_import import (
    MANUAL_WRITE_KW, MAX_IMPORT_ROWS, ImportTooLargeError, SeriesSpec, run_series)
from agentic_fx.store.history_lease import (
    HistoryLeaseBusy, history_mutation_lease, history_shared_lease)

UTC = timezone.utc
T0 = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
PAIR = "USDJPY"


def _row(i, value=100.0):
    t = (T0 + timedelta(minutes=5 * i)).isoformat()
    return (PAIR, "5m", t, value, value + 1, value - 1, value + 0.5, 1.0, None)


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    init_db(c)
    yield c
    c.close()


@pytest.fixture
def other(tmp_path, conn):
    """同じ DB の別の接続 (lease は file の flock なので、接続ごとに別に取る)。"""
    c = connect(tmp_path / "t.db")
    yield c
    c.close()


def _spec(rows, *, fetch=None):
    end = T0 + timedelta(minutes=5 * (len(rows) + 1))
    return SeriesSpec("mt5", "5m", PAIR, T0, end, end, fetch or (lambda: rows))


def _count(conn):
    return conn.execute("SELECT COUNT(*) FROM ohlcv_history").fetchone()[0]


# ---- lease を待つ ---------------------------------------------------------------

def test_the_default_does_not_wait_for_a_held_lease(conn, other):
    with history_mutation_lease(other):
        out = run_series(conn, _spec([_row(i) for i in range(4)]))
    assert (out.status, out.failure) == ("failed", "database_busy")
    assert _count(conn) == 0


def test_a_waiting_import_writes_after_the_lease_is_released_without_fetching_again(conn, other):
    fetched = []
    rows = [_row(i) for i in range(6)]
    release = threading.Event()
    held = threading.Event()

    def holder():
        with history_mutation_lease(other):
            held.set()
            release.wait(timeout=30)
    thread = threading.Thread(target=holder)
    thread.start()
    assert held.wait(timeout=10)
    threading.Timer(0.3, release.set).start()
    out = run_series(conn, _spec(rows, fetch=lambda: fetched.append(1) or rows), lease_wait=10.0)
    thread.join(timeout=30)
    assert (out.status, out.inserted) == ("ok", 6)
    assert fetched == [1]                    # 取得し直さない
    assert _count(conn) == 6


def test_a_wait_that_runs_out_writes_nothing_and_says_database_busy(conn, other):
    with history_mutation_lease(other):
        started = time.monotonic()
        out = run_series(conn, _spec([_row(i) for i in range(4)]), lease_wait=0.3)
        assert 0.25 <= time.monotonic() - started < 5
    assert (out.status, out.failure, out.inserted) == ("failed", "database_busy", 0)
    assert _count(conn) == 0


def test_stage_ttl_does_not_count_the_time_spent_waiting_for_the_lease(conn, other):
    scale = 1000.0                           # 実時間 1 秒 = 仮想 1000 秒
    rows = [_row(i) for i in range(4)]
    release = threading.Event()
    held = threading.Event()

    def holder():
        with history_mutation_lease(other):
            held.set()
            release.wait(timeout=30)
    thread = threading.Thread(target=holder)
    thread.start()
    assert held.wait(timeout=10)
    threading.Timer(0.6, release.set).start()          # 仮想 600 秒待つ (stage_ttl は 500 秒)
    out = run_series(conn, _spec(rows), lease_wait=10.0, stage_ttl=500.0,
                     monotonic=lambda: time.monotonic() * scale)
    thread.join(timeout=30)
    assert (out.status, out.inserted) == ("ok", 4)


def test_stage_ttl_still_expires_for_time_spent_after_the_lease_is_taken(conn):
    now = [0.0]

    def on_batch(c, progress):
        now[0] += 400.0
    out = run_series(conn, _spec([_row(i) for i in range(6)]), lease_wait=1.0, stage_ttl=500.0,
                     monotonic=lambda: now[0], max_rows=2, on_batch=on_batch)
    assert out.failure == "stage_expired" and out.status == "partial"


# ---- lease を持つ時間 -------------------------------------------------------------

def test_the_lease_budget_stops_before_the_next_batch_keeps_committed_rows_and_frees_the_lease(
        conn, other):
    now = [0.0]

    def on_batch(c, progress):
        now[0] += 5.0
    rows = [_row(i) for i in range(6)]
    out = run_series(conn, _spec(rows), lease_budget=8.0, max_rows=2, on_batch=on_batch,
                     monotonic=lambda: now[0], sleep=lambda s: None)
    assert (out.status, out.failure, out.inserted) == ("partial", "lease_budget", 4)
    assert out.last_committed_bar_time == rows[3][2]
    assert _count(conn) == 4                              # 確定分は残る
    with history_shared_lease(other, wait_sec=0.5):        # 待っていた審査はすぐ取れる
        pass
    with history_mutation_lease(other):
        pass
    again = run_series(conn, _spec(rows))                  # 打ち直すと済んだ行は unchanged
    assert (again.status, again.unchanged, again.inserted) == ("ok", 4, 2)


def test_a_slow_classification_still_commits_one_batch_so_a_rerun_makes_progress(
        conn, monkeypatch):
    now = [0.0]
    real = history_import.ohlcv.classify_history_rows

    def slow_classify(*a, **kw):
        now[0] += 9.0
        return real(*a, **kw)
    monkeypatch.setattr(history_import.ohlcv, "classify_history_rows", slow_classify)
    rows = [_row(i) for i in range(4)]
    out = run_series(conn, _spec(rows), lease_budget=8.0, max_rows=2, monotonic=lambda: now[0])
    assert (out.status, out.failure, out.inserted) == ("partial", "lease_budget", 2)
    assert _count(conn) == 2


def test_the_budget_counts_from_when_the_lease_was_taken_not_from_the_wait(conn, other):
    scale = 1000.0
    release = threading.Event()
    held = threading.Event()

    def holder():
        with history_mutation_lease(other):
            held.set()
            release.wait(timeout=30)
    thread = threading.Thread(target=holder)
    thread.start()
    assert held.wait(timeout=10)
    threading.Timer(0.6, release.set).start()          # 仮想 600 秒待っても budget は消えない
    out = run_series(conn, _spec([_row(i) for i in range(4)]), lease_wait=10.0,
                     lease_budget=8.0 * scale, monotonic=lambda: time.monotonic() * scale)
    thread.join(timeout=30)
    assert (out.status, out.inserted) == ("ok", 4)


def test_without_a_budget_nothing_stops_a_long_write(conn):
    now = [0.0]

    def on_batch(c, progress):
        now[0] += 1000.0
    out = run_series(conn, _spec([_row(i) for i in range(6)]), max_rows=2, on_batch=on_batch,
                     monotonic=lambda: now[0], stage_ttl=1e9)
    assert (out.status, out.inserted) == ("ok", 6)


def test_a_failure_in_a_middle_batch_keeps_the_committed_rows_and_a_retry_completes(conn):
    calls = []

    def on_batch(c, progress):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("boom")
    rows = [_row(i) for i in range(6)]
    out = run_series(conn, _spec(rows), max_rows=2, on_batch=on_batch)
    assert out.status == "partial" and out.inserted == 2 and _count(conn) == 2
    again = run_series(conn, _spec(rows), max_rows=2)
    assert (again.status, again.unchanged, again.inserted) == ("ok", 2, 4)


# ---- batch の間 ----------------------------------------------------------------

def test_batches_are_spaced_by_the_gap_and_the_default_adds_none(conn):
    sleeps = []
    rows = [_row(i) for i in range(6)]
    run_series(conn, _spec(rows), max_rows=2, batch_gap=0.02, sleep=sleeps.append)
    assert sleeps == [0.02, 0.02]                          # 3 batch の間の 2 回 (最初の前は空けない)
    conn.execute("DELETE FROM ohlcv_history")
    conn.commit()
    sleeps.clear()
    run_series(conn, _spec(rows), max_rows=2, sleep=sleeps.append)
    assert sleeps == []


def test_the_manual_defaults_are_ten_minutes_eight_seconds_and_twenty_milliseconds():
    assert MANUAL_WRITE_KW == {"lease_wait": 600.0, "lease_budget": 8.0, "batch_gap": 0.02}


# ---- 取込の上限 -----------------------------------------------------------------

def test_one_import_is_limited_to_250_thousand_rows_and_refused_before_any_fetch(conn):
    assert MAX_IMPORT_ROWS == 250_000
    end = T0 + timedelta(minutes=5 * (MAX_IMPORT_ROWS + 1))
    calls = []
    with pytest.raises(ImportTooLargeError, match="250000"):
        import_mt5(conn, PAIR, T0, end, base_url="http://x", interval="5m",
                   fetch=lambda url: calls.append(url), clock=lambda: end + timedelta(days=1))
    assert calls == [] and _count(conn) == 0
    # 上限ちょうどは取得の前に断らない
    ok_end = T0 + timedelta(minutes=5 * MAX_IMPORT_ROWS)

    def stop(url):
        calls.append(url)
        raise RuntimeError("stop")
    out = import_mt5(conn, PAIR, T0, ok_end, base_url="http://x", interval="5m", fetch=stop,
                     clock=lambda: ok_end + timedelta(days=1))
    assert calls and out.failure == "fetch_failed"
