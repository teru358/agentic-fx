from datetime import datetime, timedelta, timezone


import pytest

from agentic_fx.activity import ActivityLog
from agentic_fx.core.contracts import Bar
from agentic_fx.datafeed.outage import IngestTickReport, OutageStateMachine
from agentic_fx.store import orders
from agentic_fx.store.db import connect, init_db
from agentic_fx.store.ohlcv import upsert_cache_bars

PAIR = "USDJPY"
KEY = (PAIR, "1m")
UTC = timezone.utc
NOW = datetime(2026, 9, 30, 10, 0, tzinfo=UTC)
GRACE = timedelta(seconds=30)
WIDTHS = {"1m": timedelta(minutes=1)}


def _rig(tmp_path, *, hard_keys=frozenset({KEY}), activity=None, **kw):
    conn = connect(tmp_path / "outage.db")
    init_db(conn)
    machine = OutageStateMachine(conn, hard_keys=hard_keys, interval_widths=WIDTHS,
                                 grace=GRACE, storage_source="mt5-live",
                                 activity=activity, **kw)
    return conn, machine


def _seed_bar(conn, bar_time, pair=PAIR):
    upsert_cache_bars(conn, [Bar(pair, "1m", bar_time, 1, 1, 1, 1, 1)], source="mt5-live")
    conn.commit()


def _fresh(conn, now, pair=PAIR):
    """now の時点で停滞していない (直近の確定足がある) 状態にする。"""
    _seed_bar(conn, now - timedelta(minutes=2), pair)


def _report(*, ok=(KEY,), empty=(), failed=()):
    return IngestTickReport(
        attempted=frozenset(ok) | frozenset(failed), succeeded=frozenset(ok),
        failed=frozenset((k, "ConnectError") for k in failed),
        deferred=frozenset(), empty=frozenset(empty))


def _put_state(conn, machine, state, *, deadline=None, pending=0, streak=0, epoch=5):
    # 行の作成時刻は最初の tick より前 (同じ now の観測を二重に数えない)
    machine._ensure_row(NOW - timedelta(minutes=1))
    since = (deadline - timedelta(seconds=1800)).isoformat() if deadline else None
    conn.execute(
        "UPDATE datafeed_outage_state SET state=?, epoch=?, restricted_since=?, "
        "restricted_deadline_at=?, pending_human_confirmation=?, ready_streak=? WHERE id=1",
        (state, epoch, since, deadline.isoformat() if deadline else None, pending, streak))
    conn.commit()


def _open_position(conn, now=NOW):
    # 保護条件が読める建玉 (損切りは足の価格 1.0 より遠い): 停止中に届く足が接触と判定されない
    orders.insert(conn, pair=PAIR, direction="long", entry_type="market",
                  horizon="swing", status="open", now=now, filled_at=now.isoformat(),
                  stop_loss=0.5)
    conn.commit()


def _observation(conn, kind):
    """観測の種類ごとに、cache の watermark と ingest の報告を用意する。"""
    if kind == "stalled":
        _seed_bar(conn, NOW - timedelta(minutes=10))
        return _report()
    _fresh(conn, NOW)
    if kind == "healthy":
        return _report()
    if kind == "empty":
        return _report(empty=(KEY,))
    if kind == "failed":
        return _report(ok=(), failed=(KEY,))
    raise AssertionError(kind)


# (現在の state, exposure, 観測) -> (次 state, epoch の増分, pending)


CELLS = [(state, exposure, kind, "ready" if kind == "healthy" else "stopped",
          int(state == "ready" and kind != "healthy"), 0)
         for state in ("ready", "stopped", "stopped", "stopped")
         for exposure in (False, True)
         for kind in ("healthy", "stalled", "empty", "failed")]


@pytest.mark.parametrize("state,exposure,kind,want_state,want_epoch_step,want_pending", CELLS)
def test_transition_table_cell(tmp_path, state, exposure, kind, want_state,
                               want_epoch_step, want_pending):
    conn, machine = _rig(tmp_path)
    deadline = NOW + timedelta(minutes=10) if state == "stopped" else None
    _put_state(conn, machine, state, deadline=deadline)
    if exposure:
        _open_position(conn, NOW - timedelta(minutes=30))
    report = _observation(conn, kind)

    assert machine.observe(NOW, report) == want_state
    row = machine.status()
    assert row["state"] == want_state
    assert row["epoch"] == 5 + want_epoch_step
    assert row["pending_human_confirmation"] == want_pending


