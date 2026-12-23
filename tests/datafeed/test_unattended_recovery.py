from datetime import datetime, timedelta, timezone
import pytest

from agentic_fx.datafeed.outage import OutageStateMachine
from tests.datafeed.test_outage_transitions import _rig, _fresh, _report, _open_position, KEY, WIDTHS, GRACE

NOW = datetime(2026, 11, 18, 10, tzinfo=timezone.utc)


@pytest.mark.parametrize("state", ["ready", "stopped", "starting", "restricted", "degraded"])
@pytest.mark.parametrize("kind", ["healthy", "stalled", "failed", "empty", "unreadable"])
@pytest.mark.parametrize("exposure", [False, True])
@pytest.mark.parametrize("session", ["open", "closed", "monday"])
def test_observation_table(tmp_path, monkeypatch, state, kind, exposure, session):
    now = {"open": NOW, "closed": datetime(2026, 11, 21, 12, tzinfo=timezone.utc),
           "monday": datetime(2026, 11, 22, 22, 3, tzinfo=timezone.utc)}[session]
    conn, machine = _rig(tmp_path, startup_recovery=state == "starting")
    machine._ensure_row(now)
    conn.execute("UPDATE datafeed_outage_state SET state=?, epoch=5", ("ready" if state == "starting" else state,))
    conn.commit()
    if exposure:
        _open_position(conn, now - timedelta(hours=1))
    _fresh(conn, now - timedelta(minutes=10) if kind == "stalled" else now)
    if kind == "unreadable":
        monkeypatch.setattr("agentic_fx.store.outage_facts.load_key_facts", lambda *_: (_ for _ in ()).throw(RuntimeError()))
    report = _report(ok=() if kind == "failed" else (KEY,),
                     failed=(KEY,) if kind == "failed" else (), empty=(KEY,) if kind == "empty" else ())
    want = ("ready" if state == "ready" else "stopped") if session == "closed" else (
        "ready" if kind == "healthy" else "stopped")
    assert machine.observe(now, report) == want
    assert machine.state_from(conn) == want
    if session != "closed":
        assert conn.execute("SELECT state FROM datafeed_outage_state").fetchone()[0] == want
    assert conn.execute("SELECT count(*) FROM datafeed_outage_gap").fetchone()[0] == 0


def notices(conn):
    return [tuple(r) for r in conn.execute("SELECT epoch, notice_state, request_key FROM datafeed_outage_notices ORDER BY occurred_at")]


def test_nine_bad_one_good_cycles_notify_once(tmp_path):
    conn, machine = _rig(tmp_path)
    _open_position(conn, NOW - timedelta(hours=1))
    for minute in range(51):
        now = NOW + timedelta(minutes=minute)
        _fresh(conn, now)
        machine.observe(now, _report(ok=(KEY,) if minute % 10 == 9 else (),
                                     failed=() if minute % 10 == 9 else (KEY,)))
    assert notices(conn) == [(1, "stopped", "")]


def test_short_stop_remains_silent_after_stable_recovery(tmp_path):
    conn, machine = _rig(tmp_path)
    for minute in range(9):
        now = NOW + timedelta(minutes=minute)
        _fresh(conn, now)
        machine.observe(now, _report(ok=() if minute == 0 else (KEY,), failed=(KEY,) if minute == 0 else ()))
    assert notices(conn) == []


@pytest.mark.parametrize("seconds", [299, 300, 301])
def test_restart_waits_one_observe_before_resumed_notice(tmp_path, seconds):
    conn, machine = _rig(tmp_path)
    machine._ensure_row(NOW)
    conn.execute("UPDATE datafeed_outage_state SET epoch=5, ready_since=?, entered_degraded_at=?",
                 (NOW.isoformat(), (NOW - timedelta(minutes=30)).isoformat()))
    conn.execute("INSERT INTO datafeed_outage_notices VALUES (5, 'awaiting_resume', '', ?, NULL)", (NOW.isoformat(),))
    conn.commit()
    restarted = OutageStateMachine(conn, hard_keys={KEY}, interval_widths=WIDTHS,
        grace=GRACE, storage_source="mt5-live", startup_recovery=True)
    at = NOW + timedelta(seconds=seconds)
    _fresh(conn, at)
    restarted.observe(at, _report())
    assert len(notices(conn)) == 1
    at += timedelta(minutes=1)
    _fresh(conn, at)
    restarted.observe(at, _report())
    assert notices(conn)[-1] == (5, "resumed", "")


