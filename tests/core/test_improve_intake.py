"""改善の受付の開け閉め: 入口 (週次・手動・繰り返し・監理の指示) と状態の表、
閉鎖と受付の競合。止める位置は差し替えで決め、時間待ちに頼らない。"""
from __future__ import annotations

import threading

import pytest

from agentic_fx.core import improve_repeat as ir
from agentic_fx.core.improve_gate import DirectiveGate
from agentic_fx.core.improve_supervisor import ImproveIntakeClosed
from agentic_fx.store import db as db_mod
from agentic_fx.store import improve_directives as store
from agentic_fx.store import improve_waves
from tests.core._improve_repeat_helpers import (
    NOW, PERIOD, Mono, Repeat, build, fake_waits, init_db, result)

T = 10.0
OWNER = "apply-1"


def _count(db, table):
    conn = db_mod.connect(db)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def _join_slots(sup):
    with sup._launch_lock:
        threads = list(sup._active_threads)
    for t in threads:
        t.join(T)
        assert not t.is_alive()


def _sup(tmp_path, script=(), *, default=None, slots=0):
    db = init_db(tmp_path, slots=slots)
    sup, loop = build(db, tmp_path, script, default=default)
    sup._poll_sec = 0.02
    return db, sup, loop


def _directive(db):
    conn = db_mod.connect(db)
    try:
        with store.transaction(conn):
            return store.create(conn, objective="o", deadline_at=NOW.replace(year=2027),
                                max_runs=3, now=NOW)
    finally:
        conn.close()


def _directive_runs(db, directive_id):
    conn = db_mod.connect(db)
    try:
        return [r["state"] for r in store.runs(conn, directive_id)]
    finally:
        conn.close()


def _set_state(sup, state):
    if state in ("closed", "reopened"):
        assert sup.close_intake(OWNER)
    if state == "reopened":
        assert sup.open_intake(OWNER)
    if state == "stopped":
        sup._stop_event.set()


# ---- 入口 × 状態 ----

@pytest.mark.parametrize("state,waves", [
    ("open", 1), ("closed", 0), ("reopened", 1), ("stopped", 0)])
def test_weekly_tick(tmp_path, state, waves):
    db, sup, loop = _sup(tmp_path)
    _set_state(sup, state)

    sup.tick(NOW)
    _join_slots(sup)

    assert (_count(db, "improve_waves"), _count(db, "improve_wave_slots"),
            len(loop.prepared)) == (waves, waves, waves)


def test_weekly_period_is_not_consumed_while_closed(tmp_path):
    db, sup, loop = _sup(tmp_path)
    assert sup.close_intake(OWNER)
    sup.tick(NOW)
    assert sup.open_intake(OWNER)

    sup.tick(NOW)
    _join_slots(sup)

    assert (_count(db, "improve_waves"), len(loop.prepared)) == (1, 1)


@pytest.mark.parametrize("state,runs", [
    ("open", 1), ("closed", 0), ("reopened", 1),
    # 停止中の手動の断りは受付 (ops) の側にある
    ("stopped", 1)])
def test_manual_one_shot(tmp_path, state, runs):
    db, sup, loop = _sup(tmp_path)
    _set_state(sup, state)

    if state == "closed":
        with pytest.raises(ImproveIntakeClosed, match="settings_restart"):
            sup.submit_manual()
    else:
        sup.submit_manual()

    assert _count(db, "missions") == runs


@pytest.mark.parametrize("state,reason,runs", [
    ("open", ir.STOP_MAX_RUNS, 1),
    ("closed", ir.STOP_SETTINGS_RESTART, 0),
    ("reopened", ir.STOP_MAX_RUNS, 1),
    ("stopped", ir.STOP_SHUTDOWN, 0)])
def test_repeat(tmp_path, state, reason, runs):
    db, sup, loop = _sup(tmp_path)
    _set_state(sup, state)

    outcome = Repeat(sup, max_runs=1).run()

    assert (outcome.stop_reason, outcome.runs, _count(db, "missions")) == (
        reason, runs, runs)


@pytest.mark.parametrize("state,reason,consumed", [
    ("open", ir.STOP_MAX_RUNS, ["completed"]),
    ("closed", ir.STOP_SETTINGS_RESTART, []),
    ("reopened", ir.STOP_MAX_RUNS, ["completed"]),
    ("stopped", ir.STOP_SHUTDOWN, [])])
def test_directive(tmp_path, state, reason, consumed):
    db, sup, loop = _sup(tmp_path)
    directive_id = _directive(db)
    _set_state(sup, state)

    outcome = sup.submit_repeat(
        duration_sec=None, max_runs=1, comment_holder=None,
        on_progress=lambda patch: None, cancel_event=threading.Event(),
        monotonic=Mono(),
        gate=DirectiveGate(directive_id=directive_id, db_path=db, clock=sup._clock))

    assert outcome.stop_reason == reason
    assert _directive_runs(db, directive_id) == consumed