def test_first_healthy_tick_returns_a_restricted_state_to_ready(tmp_path):
    log = ActivityLog(tmp_path / "activity.log")
    conn, machine = _rig(tmp_path, activity=log)
    deadline = NOW + timedelta(minutes=20)
    _put_state(conn, machine, "stopped", deadline=deadline)
    _fresh(conn, NOW)

    assert machine.observe(NOW, _report()) == "ready"
    row = machine.status()
    assert row["restricted_deadline_at"] is None
    assert row["restricted_since"] is None
    assert row["epoch"] == 5
    assert [line.split("\t")[2] for line in log.tail(10)] == ["datafeed_recovered"]


def test_an_exposure_does_not_stop_a_restricted_state_from_returning_to_ready(tmp_path):
    conn, machine = _rig(tmp_path)
    _put_state(conn, machine, "stopped", deadline=NOW + timedelta(minutes=20))
    _fresh(conn, NOW)
    _open_position(conn, NOW)

    assert machine.observe(NOW, _report()) == "ready"
    assert machine.status()["pending_human_confirmation"] == 0


KEY_15M = (PAIR, "15m")
WIDTHS_WITH_15M = {"1m": timedelta(minutes=1), "15m": timedelta(minutes=15)}


def _rig_with_15m(tmp_path, **kw):
    conn = connect(tmp_path / "outage.db")
    init_db(conn)
    machine = OutageStateMachine(
        conn, hard_keys=frozenset({KEY, KEY_15M}), interval_widths=WIDTHS_WITH_15M,
        grace=GRACE, storage_source="mt5-live", **kw)
    return conn, machine


def _fresh_both(conn, now):
    _fresh(conn, now)
    upsert_cache_bars(conn, [Bar(PAIR, "15m", now - timedelta(minutes=20), 1, 1, 1, 1, 1)],
                      source="mt5-live")
    conn.commit()


def _only_1m():
    """15m は取りに行かない tick の報告 (attempted にも deferred にも入らない)。"""
    return _report(ok=(KEY,))


def _both():
    return _report(ok=(KEY, KEY_15M))


def test_a_higher_timeframe_key_probed_once_in_a_while_does_not_block_auto_recovery(tmp_path):
    conn, machine = _rig_with_15m(tmp_path)
    _put_state(conn, machine, "stopped")
    states = []
    for minute, report in enumerate([_both(), _only_1m(), _only_1m()]):
        now = NOW + timedelta(minutes=minute)
        _fresh_both(conn, now)
        states.append(machine.observe(now, report))

    assert states == ["ready", "ready", "ready"]


def test_a_restricted_state_recovers_when_the_higher_timeframe_key_is_not_probed(tmp_path):
    conn, machine = _rig_with_15m(tmp_path)
    _put_state(conn, machine, "stopped", deadline=NOW + timedelta(minutes=30))
    _fresh_both(conn, NOW)

    assert machine.observe(NOW, _only_1m()) == "ready"


def test_a_failed_higher_timeframe_key_degrades_immediately(tmp_path):
    conn, machine = _rig_with_15m(tmp_path)
    _put_state(conn, machine, "stopped", deadline=NOW + timedelta(minutes=30))
    _fresh_both(conn, NOW)

    assert machine.observe(NOW, _report(ok=(KEY,), failed=(KEY_15M,))) == "stopped"


def test_a_failed_higher_timeframe_key_from_ready_opens_a_degraded_episode(tmp_path):
    conn, machine = _rig_with_15m(tmp_path)
    _fresh_both(conn, NOW)

    assert machine.observe(NOW, _report(ok=(KEY,), failed=(KEY_15M,))) == "stopped"


def test_a_higher_timeframe_failure_blocks_recovery_until_that_key_succeeds_again(tmp_path):
    conn, machine = _rig_with_15m(tmp_path)
    _put_state(conn, machine, "stopped")
    states = []
    reports = [_report(ok=(KEY,), failed=(KEY_15M,)), _only_1m(), _only_1m(), _only_1m(),
               _both(), _only_1m(), _only_1m()]
    for minute, report in enumerate(reports):
        now = NOW + timedelta(minutes=minute)
        _fresh_both(conn, now)
        states.append(machine.observe(now, report))

    assert states == ["stopped"] * 4 + ["ready"] * 3


# ---- episode を開く tick の証拠 / 昇格 / 期限切れ後の初観測 -----------------