def test_pending_stop_write_is_retried_and_enables_resumed(tmp_path, monkeypatch):
    conn, machine = _rig(tmp_path)
    _open_position(conn, NOW)
    original = machine._write_notices
    monkeypatch.setattr(machine, "_write_notices", lambda *args: False)
    for minute in range(12):
        machine.observe(NOW + timedelta(minutes=minute), _report(ok=(), failed=(KEY,)))
    assert len(machine._pending_notices) == 1
    monkeypatch.setattr(machine, "_write_notices", original)
    for minute in range(12, 18):
        now = NOW + timedelta(minutes=minute)
        _fresh(conn, now)
        machine.observe(now, _report())
    assert notices(conn) == [(1, "stopped", ""), (1, "resumed", "")]


def test_failed_observe_restarts_the_stable_recovery_clock(tmp_path, monkeypatch):
    conn, machine = _rig(tmp_path)
    machine._ensure_row(NOW)
    conn.execute("UPDATE datafeed_outage_state SET epoch=5, ready_since=?, entered_degraded_at=?",
                 (NOW.isoformat(), (NOW - timedelta(minutes=30)).isoformat()))
    conn.execute("INSERT INTO datafeed_outage_notices VALUES (5, 'stopped', '', ?, NULL)", (NOW.isoformat(),))
    conn.commit()
    machine.observe(NOW, _report())
    original = machine._save_state
    monkeypatch.setattr(machine, "_save_state", lambda **kw: (_ for _ in ()).throw(RuntimeError()))
    _fresh(conn, NOW + timedelta(minutes=4))
    with pytest.raises(RuntimeError):
        machine.observe(NOW + timedelta(minutes=4), _report())
    monkeypatch.setattr(machine, "_save_state", original)
    for minute in range(5, 10):
        now = NOW + timedelta(minutes=minute)
        _fresh(conn, now)
        machine.observe(now, _report())
        assert notices(conn) == [(5, "stopped", "")]
    _fresh(conn, NOW + timedelta(minutes=10))
    machine.observe(NOW + timedelta(minutes=10), _report())
    assert notices(conn)[-1] == (5, "resumed", "")


def test_unreadable_first_facts_do_not_forget_a_persisted_upper_failure(tmp_path, monkeypatch):
    from tests.datafeed.test_outage_transitions import _rig_with_15m, _fresh_both, _only_1m, _report, KEY_15M
    conn, machine = _rig_with_15m(tmp_path)
    _fresh_both(conn, NOW)
    machine.observe(NOW, _report(ok=(KEY,), failed=(KEY_15M,)))
    restarted = OutageStateMachine(conn, hard_keys=machine.hard_keys, interval_widths=machine.interval_widths,
        grace=machine.grace, storage_source=machine.storage_source)
    from agentic_fx.store import outage_facts
    original = outage_facts.load_key_facts
    monkeypatch.setattr(outage_facts, "load_key_facts", lambda *a: (_ for _ in ()).throw(RuntimeError()))
    assert restarted.observe(NOW, _only_1m()) == "stopped"
    monkeypatch.setattr(outage_facts, "load_key_facts", original)
    assert restarted.observe(NOW, _only_1m()) == "stopped"


def test_status_keeps_the_upper_failure_reason_until_success_after_restart(tmp_path):
    from tests.datafeed.test_outage_transitions import _rig_with_15m, _fresh_both, _only_1m, KEY_15M
    conn, machine = _rig_with_15m(tmp_path)
    _fresh_both(conn, NOW)
    machine.observe(NOW, _report(ok=(KEY,), failed=(KEY_15M,)))
    restarted = OutageStateMachine(conn, hard_keys=machine.hard_keys, interval_widths=machine.interval_widths,
        grace=machine.grace, storage_source=machine.storage_source)
    assert restarted.observe(NOW, _only_1m()) == "stopped"
    assert {"pair": "USDJPY", "interval": "15m", "reason": "failed"} in restarted.guidance_snapshot(NOW)["problems"]


