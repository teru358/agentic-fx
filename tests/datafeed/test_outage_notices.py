"""通知の記録 (datafeed_outage_notices)・要求の契約・終端結果の永続化。

時刻はすべて実時刻 (UTC) の例で固定する。期待値は設計の表から手で書いた値。
"""
import logging
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.core.contracts import Bar
from agentic_fx.datafeed.outage import IngestTickReport, OutageStateMachine
from agentic_fx.store import orders
from agentic_fx.store.db import connect, init_db
from agentic_fx.store.ohlcv import upsert_cache_bars

PAIR = "USDJPY"
KEY = (PAIR, "1m")
UTC = timezone.utc
WED = datetime(2026, 9, 30, 10, 0, tzinfo=UTC)
WIDTHS = {"1m": timedelta(minutes=1)}


def _rig(tmp_path, **kw):
    conn = connect(tmp_path / "notices.db")
    init_db(conn)
    machine = OutageStateMachine(conn, hard_keys=frozenset({KEY}), interval_widths=WIDTHS,
                                 grace=timedelta(seconds=30), storage_source="mt5-live", **kw)
    return conn, machine


def _bar(conn, at):
    upsert_cache_bars(conn, [Bar(PAIR, "1m", at, 1, 1, 1, 1, 1)], source="mt5-live")
    conn.commit()


def _report(*, failed=False, empty=False):
    if failed:
        return IngestTickReport(attempted=frozenset({KEY}), succeeded=frozenset(),
                                failed=frozenset({(KEY, "ConnectError")}),
                                deferred=frozenset(), empty=frozenset())
    return IngestTickReport(attempted=frozenset({KEY}), succeeded=frozenset({KEY}),
                            failed=frozenset(), deferred=frozenset(),
                            empty=frozenset({KEY}) if empty else frozenset())


def _tick(conn, machine, now, *, failed=False, empty=False, fresh=True):
    if fresh:
        _bar(conn, now - timedelta(minutes=2))
    return machine.observe(now, _report(failed=failed, empty=empty))


def _open_position(conn, at):
    # 保護条件が読める建玉 (損切りは足の価格 1.0 より遠い): 停止中に届く足が接触と判定されない
    orders.insert(conn, pair=PAIR, direction="long", entry_type="market", horizon="swing",
                  status="open", now=at, filled_at=at.isoformat(), stop_loss=0.5)
    conn.commit()


def _notices(conn):
    return [(r["epoch"], r["notice_state"], r["request_key"]) for r in conn.execute(
        "SELECT epoch, notice_state, request_key FROM datafeed_outage_notices "
        "ORDER BY occurred_at, rowid")]


def _states(conn):
    return [n[1] for n in _notices(conn)]


def _set(conn, machine, **cols):
    # 行の作成時刻は最初の tick より前 (同じ now の観測を二重に数えない)
    machine._ensure_row(WED - timedelta(minutes=1))
    sets = ", ".join(f"{k}=?" for k in cols)
    conn.execute(f"UPDATE datafeed_outage_state SET {sets} WHERE id=1", tuple(cols.values()))
    conn.commit()


# ---- 要求の契約 --------------------------------------------------------


# ---- 終端結果 ----------------------------------------------------------


# ---- 停止・待ち・復帰の記録 --------------------------------------------

def test_long_stop_records_once_per_episode(tmp_path):
    conn, machine = _rig(tmp_path)
    _set(conn, machine, state="ready", epoch=4)
    for minute in range(33):
        _tick(conn, machine, WED + timedelta(minutes=minute), failed=True)
    assert _notices(conn) == [(5, "stopped", "")]


def test_a_flat_healthy_recovery_is_not_a_wait_even_with_a_pending_flag(tmp_path):
    conn, machine = _rig(tmp_path)
    _set(conn, machine, state="stopped", epoch=9, pending_human_confirmation=1)
    for minute in range(3):
        _tick(conn, machine, WED + timedelta(minutes=minute))
    assert machine.state == "ready"
    assert _notices(conn) == []


def test_stable_recovery_after_stop_record_adds_resumption(tmp_path):
    conn, machine = _rig(tmp_path)
    _set(conn, machine, state="stopped", epoch=5, entered_degraded_at=WED.isoformat())
    machine._record_notices(5, WED, [("stopped", "")])
    for minute in range(6):
        assert _tick(conn, machine, WED + timedelta(minutes=minute)) == "ready"
    assert _notices(conn) == [(5, "stopped", ""), (5, "resumed", "")]


def test_a_restricted_only_recovery_records_nothing(tmp_path):
    conn, machine = _rig(tmp_path)
    _set(conn, machine, state="ready", epoch=4)
    _bar(conn, WED - timedelta(minutes=10))
    assert machine.observe(WED, _report()) == "stopped"
    for minute in range(1, 4):
        _tick(conn, machine, WED + timedelta(minutes=minute))
    assert machine.state == "ready"
    assert _notices(conn) == []


# ---- 記録の失敗の隔離 --------------------------------------------------

def test_a_notice_write_failure_neither_fails_the_observation_nor_stops_the_state(tmp_path, caplog):
    conn, machine = _rig(tmp_path)
    _set(conn, machine, state="ready", epoch=4)
    conn.execute("DROP TABLE datafeed_outage_notices")
    conn.commit()
    with caplog.at_level(logging.WARNING):
        for minute in range(32):
            _tick(conn, machine, WED + timedelta(minutes=minute), failed=True)
    assert machine.state == "stopped"
    assert machine.status()["confirmed"] == 0
    assert machine._observe_failed is False
    assert "datafeed_notice_deferred" in caplog.text
    assert not conn.in_transaction


