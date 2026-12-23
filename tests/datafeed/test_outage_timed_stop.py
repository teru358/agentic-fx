import logging
from datetime import datetime, timedelta, timezone

from agentic_fx.datafeed.outage import OutageStateMachine

from .test_outage_notices import KEY, WED, WIDTHS, _rig, _set, _states, _tick, _open_position

UTC = timezone.utc
FRI_CLOSE = datetime(2026, 10, 2, 20, 56, tzinfo=UTC)   # 金曜、閉場の 4 分前
SUN_OPEN = datetime(2026, 10, 4, 21, 0, tzinfo=UTC)     # 日曜の開場


def _alternate(conn, machine, start, count, *, first_failed=True):
    seen = []
    _open_position(conn, start - timedelta(hours=1))
    for index in range(count):
        failed = True
        _tick(conn, machine, start + timedelta(minutes=index), failed=failed)
        seen.append(_states(conn))
    return seen


def _fresh_machine(conn):
    machine = OutageStateMachine(conn, hard_keys=frozenset({KEY}), interval_widths=WIDTHS,
                                 grace=timedelta(seconds=30), storage_source="mt5-live")
    return machine


def test_the_time_condition_counts_open_minutes_and_skips_the_weekend(tmp_path):
    conn, machine = _rig(tmp_path)
    _set(conn, machine, state="stopped", epoch=3, entered_degraded_at=FRI_CLOSE.isoformat())
    _tick(conn, machine, datetime(2026, 10, 3, 12, 0, tzinfo=UTC), failed=True)  # 土曜: 休場
    assert _states(conn) == []
    seen = _alternate(conn, machine, SUN_OPEN + timedelta(minutes=1), 6)
    # 金曜の開場 4 分 + 日曜 21:01〜 の開場分。日曜 21:05 までは 9 分、21:06 で 10 分
    assert seen[:5] == [[]] * 5
    assert seen[5] == ["stopped"]


def test_a_restart_does_not_restart_the_open_time(tmp_path):
    conn, machine = _rig(tmp_path)
    _set(conn, machine, state="stopped", epoch=3, entered_degraded_at=WED.isoformat())
    assert _alternate(conn, machine, WED + timedelta(minutes=1), 5)[-1] == []
    restarted = _fresh_machine(conn)
    seen = _alternate(conn, restarted, WED + timedelta(minutes=6), 5, first_failed=False)
    assert seen[:4] == [[]] * 4 and seen[4] == ["stopped"]


def test_no_stop_is_recorded_when_the_state_came_back_to_ready_first(tmp_path):
    conn, machine = _rig(tmp_path)
    _set(conn, machine, state="stopped", epoch=3, entered_degraded_at=WED.isoformat())
    for minute in range(1, 16):
        _tick(conn, machine, WED + timedelta(minutes=minute))
    assert machine.state == "ready"
    assert _states(conn) == []


def test_a_recovery_after_the_time_stop_records_the_resumption(tmp_path):
    conn, machine = _rig(tmp_path)
    _set(conn, machine, state="stopped", epoch=3, entered_degraded_at=WED.isoformat())
    _alternate(conn, machine, WED + timedelta(minutes=1), 10)
    assert _states(conn) == ["stopped"]
    for minute in range(11, 17):
        _tick(conn, machine, WED + timedelta(minutes=minute))
    assert machine.state == "ready"
    assert _states(conn) == ["stopped", "resumed"]


def test_a_recovery_without_any_stop_or_wait_record_stays_silent(tmp_path):
    conn, machine = _rig(tmp_path)
    _set(conn, machine, state="stopped", epoch=3, entered_degraded_at=WED.isoformat())
    for minute in range(1, 5):
        _tick(conn, machine, WED + timedelta(minutes=minute))
    assert machine.state == "ready" and _states(conn) == []


def test_a_broken_notice_table_never_fails_the_observation(tmp_path, caplog):
    conn, machine = _rig(tmp_path)
    _set(conn, machine, state="stopped", epoch=3, entered_degraded_at=WED.isoformat())
    _open_position(conn, WED)
    conn.execute("DROP TABLE datafeed_outage_notices")
    conn.commit()
    with caplog.at_level(logging.WARNING):
        for index in range(12):
            _tick(conn, machine, WED + timedelta(minutes=1 + index), failed=True)
    assert machine.state == "stopped"
    assert machine._observe_failed is False
    assert any(r.getMessage() == "datafeed_notice_deferred" for r in caplog.records)


def test_the_time_condition_does_not_touch_the_stop_decision_itself(tmp_path):
    conn, machine = _rig(tmp_path)
    _set(conn, machine, state="stopped", epoch=3, entered_degraded_at=WED.isoformat(),
         pending_human_confirmation=1)
    before = machine.status()
    _alternate(conn, machine, WED + timedelta(minutes=1), 12)
    after = machine.status()
    assert after["state"] == "stopped" and after["epoch"] == 3
    assert after["pending_human_confirmation"] == 0


def _block_notice_writes(conn):
    conn.execute("CREATE TRIGGER block_notice BEFORE INSERT ON datafeed_outage_notices "
                 "BEGIN SELECT RAISE(ABORT,'blocked'); END")
    conn.commit()


def _unblock_notice_writes(conn):
    conn.execute("DROP TRIGGER block_notice")
    conn.commit()


def test_a_recovery_counts_a_stop_that_is_still_queued_and_records_the_resumption(tmp_path):
    conn, machine = _rig(tmp_path)
    _set(conn, machine, state="stopped", epoch=3, entered_degraded_at=WED.isoformat())
    _block_notice_writes(conn)
    _alternate(conn, machine, WED + timedelta(minutes=1), 10)       # 停止の記録が失敗して保留
    assert _pending_states(machine) == ["stopped"]
    for minute in range(11, 17):
        _tick(conn, machine, WED + timedelta(minutes=minute))       # 自動復帰
    assert machine.state == "ready"
    _unblock_notice_writes(conn)
    _tick(conn, machine, WED + timedelta(minutes=17))
    assert _states(conn) == ["stopped", "resumed"]


def _pending_states(machine):
    return [state for _e, _t, entries in machine._pending_notices for state, _k in entries]