@pytest.mark.parametrize("deferred", [False, True])
def test_recovery_requires_a_current_nonempty_one_minute_success(tmp_path, deferred):
    from dataclasses import replace
    from agentic_fx.datafeed.outage import EMPTY_REPORT
    conn, machine = _rig(tmp_path)
    machine.observe(NOW, _report(ok=(), failed=(KEY,)))
    _fresh(conn, NOW)
    report = replace(EMPTY_REPORT, deferred=frozenset({KEY}) if deferred else frozenset())
    assert machine.observe(NOW, report) == "stopped"
    assert machine.observe(NOW, _report()) == "ready"


def test_unreadable_state_is_retried_every_tick_with_spaced_activity(tmp_path, monkeypatch):
    from agentic_fx.activity import ActivityLog
    from agentic_fx.store import outage_facts
    activity = ActivityLog(tmp_path / "activity.log")
    conn, machine = _rig(tmp_path, activity=activity)
    original = outage_facts.load_key_facts
    attempts = []
    def broken(*args):
        attempts.append(1)
        raise RuntimeError("facts unavailable")
    monkeypatch.setattr(outage_facts, "load_key_facts", broken)
    for minute in range(9):
        assert machine.observe(NOW + timedelta(minutes=minute), _report()) == "stopped"
    assert len(attempts) == 9
    assert sum("\tdatafeed_state_unreadable\t" in line for line in activity.tail(100)) == 4
    monkeypatch.setattr(outage_facts, "load_key_facts", original)
    _fresh(conn, NOW + timedelta(minutes=9))
    machine.observe(NOW + timedelta(minutes=9), _report())
    monkeypatch.setattr(outage_facts, "load_key_facts", broken)
    machine.observe(NOW + timedelta(minutes=9), _report())
    assert sum("\tdatafeed_state_unreadable\t" in line for line in activity.tail(100)) == 5


def test_public_state_reads_stop_when_the_row_cannot_be_read(tmp_path, monkeypatch):
    conn, machine = _rig(tmp_path)
    monkeypatch.setattr(machine, "_load_row", lambda **kw: (_ for _ in ()).throw(RuntimeError("unreadable")))
    assert machine.state == "stopped"
    assert machine.state_from(conn) == "stopped"


def test_retired_tables_flags_and_requests_do_not_block_or_change_recovery(tmp_path):
    conn, machine = _rig(tmp_path)
    machine._ensure_row(NOW)
    _open_position(conn, NOW - timedelta(hours=1))
    conn.execute("DROP TABLE datafeed_outage_contacts")
    conn.execute("DROP TABLE datafeed_outage_gap")
    conn.execute("UPDATE datafeed_outage_state SET state='degraded', epoch=5, confirmed=1, "
        "pending_human_confirmation=1, migration_confirmation_pending=1, ready_streak=99, "
        "auto_healthy=0, manual_healthy=0, resume_requested_at=?, resume_acknowledge=1", (NOW.isoformat(),))
    conn.commit()
    _fresh(conn, NOW)
    assert machine.observe(NOW, _report()) == "ready"
    row = machine.status()
    assert row["epoch"] == 5
    assert row["resume_requested_at"] == NOW.isoformat()
    assert row["resume_last_result"] is None
    assert row["pending_human_confirmation"] == row["migration_confirmation_pending"] == row["ready_streak"] == 0


@pytest.mark.parametrize("status, minutes", [("open", 10), ("not_a_known_status", 10), ("closed", 30)])
def test_an_order_of_unknown_status_counts_as_exposure(tmp_path, status, minutes):
    conn, machine = _rig(tmp_path)
    _open_position(conn, NOW - timedelta(hours=1))
    conn.execute("UPDATE orders SET status=?", (status,))
    conn.commit()
    for minute in range(minutes + 1):
        assert notices(conn) == []
        now = NOW + timedelta(minutes=minute)
        _fresh(conn, now)
        machine.observe(now, _report(ok=(), failed=(KEY,)))
    assert notices(conn) == [(1, "stopped", "")]


