"""observe は接触で止めず、後着足を scheduler に残す。状態と水位の保存も実 DB で確かめる。"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.core.contracts import Bar
from agentic_fx.datafeed.outage import IngestTickReport, OutageStateMachine
from agentic_fx.store import orders, outage_facts
from agentic_fx.store.db import connect, init_db
from agentic_fx.store.ohlcv import upsert_cache_bars

UTC = timezone.utc
PAIR = "USDJPY"
KEY = (PAIR, "1m")
SRC = "mt5-live"
WIDTHS = {"1m": timedelta(minutes=1)}
GRACE = timedelta(seconds=30)


def _at(hour, minute, second=0):
    return datetime(2026, 9, 30, hour, minute, second, tzinfo=UTC)


def _rig(tmp_path, **kw):
    conn = connect(tmp_path / "inspect.db")
    init_db(conn)
    machine = OutageStateMachine(conn, hard_keys=frozenset({KEY}), interval_widths=WIDTHS,
                                 grace=GRACE, storage_source=SRC, **kw)
    return conn, machine


def _bar(conn, at, *, low=101.0, high=101.0, open_=101.0, close=101.0):
    upsert_cache_bars(conn, [Bar(PAIR, "1m", at, open_, high, low, close, 1)], source=SRC)
    conn.commit()


def _bars(conn, start, end, *, touch=None):
    """[start, end] の 1m 足 (価格 101)。`touch` の時刻の足だけ安値 99・高値 110 まで広げる。"""
    at = start
    while at <= end:
        if at == touch:
            _bar(conn, at, low=99.0, high=110.0)
        else:
            _bar(conn, at)
        at += timedelta(minutes=1)


def _order(conn, *, status="open", direction="long", created=_at(9, 30), stop_loss=100.0,
           take_profit=None, requested_price=None, closed_at=None, quantity=None, pair=PAIR):
    extra = {}
    if status in ("open", "closed"):
        extra["filled_at"] = created.isoformat()
    if closed_at is not None:
        extra["closed_at"] = closed_at.isoformat()
    if quantity is not None:
        extra["quantity"] = quantity
    oid = orders.insert(conn, pair=pair, direction=direction, entry_type="limit",
                        horizon="swing", status=status, now=created, stop_loss=stop_loss,
                        take_profit=take_profit, requested_price=requested_price, **extra)
    conn.commit()
    return oid


def _state(conn, machine, state, *, epoch=3, since=None, observed=None, stall=None,
           updated=_at(10, 0), **cols):
    """永続状態を直接用意する。`observed` があれば、その水位まで observe 済みの facts も置く。"""
    machine._ensure_row(updated)
    cols = dict(state=state, epoch=epoch, updated_at=updated.isoformat(),
                restricted_since=None if since is None else since.isoformat(), **cols)
    sets = ", ".join(f"{k}=?" for k in cols)
    conn.execute(f"UPDATE datafeed_outage_state SET {sets} WHERE id=1", tuple(cols.values()))
    if observed is not None or stall is not None:
        outage_facts.save_key_facts(conn, PAIR, "1m", SRC, observed_through=observed,
                                    stall_start=stall, last_attempt_ok=True, now=updated)
    conn.commit()


def _ok():
    return IngestTickReport(attempted=frozenset({KEY}), succeeded=frozenset({KEY}),
                            failed=frozenset(), deferred=frozenset(), empty=frozenset())


def _failed():
    return IngestTickReport(attempted=frozenset({KEY}), succeeded=frozenset(),
                            failed=frozenset({(KEY, "ConnectError")}), deferred=frozenset(),
                            empty=frozenset())


def _contacts(conn):
    return [(r["epoch"], r["order_id"], r["bar_time"], r["kind"]) for r in conn.execute(
        "SELECT epoch, order_id, bar_time, kind FROM datafeed_outage_contacts "
        "ORDER BY bar_time, order_id")]


def _notices(conn):
    return [(r["epoch"], r["notice_state"], r["request_key"]) for r in conn.execute(
        "SELECT epoch, notice_state, request_key FROM datafeed_outage_notices "
        "ORDER BY occurred_at, rowid")]


def _row(conn):
    return dict(conn.execute("SELECT * FROM datafeed_outage_state WHERE id=1").fetchone())


def _tick(conn, machine, now, report=None, *, bar=True):
    """tick ごとに足が 1 本進む観測 (now - 2 分の足を入れる)。"""
    if bar:
        _bar(conn, (now - timedelta(minutes=2)).replace(second=0))
    return machine.observe(now, report or _ok())


# ---- 停止中の一括到着 ---------------------------------------------------------

def test_a_bulk_arrival_touch_adds_no_human_wait_and_flat_recovers(tmp_path):
    conn, machine = _rig(tmp_path)
    _state(conn, machine, "stopped", observed=_at(10, 0), confirmed=1,
           pending_human_confirmation=1, updated=_at(10, 41))
    _order(conn)
    _bars(conn, _at(10, 1), _at(10, 40), touch=_at(10, 20))
    assert machine.observe(_at(10, 42), _ok()) == "ready"
    assert _contacts(conn) == []
    conn.execute("UPDATE orders SET status='closed', closed_at=?", (_at(10, 43).isoformat(),))
    conn.commit()
    assert [_tick(conn, machine, _at(10, minute)) for minute in (43, 44, 45)] == [
        "ready", "ready", "ready"]
    assert _row(conn)["pending_human_confirmation"] == 0


def test_without_a_touch_the_same_bulk_arrival_recovers_under_the_ordinary_flat_rule(tmp_path):
    conn, machine = _rig(tmp_path)
    _state(conn, machine, "stopped", observed=_at(10, 0), confirmed=1,
           pending_human_confirmation=1, updated=_at(10, 41))
    _order(conn, status="closed", closed_at=_at(10, 5))     # 全 exposure ゼロ
    _bars(conn, _at(10, 1), _at(10, 40))

    assert machine.observe(_at(10, 42), _ok()) == "ready"
    assert _contacts(conn) == []
    states = [_tick(conn, machine, _at(10, minute)) for minute in (43, 44)]
    assert states == ["ready", "ready"]
    assert _row(conn)["pending_human_confirmation"] == 0


def _expired_limit(conn, *, expires, cancelled):
    """期限が停止中に過ぎ、停止明けに取り消された指値 (取消の時刻が updated_at に残る)。"""
    oid = _order(conn, status="pending_fill", stop_loss=None, requested_price=100.0)
    conn.execute("UPDATE orders SET status='cancelled', expires_at=?, updated_at=? WHERE id=?",
                 (expires.isoformat(), cancelled.isoformat(), oid))
    conn.commit()
    return oid


def test_a_limit_reached_only_after_its_expiry_does_not_stop_the_recovery(tmp_path):
    conn, machine = _rig(tmp_path)
    _state(conn, machine, "stopped", observed=_at(10, 0), confirmed=1,
           pending_human_confirmation=1, updated=_at(10, 41))
    _expired_limit(conn, expires=_at(10, 10), cancelled=_at(10, 41))
    _bars(conn, _at(10, 1), _at(10, 40), touch=_at(10, 20))

    assert machine.observe(_at(10, 42), _ok()) == "ready"
    assert _contacts(conn) == []
    states = [_tick(conn, machine, _at(10, minute)) for minute in (43, 44)]
    assert states == ["ready", "ready"]


def test_a_cancelled_limit_reached_before_expiry_does_not_stop_recovery(tmp_path):
    conn, machine = _rig(tmp_path)
    _state(conn, machine, "stopped", observed=_at(10, 0), confirmed=1,
           pending_human_confirmation=1, updated=_at(10, 41))
    _expired_limit(conn, expires=_at(10, 10), cancelled=_at(10, 41))
    _bars(conn, _at(10, 1), _at(10, 40), touch=_at(10, 9))
    assert machine.observe(_at(10, 42), _ok()) == "ready"
    assert _contacts(conn) == []
    assert [_tick(conn, machine, _at(10, minute)) for minute in (43, 44)] == ["ready", "ready"]


# ---- 最新・鮮度内の足と未約定指値 -------------------------------------------------

def _pending_reach_rig(tmp_path, state):
    conn, machine = _rig(tmp_path)
    _state(conn, machine, state, observed=_at(10, 0), since=_at(9, 58),
           updated=_at(10, 4, 30))
    oid = _order(conn, status="pending_fill", stop_loss=None, requested_price=100.0,
                 created=_at(9, 55))
    _bars(conn, _at(10, 1), _at(10, 3), touch=_at(10, 3))      # 最新の足 10:03 が指値に届く
    return conn, machine, oid


def test_the_latest_bar_limit_reach_adds_no_stop_when_the_epoch_stays_non_ready(tmp_path):
    conn, machine, oid = _pending_reach_rig(tmp_path, "stopped")
    assert machine.observe(_at(10, 5), _failed()) == "stopped"
    assert _contacts(conn) == []
    assert orders.get(conn, oid)["status"] == "pending_fill"     # 仮約定はしない


def test_the_latest_bar_limit_reach_is_left_to_the_normal_fill_when_the_tick_recovers(
        tmp_path):
    conn, machine, oid = _pending_reach_rig(tmp_path, "stopped")
    assert machine.observe(_at(10, 5), _ok()) == "ready"
    assert _contacts(conn) == []
    assert orders.get(conn, oid)["status"] == "pending_fill"


def test_a_stale_latest_bar_adds_no_contact_stop(tmp_path):
    conn, machine = _rig(tmp_path)
    _state(conn, machine, "stopped", observed=_at(10, 0), since=_at(9, 58),
           updated=_at(10, 9, 30))
    _order(conn, status="pending_fill", stop_loss=None, requested_price=100.0,
           created=_at(9, 55))
    _bars(conn, _at(10, 1), _at(10, 3), touch=_at(10, 3))
    # 足の価格には触れず、停滞だけで判定する。
    assert machine.observe(_at(10, 10), _ok()) == "stopped"
    assert _contacts(conn) == []


def test_an_open_orders_latest_bar_is_left_to_the_normal_protection(tmp_path):
    conn, machine = _rig(tmp_path)
    _state(conn, machine, "stopped", observed=_at(10, 0), since=_at(9, 58),
           updated=_at(10, 4, 30))
    _order(conn)
    _bars(conn, _at(10, 1), _at(10, 3), touch=_at(10, 3))
    assert machine.observe(_at(10, 5), _failed()) == "stopped"
    assert _contacts(conn) == []


def test_a_bar_the_normal_protection_already_closed_on_is_not_checked_again(tmp_path):
    conn, machine = _rig(tmp_path)
    _state(conn, machine, "stopped", observed=_at(10, 0), updated=_at(10, 4, 30))
    oid = _order(conn)
    _bars(conn, _at(10, 1), _at(10, 3), touch=_at(10, 3))
    # tick t: 最新の足 X=10:03 は通常保護が損切りで決済する (observe は決済の前)
    assert machine.observe(_at(10, 5), _ok()) == "ready"
    assert _contacts(conn) == []
    conn.execute("UPDATE orders SET status='closed', closed_at=?, close_reason='sl' "
                 "WHERE id=?", (_at(10, 5, 5).isoformat(), oid))
    conn.commit()
    # 決済した次の tick でも、observe は接触を作らない。
    assert _tick(conn, machine, _at(10, 6)) == "ready"
    assert _contacts(conn) == []
    restarted = OutageStateMachine(conn, hard_keys=frozenset({KEY}), interval_widths=WIDTHS,
                                   grace=GRACE, storage_source=SRC)
    assert _tick(conn, restarted, _at(10, 7)) == "ready"
    assert _contacts(conn) == []


# ---- 週末・鮮度切れ・生存窓 -------------------------------------------------------

def test_a_bulk_arrival_across_the_weekend_adds_no_contact_stop(
        tmp_path):
    conn, machine = _rig(tmp_path)
    friday = datetime(2026, 11, 20, 21, 50, tzinfo=UTC)          # 冬時間: 22:00Z に閉場
    sunday_open = datetime(2026, 11, 22, 22, 0, tzinfo=UTC)
    _state(conn, machine, "stopped", observed=friday, since=friday + timedelta(minutes=2),
           updated=friday + timedelta(minutes=5), epoch=8)
    oid = _order(conn, created=friday - timedelta(hours=1))
    _bar(conn, friday + timedelta(minutes=5), low=99.0)          # 金曜の末尾の足
    _bar(conn, sunday_open, low=101.0)
    _bar(conn, sunday_open + timedelta(minutes=1))

    assert machine.observe(sunday_open + timedelta(minutes=3), _ok()) == "ready"
    assert _contacts(conn) == []


def test_orders_outside_the_bars_live_window_are_not_flagged(tmp_path):
    conn, machine = _rig(tmp_path)
    _state(conn, machine, "stopped", observed=_at(10, 0), updated=_at(10, 41))
    _order(conn, status="closed", created=_at(9, 0), closed_at=_at(10, 10))   # 10:20 より前に終了
    _order(conn, created=_at(10, 30))                                          # 10:20 より後に作成
    _bars(conn, _at(10, 1), _at(10, 40), touch=_at(10, 20))
    assert machine.observe(_at(10, 42), _ok()) == "ready"
    assert _contacts(conn) == []


# ---- 後着足 ------------------------------------------------------------------

def _late_bar(conn, at, *, low):
    outage_facts.add_late_bars(
        conn, [Bar(PAIR, "1m", at, 101.0, 101.0, low, 101.0, 1)], SRC, detected_at=_at(10, 5))
    conn.commit()


@pytest.mark.parametrize("low", [99.0, 101.0])
def test_observe_leaves_late_bars_for_scheduler_without_stopping(tmp_path, low):
    conn, machine = _rig(tmp_path)
    _bars(conn, _at(10, 0), _at(10, 3))
    assert machine.observe(_at(10, 5), _ok()) == "ready"
    _order(conn)
    _late_bar(conn, _at(10, 2), low=low)
    assert _tick(conn, machine, _at(10, 6)) == "ready"
    assert _row(conn)["epoch"] == 0 and _row(conn)["pending_human_confirmation"] == 0
    assert _contacts(conn) == []
    assert len(outage_facts.list_late_bars(conn, SRC)) == 1


def test_a_failed_save_keeps_the_late_bar_and_leaves_no_contact_or_state(tmp_path, monkeypatch):
    conn, machine = _rig(tmp_path)
    _bars(conn, _at(10, 0), _at(10, 3))
    machine.observe(_at(10, 5), _ok())
    _order(conn)
    _late_bar(conn, _at(10, 2, 0), low=99.0)

    def crash(*args, **kwargs):
        raise sqlite3.OperationalError("injected crash")

    original = outage_facts.save_key_facts
    monkeypatch.setattr(outage_facts, "save_key_facts", crash)
    with pytest.raises(sqlite3.OperationalError):
        _tick(conn, machine, _at(10, 6))
    assert len(outage_facts.list_late_bars(conn, SRC)) == 1
    assert _contacts(conn) == [] and _row(conn)["state"] == "ready"
    monkeypatch.setattr(outage_facts, "save_key_facts", original)
    assert _tick(conn, machine, _at(10, 7)) == "ready"
    assert len(outage_facts.list_late_bars(conn, SRC)) == 1
    assert _contacts(conn) == []
    assert [n for n in _notices(conn) if n[1] == "stopped"] == []


def test_an_unreadable_key_facts_read_is_a_gate_closing_failure(tmp_path, monkeypatch):
    conn, machine = _rig(tmp_path)
    _bars(conn, _at(10, 0), _at(10, 3))

    def unreadable(*args, **kwargs):
        raise sqlite3.OperationalError("facts unreadable")

    real = outage_facts.load_key_facts
    monkeypatch.setattr(outage_facts, "load_key_facts", unreadable)
    assert _tick(conn, machine, _at(10, 5)) == "stopped"
    assert _row(conn)["epoch"] == 1
    monkeypatch.setattr(outage_facts, "load_key_facts", real)
    for minute in (6, 7, 8):
        _tick(conn, machine, _at(10, minute))
    assert machine.state == "ready"


# ---- 観測の保存と再起動 -------------------------------------------------------

def test_a_restart_preserves_watermark_observation_without_contacts(tmp_path):
    conn, machine = _rig(tmp_path)
    _state(conn, machine, "stopped", observed=_at(10, 0), updated=_at(10, 41))
    _order(conn)
    _bars(conn, _at(10, 1), _at(10, 40), touch=_at(10, 20))
    # observe の前に落ちたときも、保存した水位から観測を続ける。
    restarted = OutageStateMachine(conn, hard_keys=frozenset({KEY}), interval_widths=WIDTHS,
                                   grace=GRACE, storage_source=SRC, startup_recovery=True)
    assert restarted.state == "stopped"                          # 最初の開場 observe まで待つ
    assert restarted.observe(_at(10, 42), _ok()) == "ready"
    assert _contacts(conn) == []
    # 同じ水位を再観測しても接触の参照は作らない。
    count = len(_contacts(conn))
    restarted.observe(_at(10, 43), _ok())
    assert len(_contacts(conn)) == count
    assert outage_facts.load_key_facts(conn, SRC)[KEY].observed_through == _at(10, 40)


def test_a_failed_save_does_not_advance_the_observed_watermark(tmp_path, monkeypatch):
    conn, machine = _rig(tmp_path)
    _state(conn, machine, "stopped", observed=_at(10, 0), updated=_at(10, 41))
    _order(conn)
    _bars(conn, _at(10, 1), _at(10, 40), touch=_at(10, 20))
    original = outage_facts.save_key_facts

    def save_then_crash(*args, **kwargs):
        original(*args, **kwargs)
        raise sqlite3.OperationalError("injected crash")

    monkeypatch.setattr(outage_facts, "save_key_facts", save_then_crash)
    with pytest.raises(sqlite3.OperationalError):
        machine.observe(_at(10, 42), _ok())
    assert outage_facts.load_key_facts(conn, SRC)[KEY].observed_through == _at(10, 0)
    assert _contacts(conn) == []
    monkeypatch.setattr(outage_facts, "save_key_facts", original)
    assert _tick(conn, machine, _at(10, 43)) == "ready"
    assert _contacts(conn) == []


def test_an_explicit_null_watermark_advances_without_contact_checks(tmp_path):
    conn, machine = _rig(tmp_path)
    _state(conn, machine, "stopped", updated=_at(10, 41))
    outage_facts.save_key_facts(conn, PAIR, "1m", SRC, observed_through=None, stall_start=None,
                                last_attempt_ok=None, now=_at(10, 41))
    conn.commit()
    _order(conn)
    _bars(conn, _at(10, 1), _at(10, 40), touch=_at(10, 1))
    machine.observe(_at(10, 42), _ok())
    assert _contacts(conn) == []
    assert outage_facts.load_key_facts(conn, SRC)[KEY].observed_through == _at(10, 40)


def test_the_first_open_observe_releases_the_startup_wait_and_a_closed_one_does_not(tmp_path):
    conn, machine = _rig(tmp_path, startup_recovery=True)
    assert machine.state == "stopped"                    # 起動直後 (行は無い) は待つ
    saturday = datetime(2026, 9, 26, 12, 0, tzinfo=UTC)
    machine.observe(saturday, _ok())
    assert machine.state == "stopped" and machine.state_from(conn) == "stopped"
    _bars(conn, _at(10, 0), _at(10, 3))
    assert machine.observe(_at(10, 5), _ok()) == "ready"
    assert machine.state == "ready"


def test_a_machine_without_the_startup_recovery_has_no_startup_wait(tmp_path):
    conn, machine = _rig(tmp_path)
    assert machine.state == "ready"


def test_a_healthy_ready_start_has_no_bar_check_and_saves_the_watermark(tmp_path):
    conn, machine = _rig(tmp_path, startup_recovery=True)
    _order(conn)
    _bars(conn, _at(9, 40), _at(10, 3), touch=_at(9, 50))    # 古い足の接触は検査しない
    assert machine.observe(_at(10, 5), _ok()) == "ready"
    assert _contacts(conn) == []
    assert outage_facts.load_key_facts(conn, SRC)[KEY].observed_through == _at(10, 3)
    assert _row(conn)["migration_confirmation_pending"] == 0


# ---- 観測の途切れ (旧停滞の期限超過) -----------------------------------------------


def test_an_old_stall_within_the_exposure_limit_recovers_on_the_first_healthy_tick(tmp_path):
    conn, machine = _rig(tmp_path, startup_recovery=True)
    _state(conn, machine, "stopped", observed=_at(10, 0), stall=_at(10, 0),
           since=_at(10, 0), updated=_at(10, 8))
    _order(conn)
    _bars(conn, _at(10, 1), _at(10, 8))
    assert machine.observe(_at(10, 10), _ok()) == "ready"


# ---- flat の判定 --------------------------------------------------------------


def test_a_pending_flag_does_not_stop_the_flat_release_of_an_ordinary_stop(tmp_path):
    conn, machine = _rig(tmp_path)
    _state(conn, machine, "stopped", observed=_at(10, 0), updated=_at(10, 4),
           pending_human_confirmation=1, confirmed=1)
    _bars(conn, _at(10, 1), _at(10, 4))
    states = [_tick(conn, machine, _at(10, minute)) for minute in (5, 6, 7)]
    assert states == ["ready", "ready", "ready"]
    assert _row(conn)["pending_human_confirmation"] == 0


# ---- 保存した失敗の記憶・停滞の起点 -------------------------------------------------

def test_the_stall_start_is_fixed_across_restarts_and_exposure_changes(tmp_path):
    conn, machine = _rig(tmp_path)
    _state(conn, machine, "ready", observed=_at(10, 0), updated=_at(10, 3))
    _bar(conn, _at(10, 0))
    assert machine.observe(_at(10, 4), _failed()) == "stopped"     # S=10:02:30 (足 10:00 の次)
    first = outage_facts.load_key_facts(conn, SRC)[KEY].stall_start
    assert first is not None
    _order(conn, created=_at(10, 4))                                   # flat -> 建玉あり
    restarted = OutageStateMachine(conn, hard_keys=frozenset({KEY}), interval_widths=WIDTHS,
                                   grace=GRACE, storage_source=SRC)
    assert restarted.observe(_at(10, 5), _failed()) == "stopped"
    assert outage_facts.load_key_facts(conn, SRC)[KEY].stall_start == first

    assert restarted.observe(_at(10, 12), _failed()) == "stopped"
    assert restarted.observe(_at(10, 13), _failed()) == "stopped"


def test_a_new_confirmed_bar_ends_the_old_timer_and_a_new_stall_starts_a_new_one(tmp_path):
    conn, machine = _rig(tmp_path)
    _bar(conn, _at(10, 0))
    machine.observe(_at(10, 1), _ok())
    assert machine.observe(_at(10, 4), _failed()) == "stopped"
    first = outage_facts.load_key_facts(conn, SRC)[KEY].stall_start
    _bar(conn, _at(10, 10))
    assert machine.observe(_at(10, 12), _ok()) == "ready"
    assert outage_facts.load_key_facts(conn, SRC)[KEY].stall_start is None
    assert machine.observe(_at(10, 15), _failed()) == "stopped"
    second = outage_facts.load_key_facts(conn, SRC)[KEY].stall_start
    assert second is not None and second > first


def test_an_unattempted_non_stalled_tick_keeps_the_state_the_gaps_and_the_memo(tmp_path):
    conn, machine = _rig(tmp_path)
    _bar(conn, _at(10, 0))
    machine.observe(_at(10, 1), _ok())
    machine.observe(_at(10, 4), _failed())
    memo = dict(machine._last_attempt_ok)
    gaps = conn.execute("SELECT count(*) FROM datafeed_outage_gap").fetchone()[0]
    _bar(conn, _at(10, 2))
    idle = IngestTickReport(attempted=frozenset(), succeeded=frozenset(), failed=frozenset(),
                            deferred=frozenset(), empty=frozenset())
    assert machine.observe(_at(10, 4, 30), idle) == "stopped"
    assert _row(conn)["epoch"] == 1
    assert conn.execute("SELECT count(*) FROM datafeed_outage_gap").fetchone()[0] == gaps
    assert machine._last_attempt_ok == memo
    assert _row(conn)["ready_streak"] == 0


def test_an_upper_failure_is_remembered_across_a_restart_and_blocks_the_automatic_recovery(
        tmp_path):
    conn = connect(tmp_path / "upper.db")
    init_db(conn)
    keys = frozenset({KEY, (PAIR, "1h")})
    widths = {"1m": timedelta(minutes=1), "1h": timedelta(minutes=60)}

    def make():
        return OutageStateMachine(conn, hard_keys=keys, interval_widths=widths, grace=GRACE,
                                  storage_source=SRC)

    upper_failed = IngestTickReport(
        attempted=frozenset(keys), succeeded=frozenset({KEY}),
        failed=frozenset({((PAIR, "1h"), "x")}), deferred=frozenset(), empty=frozenset())
    _bars(conn, _at(9, 50), _at(10, 3))
    first = make()
    assert first.observe(_at(10, 5), upper_failed) == "stopped"
    second = make()
    one_minute_only = IngestTickReport(
        attempted=frozenset({KEY}), succeeded=frozenset({KEY}), failed=frozenset(),
        deferred=frozenset(), empty=frozenset())
    for minute in (6, 7, 8, 9):
        _bar(conn, _at(10, minute) - timedelta(minutes=2))
        assert second.observe(_at(10, minute), one_minute_only) == "stopped"

    _bar(conn, _at(10, 8))
    assert second.observe(_at(10, 10), one_minute_only) == "stopped"


def test_a_soft_failure_never_escalates(tmp_path):
    conn, machine = _rig(tmp_path)
    _bars(conn, _at(10, 0), _at(10, 3))
    report = IngestTickReport(
        attempted=frozenset({KEY}), succeeded=frozenset({KEY}), failed=frozenset(),
        deferred=frozenset(), empty=frozenset(),
        soft_attempted=frozenset({("EURUSD", "1m")}),
        soft_failed=frozenset({(("EURUSD", "1m"), "x")}))
    assert machine.observe(_at(10, 5), report) == "ready"
    assert _row(conn)["epoch"] == 0


# ---- 閉場 -----------------------------------------------------------------------


# ---- 通知の再照合 ----------------------------------------------------------------