def test_shutdown_wins_over_the_closed_intake(tmp_path):
    db, sup, loop = _sup(tmp_path)
    assert sup.close_intake(OWNER)
    sup.shutdown()

    assert Repeat(sup, max_runs=1).run().stop_reason == ir.STOP_SHUTDOWN


# ---- 持ち主 ----

def test_only_the_owner_reopens_the_intake(tmp_path):
    db, sup, loop = _sup(tmp_path)
    assert sup.intake_idle() is False  # 開いている間は空きと答えない
    assert sup.open_intake(OWNER) is False
    assert sup.close_intake(OWNER) is True
    assert sup.close_intake(OWNER) is True
    assert sup.close_intake("other") is False
    assert sup.open_intake("other") is False
    with pytest.raises(ImproveIntakeClosed):
        sup.submit_manual()
    assert sup.intake_idle() is True
    assert sup.open_intake(OWNER) is True
    assert sup.close_intake("other") is True


# ---- 走っているものは最後まで進み、その間は空いていない ----

def _close_and_probe(sup, seen):
    def hook(_ctx):
        sup.close_intake(OWNER)
        seen.append(sup.intake_idle())
    return hook


def test_a_running_one_shot_is_not_idle_until_it_has_finished(tmp_path):
    db, sup, loop = _sup(tmp_path)
    seen = []
    real_commit = loop.commit

    def commit(**kw):
        seen.append(sup.intake_idle())
        real_commit(**kw)

    loop.commit = commit
    loop.default = {"run": _close_and_probe(sup, seen)}

    sup.submit_manual()

    assert seen == [False, False]
    assert sup.intake_idle() is True


def test_a_one_shot_that_raised_no_longer_counts(tmp_path):
    db, sup, loop = _sup(tmp_path, [{"run_error": OSError("boom")}])
    with pytest.raises(OSError):
        sup.submit_manual()
    assert sup.close_intake(OWNER)
    assert sup.intake_idle() is True


@pytest.mark.parametrize("status", ["completed", "failed"])
def test_a_repeat_ends_after_the_current_run_without_waiting(tmp_path, status):
    db, sup, loop = _sup(tmp_path)
    seen = []
    loop.default = {"run": _close_and_probe(sup, seen), "result": result(status)}
    mono = Mono()
    waits = fake_waits(sup, mono)

    outcome = Repeat(sup, mono=mono, max_runs=3).run()

    assert (outcome.stop_reason, outcome.runs) == (ir.STOP_SETTINGS_RESTART, 1)
    assert seen == [False] and waits == []
    assert sup.intake_idle() is True


def test_a_close_during_the_backoff_ends_the_repeat(tmp_path):
    db, sup, loop = _sup(tmp_path, default={"result": result("failed")})
    mono = Mono()
    waits = []

    def wait(event, timeout):
        waits.append(timeout)
        sup.close_intake(OWNER)
        assert sup.intake_idle() is False
        mono.advance(timeout)

    sup._wait_fn = wait

    outcome = Repeat(sup, mono=mono, max_runs=3).run()

    assert (outcome.stop_reason, outcome.runs, len(waits)) == (
        ir.STOP_SETTINGS_RESTART, 1, 1)


def test_the_directive_keeps_the_remaining_runs_after_the_current_one(tmp_path):
    db, sup, loop = _sup(tmp_path)
    directive_id = _directive(db)
    loop.default = {"run": lambda ctx: sup.close_intake(OWNER)}

    outcome = sup.submit_repeat(
        duration_sec=None, max_runs=3, comment_holder=None,
        on_progress=lambda patch: None, cancel_event=threading.Event(),
        monotonic=Mono(),
        gate=DirectiveGate(directive_id=directive_id, db_path=db, clock=sup._clock))

    assert (outcome.stop_reason, outcome.runs) == (ir.STOP_SETTINGS_RESTART, 1)
    assert _directive_runs(db, directive_id) == ["completed"]


def _park_spawn(sup):
    spawned = []
    sup._spawn_slot_thread = lambda period_key, k: spawned.append((period_key, k))
    return spawned


def test_a_reserved_weekly_slot_is_not_idle_and_still_runs(tmp_path):
    db, sup, loop = _sup(tmp_path)
    spawned = _park_spawn(sup)
    sup.tick(NOW)
    assert sup.close_intake(OWNER)
    assert sup.intake_idle() is False

    sup._run_slot_thread(*spawned[0])

    assert len(loop.prepared) == 1
    assert sup.intake_idle() is True