@pytest.mark.parametrize("minutes, expected", [(9, []), (10, [(1, "stopped", "")])])
def test_a_long_stop_that_could_not_be_saved_is_noticed_on_recovery(tmp_path, monkeypatch, minutes, expected):
    conn, machine = _rig(tmp_path)
    _open_position(conn, NOW - timedelta(hours=1))
    _fresh(conn, NOW)
    machine.observe(NOW, _report())
    first_failure = NOW + timedelta(minutes=10)
    with monkeypatch.context() as m:
        m.setattr(machine, "_save_state", lambda **kw: (_ for _ in ()).throw(RuntimeError()))
        for minute in range(minutes):
            with pytest.raises(RuntimeError):
                machine.observe(first_failure + timedelta(minutes=minute), _report())
    at = first_failure + timedelta(minutes=minutes)
    _fresh(conn, at)
    assert machine.observe(at, _report()) == "ready"
    assert notices(conn) == expected
    for minute in range(1, 7):
        _fresh(conn, at + timedelta(minutes=minute))
        machine.observe(at + timedelta(minutes=minute), _report())
    assert notices(conn) == expected + ([(1, "resumed", "")] if expected else [])


def test_an_old_restricted_row_starts_at_its_own_time_not_at_an_older_stop(tmp_path):
    from agentic_fx.ops import datafeed_notices
    conn, machine = _rig(tmp_path)
    machine._ensure_row(NOW)
    began = NOW - timedelta(minutes=2)
    conn.execute("UPDATE datafeed_outage_state SET state='restricted', epoch=5, restricted_since=?, "
                 "entered_degraded_at=?", (began.isoformat(), (NOW - timedelta(days=5)).isoformat()))
    conn.commit()
    _open_position(conn, NOW - timedelta(hours=1))
    assert machine.guidance_snapshot(NOW)["stopped_since"] == began.isoformat()
    assert datafeed_notices.snapshot_target(conn, NOW) is None
    machine.observe(NOW, _report(ok=(), failed=(KEY,)))
    assert notices(conn) == []
    machine.observe(began + timedelta(minutes=10), _report(ok=(), failed=(KEY,)))
    assert notices(conn) == [(5, "stopped", "")]


@pytest.mark.parametrize("exposure, minutes", [(True, 10), (False, 30)])
@pytest.mark.parametrize("early", [True, False])
def test_a_stop_that_recovers_at_the_threshold_is_noticed(tmp_path, exposure, minutes, early):
    conn, machine = _rig(tmp_path)
    if exposure:
        _open_position(conn, NOW - timedelta(hours=1))
    machine.observe(NOW, _report(ok=(), failed=(KEY,)))
    at = NOW + timedelta(minutes=minutes) - timedelta(seconds=1 if early else 0)
    _fresh(conn, at)
    assert machine.observe(at, _report()) == "ready"
    assert notices(conn) == ([] if early else [(1, "stopped", "")])


def test_the_notice_of_a_recovered_stop_survives_a_crash_right_after_the_commit(tmp_path, monkeypatch):
    conn, machine = _rig(tmp_path)
    _open_position(conn, NOW - timedelta(hours=1))
    machine.observe(NOW, _report(ok=(), failed=(KEY,)))

    class Crash(BaseException):
        pass

    def crash(*_a):
        raise Crash

    monkeypatch.setattr(machine, "_record_notices", crash)
    at = NOW + timedelta(minutes=10)
    _fresh(conn, at)
    with pytest.raises(Crash):
        machine.observe(at, _report())
    assert machine.status()["state"] == "ready"
    assert notices(conn) == [(1, "stopped", "")]


def test_a_failed_notice_does_not_block_the_recovery_and_is_written_later(tmp_path, monkeypatch):
    conn, machine = _rig(tmp_path)
    _open_position(conn, NOW - timedelta(hours=1))
    machine.observe(NOW, _report(ok=(), failed=(KEY,)))
    with monkeypatch.context() as m:
        m.setattr(machine, "_insert_notices", lambda *_a: (_ for _ in ()).throw(RuntimeError()))
        at = NOW + timedelta(minutes=10)
        _fresh(conn, at)
        assert machine.observe(at, _report()) == "ready"
    assert notices(conn) == [] and not conn.in_transaction
    _fresh(conn, at + timedelta(minutes=1))
    machine.observe(at + timedelta(minutes=1), _report())
    assert notices(conn) == [(1, "stopped", "")]
