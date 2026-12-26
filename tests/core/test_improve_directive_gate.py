"""改善の指示の関所・回の記録・回復。supervisor は本物、loop は DB に実行の行を書く差し替え。"""
from __future__ import annotations

import sqlite3
import threading
import time
from datetime import timedelta

import pytest

from agentic_fx.core import improve_repeat as ir
from agentic_fx.core.improve_gate import DirectiveGate
from agentic_fx.store import db as db_mod
from agentic_fx.store import improve_directives as store
from agentic_fx.store import improve_runs, missions

from ._improve_repeat_helpers import (
    NOW, PERIOD, Clock, Mono, build, fake_waits, init_db, result)

DEADLINE = NOW + timedelta(days=1)


def _read(path, fn):
    conn = db_mod.connect(path)
    try:
        return fn(conn)
    finally:
        conn.close()


def _write(path, fn):
    conn = db_mod.connect(path)
    try:
        with store.transaction(conn):
            return fn(conn)
    finally:
        conn.close()


def _directive(path, *, max_runs=6, deadline=DEADLINE, now=NOW):
    return _write(path, lambda c: store.create(
        c, objective="出来高の指標", deadline_at=deadline, max_runs=max_runs, now=now))


def _state(path, directive_id):
    row = _read(path, lambda c: store.get(c, directive_id))
    return row["state"], row["end_reason"]


def _runs(path, directive_id):
    """古い順の (state, mission_id, failure)。"""
    rows = _read(path, lambda c: store.runs(c, directive_id))
    return [(r["state"], r["mission_id"], r["failure"]) for r in reversed(rows)]


def _missions(path):
    return _read(path, lambda c: c.execute("SELECT COUNT(*) FROM missions").fetchone()[0])


def _call(sup, path, directive_id, *, clock, max_runs=3, cancel=None, mono=None):
    mono = mono or Mono()
    fake_waits(sup, mono)
    return sup.submit_repeat(
        duration_sec=None, max_runs=max_runs, comment_holder=None,
        on_progress=lambda patch: None, cancel_event=cancel or threading.Event(),
        monotonic=mono,
        gate=DirectiveGate(directive_id=directive_id, db_path=path, clock=clock))


def _manual_history(path, count, *, at, trigger="manual"):
    conn = db_mod.connect(path)
    try:
        for _ in range(count):
            mission_id = missions.start(conn, "improve", "local", "m", at)
            improve_runs.start(conn, None, at, mission_id=mission_id, trigger=trigger)
            conn.execute("UPDATE missions SET status='completed' WHERE id=?", (mission_id,))
        conn.commit()
    finally:
        conn.close()


def _setup(tmp_path, script=(), *, default=None, **directive):
    path = init_db(tmp_path)
    clock = Clock()
    sup, loop = build(path, tmp_path, script, default=default, clock=clock)
    return path, clock, sup, loop, _directive(path, **directive)


FAIL = {"result": result("failed")}


def test_runs_are_bound_to_missions_and_the_last_one_ends_the_directive(tmp_path):
    path, clock, sup, loop, directive_id = _setup(tmp_path, max_runs=1)

    # 残り 1 回で 3 回を頼むと 1 回で終わる
    outcome = _call(sup, path, directive_id, clock=clock, max_runs=3)

    assert (outcome.stop_reason, outcome.runs) == ("used_up", 1)
    assert _runs(path, directive_id) == [("completed", outcome.last_mission_id, None)]
    assert _state(path, directive_id) == ("ended", "used_up")
    again = _call(sup, path, directive_id, clock=clock, max_runs=3)
    assert (again.stop_reason, again.runs, _missions(path)) == ("used_up", 0, 1)


def test_two_failures_across_calls_end_the_directive(tmp_path):
    path, clock, sup, loop, directive_id = _setup(tmp_path, default=FAIL)

    first = _call(sup, path, directive_id, clock=clock, max_runs=1)
    second = _call(sup, path, directive_id, clock=clock, max_runs=1)
    third = _call(sup, path, directive_id, clock=clock, max_runs=1)

    assert first.stop_reason == ir.STOP_MAX_RUNS
    assert second.stop_reason == "consecutive_failures"
    assert (third.stop_reason, third.runs, _missions(path)) == ("consecutive_failures", 0, 2)
    assert _state(path, directive_id) == ("ended", "consecutive_failures")