def test_a_slot_waiting_for_a_second_claim_is_not_idle(tmp_path):
    failed_before_ready = {"ready": False, "result": result("failed")}
    db, sup, loop = _sup(tmp_path, default=failed_before_ready)
    spawned = _park_spawn(sup)
    seen = []

    def claimed_hook(slot_key):
        sup.close_intake(OWNER)
        seen.append(sup.intake_idle())

    loop.claimed_hook = claimed_hook
    sup.tick(NOW)
    sup._run_slot_thread(*spawned[0])

    assert seen == [False, False]
    assert sup.intake_idle() is True


def test_a_repeat_waiting_for_a_weekly_slot_ends_when_the_intake_closes(tmp_path):
    db, sup, loop = _sup(tmp_path, slots=1)
    with sup._gate:
        sup._owned_slots.add((PERIOD, 0))
    waiting = threading.Event()
    real = sup._weekly_busy_locked

    def spy(warned):
        waiting.set()
        return real(warned)

    sup._weekly_busy_locked = spy
    got = []
    t = threading.Thread(target=lambda: got.append(Repeat(sup, max_runs=1).run()),
                         daemon=True)
    t.start()
    assert waiting.wait(T)

    assert sup.close_intake(OWNER)
    t.join(T)

    assert got[0].stop_reason == ir.STOP_SETTINGS_RESTART and loop.prepared == []
    assert sup.intake_idle() is False  # 予約済みの枠は残っている


# ---- 閉鎖と受付の競合 ----

def test_a_close_that_arrives_after_tick_started_still_stops_the_wave(tmp_path):
    db, sup, loop = _sup(tmp_path)
    real = sup._running_slot_count

    def count_then_close(conn):
        sup.close_intake(OWNER)
        return real(conn)

    sup._running_slot_count = count_then_close
    sup.tick(NOW)

    assert _count(db, "improve_waves") == 0


def test_the_wave_is_created_under_the_lock_that_closes_the_intake(tmp_path, monkeypatch):
    db, sup, loop = _sup(tmp_path)
    spawned = _park_spawn(sup)
    real = improve_waves.create_wave_and_slots
    lock_free = []

    def create(conn, **kw):
        got = sup._gate.acquire(blocking=False)
        lock_free.append(got)
        if got:
            sup._gate.release()
        return real(conn, **kw)

    monkeypatch.setattr(improve_waves, "create_wave_and_slots", create)
    sup.tick(NOW)

    assert lock_free == [False] and len(spawned) == 1


def test_the_next_repeat_run_is_refused_when_the_close_lands_just_before_admission(
        tmp_path):
    db, sup, loop = _sup(tmp_path)

    def check_then_close():
        sup.close_intake(OWNER)  # 確認を通った直後、lock を取る前に閉じる
        return None

    assert sup._admit_manual(check_then_close) == ir.STOP_SETTINGS_RESTART
    assert sup._manual_active is False


def test_no_directive_run_is_reserved_when_the_close_lands_after_admission(tmp_path):
    db, sup, loop = _sup(tmp_path)
    directive_id = _directive(db)
    real = sup._admit_manual

    def admit_then_close(check):
        reason = real(check)
        sup.close_intake(OWNER)
        return reason

    sup._admit_manual = admit_then_close
    outcome = sup.submit_repeat(
        duration_sec=None, max_runs=1, comment_holder=None,
        on_progress=lambda patch: None, cancel_event=threading.Event(),
        monotonic=Mono(),
        gate=DirectiveGate(directive_id=directive_id, db_path=db, clock=sup._clock))

    assert (outcome.stop_reason, outcome.runs) == (ir.STOP_SETTINGS_RESTART, 0)
    assert _directive_runs(db, directive_id) == []
    assert sup._manual_active is False and sup.intake_idle() is True


def test_an_accepted_one_shot_counts_before_it_creates_its_mission(tmp_path):
    db, sup, loop = _sup(tmp_path)
    seen = []

    def prepare_hook(_slot_key):
        sup.close_intake(OWNER)
        seen.append((sup.intake_idle(), _count(db, "missions")))

    loop.prepare_hook = prepare_hook
    sup.submit_manual()

    assert seen == [(False, 0)]
    assert sup.intake_idle() is True


def test_the_view_tells_running_and_repeating_without_touching_the_intake(tmp_path):
    db, sup, loop = _sup(tmp_path)
    assert sup.intake_view() == (False, False)
    with sup._gate:
        sup._owned_slots.add((PERIOD, 0))
    assert sup.intake_view() == (True, False)
    with sup._gate:
        sup._repeat_running += 1
    assert sup.intake_view() == (True, True)
    assert sup.open_intake(OWNER) is False and sup.close_intake(OWNER)
