"""履歴 lease の共有の取得: 審査どうしは並走し、排他の側とは互いに取れない。"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from agentic_fx.store.db import connect, init_db
from agentic_fx.store.history_lease import (
    HistoryLeaseBusy, history_mutation_lease, history_shared_lease)

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    init_db(c)
    yield c
    c.close()


@pytest.fixture
def mem():
    c = connect(Path(":memory:"))
    init_db(c)
    yield c
    c.close()


@pytest.fixture(params=["file", "memory"])
def any_conn(request, conn, mem):
    return conn if request.param == "file" else mem


def test_shared_holders_run_side_by_side(any_conn):
    with history_shared_lease(any_conn):
        with history_shared_lease(any_conn, wait_sec=0.2):
            pass


def test_an_exclusive_writer_cannot_enter_while_a_shared_lease_is_held(any_conn):
    with history_shared_lease(any_conn):
        with pytest.raises(HistoryLeaseBusy):
            with history_mutation_lease(any_conn):
                pytest.fail("the exclusive lease must not be granted")
    with history_mutation_lease(any_conn):
        pass


def test_a_shared_lease_gives_up_after_the_wait_when_a_writer_holds_it(any_conn):
    with history_mutation_lease(any_conn):
        started = time.monotonic()
        with pytest.raises(HistoryLeaseBusy):
            with history_shared_lease(any_conn, wait_sec=0.3):
                pytest.fail("the shared lease must not be granted")
        assert 0.25 <= time.monotonic() - started < 3


def test_a_shared_lease_waits_for_a_short_writer_and_then_enters(any_conn):
    entered = []

    def writer():
        with history_mutation_lease(any_conn):
            time.sleep(0.3)

    thread = threading.Thread(target=writer)
    thread.start()
    time.sleep(0.1)
    with history_shared_lease(any_conn, wait_sec=5):
        entered.append(True)
    thread.join()
    assert entered == [True]


def test_the_inner_release_keeps_the_outer_lease(any_conn):
    with history_shared_lease(any_conn):
        with history_shared_lease(any_conn):
            pass
        with pytest.raises(HistoryLeaseBusy):
            with history_mutation_lease(any_conn):
                pytest.fail("the outer shared lease must still be held")


def test_every_exit_path_releases_the_lease(any_conn):
    def early(c):
        with history_shared_lease(c):
            return 1

    assert early(any_conn) == 1
    with pytest.raises(RuntimeError):
        with history_shared_lease(any_conn):
            raise RuntimeError("boom")
    with history_mutation_lease(any_conn):
        pass


def test_a_lease_file_that_cannot_be_opened_is_not_swallowed(conn, monkeypatch):
    monkeypatch.setattr("builtins.open", lambda *a, **k: (_ for _ in ()).throw(OSError("no")))
    with pytest.raises(OSError):
        with history_shared_lease(conn):
            pass


# ---- 実 process -------------------------------------------------------------

_HOLDER = textwrap.dedent("""
    import os, signal, subprocess, sys, time
    from pathlib import Path
    from agentic_fx.store.db import connect
    from agentic_fx.store.history_lease import history_shared_lease
    conn = connect(Path(sys.argv[1]))
    mode = sys.argv[2]
    with history_shared_lease(conn):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        print(child.pid, flush=True)
        if mode == "die":
            os._exit(3)
        if mode == "wait":
            time.sleep(60)
""")


def _holder(db: Path, mode: str):
    return subprocess.Popen([sys.executable, "-c", _HOLDER, str(db), mode],
                            stdout=subprocess.PIPE, text=True, cwd=ROOT,
                            env={**os.environ, "PYTHONPATH": str(ROOT / "src")})


def _kill(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def test_an_abnormal_exit_leaves_no_lease_even_when_a_child_process_survives(tmp_path):
    db = tmp_path / "t.db"
    init_db(connect(db))
    holder = _holder(db, "die")
    child = int(holder.stdout.readline())
    try:
        assert holder.wait(timeout=20) == 3
        os.kill(child, 0)                                  # 子は生きている
        conn = connect(db)
        with history_mutation_lease(conn):                 # それでも排他が取れる
            pass
    finally:
        _kill(child)


def test_a_killed_holder_releases_the_lease_and_a_live_holder_blocks_writers(tmp_path):
    db = tmp_path / "t.db"
    init_db(connect(db))
    holder = _holder(db, "wait")
    child = int(holder.stdout.readline())
    try:
        conn = connect(db)
        with pytest.raises(HistoryLeaseBusy):
            with history_mutation_lease(conn):
                pytest.fail("a live shared holder must block writers")
        with history_shared_lease(conn, wait_sec=0.5):     # 審査どうしは並走する
            pass
        holder.kill()
        holder.wait(timeout=20)
        with history_mutation_lease(conn):
            pass
    finally:
        _kill(child)
        holder.kill()


def test_a_released_lease_is_not_kept_by_a_child_started_while_it_was_held(tmp_path):
    db = tmp_path / "t.db"
    conn = connect(db)
    init_db(conn)
    with history_shared_lease(conn):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        with history_mutation_lease(conn):
            pass
    finally:
        child.kill()
        child.wait()


def test_an_exclusive_writer_waits_for_a_shared_lease_and_enters_after_release(any_conn):
    entered = threading.Event()

    def writer():
        with history_mutation_lease(any_conn, wait_sec=5.0):
            entered.set()

    with history_shared_lease(any_conn):
        thread = threading.Thread(target=writer)
        thread.start()
        assert not entered.wait(0.3)
    thread.join(5)
    assert entered.is_set()


def test_an_exclusive_writer_gives_up_after_its_wait(any_conn):
    with history_shared_lease(any_conn):
        started = time.monotonic()
        with pytest.raises(HistoryLeaseBusy):
            with history_mutation_lease(any_conn, wait_sec=0.3):
                pytest.fail("the exclusive lease must not be granted")
        assert 0.25 <= time.monotonic() - started < 3.0


def test_an_exclusive_writer_does_not_wait_by_default(any_conn):
    with history_mutation_lease(any_conn):
        started = time.monotonic()
        with pytest.raises(HistoryLeaseBusy):
            with history_mutation_lease(any_conn):
                pytest.fail("the exclusive lease must not be granted")
        assert time.monotonic() - started < 0.2