def test_a_success_resets_the_failure_count(tmp_path):
    path, clock, sup, loop, directive_id = _setup(
        tmp_path, [FAIL, {}, FAIL, {}])
    for _ in range(4):
        _call(sup, path, directive_id, clock=clock, max_runs=1)
    assert _state(path, directive_id) == ("active", None)
    assert _missions(path) == 4


def test_resource_exhaustion_ends_the_directive_at_once(tmp_path):
    path, clock, sup, loop, directive_id = _setup(
        tmp_path, [{"result": result("failed", failure_class="resource_exhausted")}])

    outcome = _call(sup, path, directive_id, clock=clock, max_runs=3)

    assert (outcome.stop_reason, outcome.runs) == ("resource_exhausted", 1)
    assert _runs(path, directive_id)[0][2] == "resource_exhausted"
    assert _state(path, directive_id) == ("ended", "resource_exhausted")


def test_the_deadline_is_checked_before_the_first_run(tmp_path):
    path, clock, sup, loop, directive_id = _setup(tmp_path)
    clock.value = DEADLINE

    outcome = _call(sup, path, directive_id, clock=clock)

    assert (outcome.stop_reason, outcome.runs, _missions(path)) == ("deadline", 0, 0)
    assert _state(path, directive_id) == ("ended", "deadline")


def test_the_first_run_does_not_start_after_the_call_itself_has_run_out(tmp_path):
    path, clock, sup, loop, directive_id = _setup(tmp_path)
    mono = Mono()
    admit = sup._admit_manual

    def waits_too_long(check):
        mono.advance(ir.MAX_DURATION_SEC)
        return admit(check)

    sup._admit_manual = waits_too_long
    outcome = _call(sup, path, directive_id, clock=clock, mono=mono)

    assert (outcome.stop_reason, outcome.runs, _missions(path)) == ("deadline", 0, 0)
    assert _state(path, directive_id) == ("active", None)


def test_a_deadline_that_passes_while_waiting_for_the_slot_stops_the_run(tmp_path):
    path = init_db(tmp_path, slots=1)
    clock = Clock()
    sup, loop = build(path, tmp_path, clock=clock)
    sup._owned_slots.add((PERIOD, 0))
    directive_id = _directive(path)
    done = []
    waiting = threading.Thread(target=lambda: done.append(
        _call(sup, path, directive_id, clock=clock, mono=Mono())), daemon=True)
    waiting.start()
    time.sleep(0.3)
    assert not done and _missions(path) == 0

    clock.value = DEADLINE + timedelta(seconds=1)
    _write(path, lambda c: c.execute("UPDATE improve_wave_slots SET status='done'"))
    with sup._gate:
        sup._owned_slots.clear()
        sup._gate.notify_all()
    waiting.join(10)

    assert (done[0].stop_reason, _missions(path)) == ("deadline", 0)


def test_a_clock_that_went_back_refuses_the_run_without_ending_the_directive(tmp_path):
    path, clock, sup, loop, directive_id = _setup(tmp_path)
    clock.value = NOW - timedelta(seconds=1)

    outcome = _call(sup, path, directive_id, clock=clock)

    assert (outcome.stop_reason, _missions(path)) == ("clock_rewound", 0)
    assert _state(path, directive_id) == ("active", None)


def test_the_clock_is_compared_with_the_last_finished_run(tmp_path):
    # 開始より後に終わった回の、終了の時刻と比べる
    path, clock, sup, loop, directive_id = _setup(tmp_path)
    loop.script.append(
        {"run": lambda ctx: setattr(clock, "value", NOW + timedelta(hours=2))})
    _call(sup, path, directive_id, clock=clock, max_runs=1)
    clock.value = NOW + timedelta(hours=1)

    outcome = _call(sup, path, directive_id, clock=clock, max_runs=1)

    assert (outcome.stop_reason, _missions(path)) == ("clock_rewound", 1)


@pytest.mark.parametrize("trigger,count,started", [
    ("manual", 24, False), (None, 24, False), ("manual", 23, True), ("scheduled", 24, True)])
def test_manual_runs_in_the_last_day_are_capped(tmp_path, trigger, count, started):
    path, clock, sup, loop, directive_id = _setup(tmp_path)
    _manual_history(path, count, at=NOW - timedelta(hours=1), trigger=trigger)

    outcome = _call(sup, path, directive_id, clock=clock, max_runs=1)

    assert (outcome.runs == 1) is started
    if not started:
        assert outcome.stop_reason == "daily_limit"
        assert _runs(path, directive_id) == []