def test_a_duplicate_notice_key_is_a_no_op(tmp_path):
    conn, machine = _rig(tmp_path)
    _set(conn, machine, state="ready", epoch=4)
    machine._record_notices(4, WED, [("stopped", ""), ("stopped", "")])
    machine._record_notices(4, WED + timedelta(minutes=1), [("stopped", "")])
    rows = conn.execute("SELECT occurred_at FROM datafeed_outage_notices").fetchall()
    assert [r["occurred_at"] for r in rows] == [WED.isoformat()]


# ---- epoch 66 の実際の時系列 -------------------------------------------


# ---- 置換と消費の競合 --------------------------------------------------


# ---- 記録の取りこぼし ----------------------------------------------------

class _BrokenActivity:
    def write(self, *args, **kwargs):
        raise OSError("activity unavailable")


def test_failing_activity_does_not_skip_notice_record(tmp_path):
    class BrokenActivity:
        def write(self, *args):
            raise RuntimeError("activity failed")
    conn, machine = _rig(tmp_path, activity=BrokenActivity())
    _set(conn, machine, state="ready", epoch=5,
         ready_since=(WED - timedelta(minutes=1)).isoformat(),
         entered_degraded_at=(WED - timedelta(minutes=30)).isoformat())
    with pytest.raises(RuntimeError, match="activity failed"):
        _tick(conn, machine, WED, failed=True)
    assert _notices(conn) == [(5, "stopped", "")]
    assert machine.state == "stopped"
    assert machine._observe_failed is False


def test_failed_notice_write_is_retried_next_tick(tmp_path, monkeypatch):
    conn, machine = _rig(tmp_path)
    original = machine._write_notices
    monkeypatch.setattr(machine, "_write_notices", lambda *args: False)
    machine._record_notices(4, WED, [("stopped", "")])
    assert _notices(conn) == []
    monkeypatch.setattr(machine, "_write_notices", original)
    _tick(conn, machine, WED)
    assert _notices(conn) == [(4, "stopped", "")]


def test_pending_notices_are_bounded_and_the_oldest_are_dropped(tmp_path, caplog):
    conn, machine = _rig(tmp_path)
    _set(conn, machine, state="ready", epoch=4)
    conn.execute("DROP TABLE datafeed_outage_notices")
    conn.commit()
    with caplog.at_level(logging.WARNING):
        for epoch in range(100, 170):
            machine._record_notices(epoch, WED, [("stopped", "")])
    assert sum(len(entries) for _e, _t, entries in machine._pending_notices) == 64
    assert machine._pending_notices[0][0] == 106
    assert "datafeed_notice_dropped" in caplog.text


def test_a_lock_failure_of_the_first_write_is_retried(tmp_path):
    conn, machine = _rig(tmp_path)
    _set(conn, machine, state="ready", epoch=4)
    conn.execute("PRAGMA busy_timeout=0")
    other = connect(tmp_path / "notices.db")
    other.execute("BEGIN IMMEDIATE")
    machine._record_notices(7, WED, [("stopped", "")])
    other.rollback()
    assert _notices(conn) == []
    _tick(conn, machine, WED + timedelta(minutes=1))
    assert _notices(conn) == [(7, "stopped", "")]


# ---- 保留の再試行の位置と量 ----------------------------------------------

@pytest.mark.parametrize("table_present", [True, False])
def test_a_pending_retry_never_commits_or_rolls_back_the_callers_transaction(tmp_path, table_present):
    conn, machine = _rig(tmp_path)
    _set(conn, machine, state="ready", epoch=4)
    conn.execute("DROP TABLE datafeed_outage_notices")
    conn.commit()
    machine._record_notices(9, WED, [("stopped", "")])
    assert len(machine._pending_notices) == 1
    if table_present:
        init_db(conn)
    conn.execute("UPDATE datafeed_outage_state SET updated_at='caller-marker' WHERE id=1")
    with pytest.raises(RuntimeError):
        machine.observe(WED, _report())
    assert conn.in_transaction
    assert conn.execute("SELECT updated_at FROM datafeed_outage_state").fetchone()[0] == "caller-marker"
    other = connect(tmp_path / "notices.db")
    assert other.execute("SELECT updated_at FROM datafeed_outage_state").fetchone()[0] != "caller-marker"
    assert len(machine._pending_notices) == 1
    conn.rollback()


def test_a_pending_retry_stops_at_the_first_failure(tmp_path):
    conn, machine = _rig(tmp_path)
    _set(conn, machine, state="ready", epoch=4)
    machine._pending_notices = [(100 + n, WED, [("stopped", "")]) for n in range(64)]
    calls = []

    def failing(epoch, now, entries):
        calls.append(epoch)
        return False

    machine._write_notices = failing
    _tick(conn, machine, WED)
    assert calls == [100]
    assert len(machine._pending_notices) == 64
    assert [item[0] for item in machine._pending_notices] == list(range(100, 164))


def test_a_pending_retry_runs_after_the_closed_market_path_too(tmp_path):
    conn, machine = _rig(tmp_path)
    _set(conn, machine, state="ready", epoch=4)
    conn.execute("DROP TABLE datafeed_outage_notices")
    conn.commit()
    machine._record_notices(9, WED, [("stopped", "")])
    init_db(conn)
    saturday = datetime(2026, 10, 3, 12, 0, tzinfo=UTC)
    machine.observe(saturday, _report())
    assert _notices(conn) == [(9, "stopped", "")]