def test_runs_older_than_a_day_are_not_counted(tmp_path):
    path, clock, sup, loop, directive_id = _setup(tmp_path)
    _manual_history(path, 24, at=NOW - timedelta(hours=24, seconds=1))
    assert _call(sup, path, directive_id, clock=clock, max_runs=1).runs == 1


def test_cancel_lets_the_running_run_finish_and_blocks_the_next_directive_until_then(tmp_path):
    path, clock, sup, loop, old = _setup(tmp_path)
    seen = []

    def cancel_then_start_another(ctx):
        _write(path, lambda c: store.cancel(c, old, NOW))
        new = _directive(path)
        gate = DirectiveGate(directive_id=new, db_path=path, clock=clock)
        seen.append((new, gate.reserve()))

    loop.script.append({"run": cancel_then_start_another})
    outcome = _call(sup, path, old, clock=clock, max_runs=3)

    new, refused = seen[0]
    assert refused == (None, "improve_running")
    assert (outcome.stop_reason, outcome.runs) == ("cancelled", 1)
    assert [r[0] for r in _runs(path, old)] == ["completed"]
    assert _state(path, old) == ("ended", "cancelled")
    assert _call(sup, path, new, clock=clock, max_runs=1).runs == 1


def test_a_failed_write_transaction_leaves_nothing(tmp_path):
    path = init_db(tmp_path)

    def create_then_fail(conn):
        store.create(conn, objective="指標", deadline_at=DEADLINE, max_runs=1, now=NOW)
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        _write(path, create_then_fail)
    assert _read(path, store.latest) is None


def test_a_run_cut_off_by_the_daemon_stopping_is_interrupted(tmp_path):
    path, clock, sup, loop, directive_id = _setup(
        tmp_path, [{"run": lambda ctx: sup._stop_event.set(), **FAIL}])

    outcome = _call(sup, path, directive_id, clock=clock)

    assert (outcome.stop_reason, outcome.runs) == ("shutdown", 1)
    assert [(state, failure) for state, _, failure in _runs(path, directive_id)] == [
        ("interrupted", "shutdown")]


def test_a_run_that_completed_while_the_daemon_was_stopping_is_not_a_failure(tmp_path):
    path, clock, sup, loop, directive_id = _setup(
        tmp_path, [FAIL, {"run": lambda ctx: sup._stop_event.set()}])

    outcome = _call(sup, path, directive_id, clock=clock)

    assert (outcome.stop_reason, outcome.runs) == ("shutdown", 2)
    assert [state for state, _, _ in _runs(path, directive_id)] == ["failed", "completed"]
    assert _state(path, directive_id) == ("active", None)


def test_only_one_directive_can_be_active(tmp_path):
    path = init_db(tmp_path)
    _directive(path)
    with pytest.raises(sqlite3.IntegrityError):
        _directive(path)


def test_the_sequence_number_grows_on_every_change(tmp_path):
    path = init_db(tmp_path)
    seq = lambda: _read(path, store.seq)  # noqa: E731
    assert seq() == 0
    directive_id = _directive(path)
    assert seq() == 1
    reservation, _ = DirectiveGate(
        directive_id=directive_id, db_path=path, clock=Clock()).reserve()
    assert seq() == 2
    _write(path, lambda c: store.finish_run(
        c, reservation.run_id, state="completed", failure=None, now=NOW))
    assert seq() == 3
    _write(path, lambda c: store.cancel(c, directive_id, NOW))
    assert seq() == 4


def test_checks_and_the_reservation_share_one_write_transaction(tmp_path):
    path = init_db(tmp_path)
    holder, other = db_mod.connect(path), db_mod.connect(path)
    other.execute("PRAGMA busy_timeout=0")
    try:
        with store.transaction(holder):
            # 読んだだけの時点で、他の書込みは割り込めない
            store.latest(holder)
            with pytest.raises(sqlite3.OperationalError):
                other.execute("BEGIN IMMEDIATE")
    finally:
        holder.close()
        other.close()


def test_no_mission_is_created_when_the_reservation_cannot_be_written(tmp_path):
    path, clock, sup, loop, directive_id = _setup(tmp_path)
    _write(path, lambda c: c.execute(
        "CREATE TRIGGER t BEFORE INSERT ON improve_directive_runs "
        "BEGIN SELECT RAISE(ABORT, 'no'); END"))

    outcome = _call(sup, path, directive_id, clock=clock)

    assert (outcome.stop_reason, outcome.runs, _missions(path)) == ("gate_error", 0, 0)
    assert loop.prepared == []


def test_no_next_run_when_the_result_cannot_be_written(tmp_path):
    path, clock, sup, loop, directive_id = _setup(tmp_path)
    _write(path, lambda c: c.execute(
        "CREATE TRIGGER t BEFORE UPDATE ON improve_directive_runs "
        "WHEN NEW.finished_at IS NOT NULL BEGIN SELECT RAISE(ABORT, 'no'); END"))

    outcome = _call(sup, path, directive_id, clock=clock, max_runs=3)

    assert (outcome.stop_reason, outcome.runs, _missions(path)) == ("gate_error", 1, 1)
    again = _call(sup, path, directive_id, clock=clock, max_runs=3)
    assert (again.stop_reason, _missions(path)) == ("improve_running", 1)


def test_a_mission_that_could_not_be_created_still_consumes_the_run(tmp_path):
    path, clock, sup, loop, directive_id = _setup(tmp_path)

    def boom(slot_key):
        raise OSError("no space")

    loop.prepare_hook = boom
    _call(sup, path, directive_id, clock=clock, max_runs=1)

    assert _runs(path, directive_id) == [("failed", None, "mission_not_started")]


@pytest.mark.parametrize("point", ["reserved", "mission_created", "before_result"])
def test_a_run_cut_off_by_a_restart_is_recorded_as_interrupted(tmp_path, point):
    path, clock, sup, loop, directive_id = _setup(tmp_path, max_runs=6)

    class Died(BaseException):
        pass

    def die(*_args, **_kwargs):
        raise Died()

    if point == "reserved":
        loop.prepare_hook = die
    elif point == "mission_created":
        loop.script.append({"run_error": Died()})
    else:
        loop.script.append({})
    gate = DirectiveGate(directive_id=directive_id, db_path=path, clock=clock)
    if point == "before_result":
        gate.finish = die
    with pytest.raises(Died):
        sup.submit_repeat(duration_sec=None, max_runs=3, comment_holder=None,
                          on_progress=lambda patch: None, cancel_event=threading.Event(),
                          monotonic=Mono(), gate=gate)
    before = _missions(path)

    recovered = _read(path, lambda c: store.recover(c, NOW + timedelta(minutes=5)))

    (state, mission_id, failure), = _runs(path, directive_id)
    assert (recovered, state, failure) == (1, "interrupted", "interrupted")
    assert (mission_id is None) is (point == "reserved")
    assert _missions(path) == before
    assert _state(path, directive_id) == ("active", None)
    assert _read(path, lambda c: store.consecutive_failures(c, directive_id)) == 1


def test_two_interrupted_runs_end_the_directive(tmp_path):
    path = init_db(tmp_path)
    directive_id = _directive(path)
    for minute in (1, 2):
        clock = Clock(NOW + timedelta(minutes=minute))
        DirectiveGate(directive_id=directive_id, db_path=path, clock=clock).reserve()
        _read(path, lambda c: store.recover(c, clock.now()))
    assert _state(path, directive_id) == ("ended", "consecutive_failures")


def test_the_tables_are_added_to_an_existing_database(tmp_path):
    path = init_db(tmp_path)
    conn = db_mod.connect(path)
    conn.executescript("DROP TABLE improve_directive_runs; DROP TABLE improve_directives;")
    db_mod.init_db(conn)
    conn.close()
    assert _directive(path) == 1


def test_a_call_without_a_gate_leaves_the_directive_tables_alone(tmp_path):
    path, clock, sup, loop, directive_id = _setup(tmp_path)
    sup.submit_repeat(duration_sec=None, max_runs=1, comment_holder=None,
                      on_progress=lambda patch: None, cancel_event=threading.Event())
    assert _runs(path, directive_id) == []


def test_start_and_finish_events_carry_what_is_left_of_the_directive(tmp_path):
    path = init_db(tmp_path)
    clock = Clock()
    sup, loop = build(path, tmp_path, clock=clock, emit=True)
    directive_id = _directive(path, max_runs=3)

    _call(sup, path, directive_id, clock=clock, max_runs=1)

    rows = _read(path, lambda c: c.execute(
        "SELECT fields_json FROM ops_events WHERE code='improve_run_changed' "
        "ORDER BY id").fetchall())
    import json
    fields = [json.loads(r[0]) for r in rows]
    assert [f["state"] for f in fields] == ["started", "finished"]
    for item in fields:
        assert item["directive_remaining_runs"] == 2
        assert item["directive_deadline_epoch"] == int(DEADLINE.timestamp())
