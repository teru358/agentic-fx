"""paper の DD 作動と口座記録の故障の通知: 台帳起点の sweep、遷移履歴の消費、移行時の解除通知。"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentic_fx.core.paper_dd import PaperDDHealth
from agentic_fx.ops import events as events_mod
from agentic_fx.ops import service as service_mod
from agentic_fx.ops.events import EventStore
from agentic_fx.ops.service import OpsService, plan_kill_switch_notice
from agentic_fx.store import db
from agentic_fx.store.state import StateStore

UTC = timezone.utc
T0 = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)


class StateClock:
    def __init__(self, now: datetime) -> None:
        self.t = now

    def now(self) -> datetime:
        return self.t


@pytest.fixture(autouse=True)
def _fresh_backfill_flag(monkeypatch):
    monkeypatch.setattr(service_mod, "_backfill_skip_logged", False)


@pytest.fixture
def rig(ops_env):
    clock = StateClock(T0)
    state = StateStore(ops_env.state._path, clock=clock)
    lock = threading.RLock()
    health = PaperDDHealth(lock)
    service = ops_env.service(state_store=state, paper_dd_health=health)
    return SimpleNamespace(env=ops_env, clock=clock, state=state, lock=lock,
                           health=health, service=service, conn=ops_env.conn)


def _sweep(rig):
    rig.service.emit_pending_notices(improve_enabled=False)


def _add_trip(conn, at: datetime) -> int:
    ids = []
    for source in ("paper", "auto_dd_cut"):
        cur = conn.execute(
            "INSERT INTO account_snapshots (ts, balance, equity, hwm, cashflow, source) "
            "VALUES (?,?,?,?,?,?)", (at.isoformat(), 900.0, 900.0, 900.0, 0.0, source))
        ids.append(cur.lastrowid)
    cur = conn.execute(
        "INSERT INTO paper_dd_trips (tripped_at, source_snapshot_id, cut_snapshot_id, "
        "hwm_before, hwm_after, equity, balance, drawdown_pct, threshold_pct, cut, cut_pct) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (at.isoformat(), ids[0], ids[1], 1000.0, 900.0, 900.0, 900.0, 10.0, 10.0, 100.0, 10.0))
    conn.commit()
    return cur.lastrowid


def _rows(conn, code):
    out = []
    for row in conn.execute("SELECT ts,ref,fields_json FROM ops_events WHERE code=? ORDER BY id",
                            (code,)).fetchall():
        out.append((row["ts"], row["ref"], json.loads(row["fields_json"])))
    return out


def _trip_events(conn):
    return [f for _ts, _ref, f in _rows(conn, "guard_state_changed")
            if f["guard_kind"] == "paper_dd"]


def _health_events(conn):
    return [f["health_code"] for _ts, _ref, f in _rows(conn, "service_health_changed")
            if f["component_code"] == "paper_account_record"]


def _under_lock(rig, fn, *args):
    with rig.lock:
        return fn(*args)


# ----------------------------------------------------------------- 作動の通知

def test_unnotified_trips_each_get_one_event_oldest_first_with_not_before(rig):
    a = _add_trip(rig.conn, T0 - timedelta(hours=5))
    b = _add_trip(rig.conn, T0 - timedelta(hours=2))
    _sweep(rig)
    assert _trip_events(rig.conn) == [
        {"guard_kind": "paper_dd", "state": "tripped", "generation": a},
        {"guard_kind": "paper_dd", "state": "tripped", "generation": b}]
    rows = _rows(rig.conn, "guard_state_changed")
    assert [r[1] for r in rows] == ["instance", "instance"]
    # 時刻は作動時刻 (wall clock より前でも下限に引き上げられる側、後退はしない)
    assert all(datetime.fromisoformat(r[0]) >= T0 - timedelta(hours=5) for r in rows)
    assert datetime.fromisoformat(rows[0][0]) <= datetime.fromisoformat(rows[1][0])


def test_repeated_sweeps_do_not_duplicate_and_the_ledger_is_untouched(rig):
    trip = _add_trip(rig.conn, T0)
    before = rig.conn.execute("SELECT * FROM paper_dd_trips").fetchall()
    for _ in range(3):
        _sweep(rig)
    assert [e["generation"] for e in _trip_events(rig.conn)] == [trip]
    assert rig.conn.execute("SELECT * FROM paper_dd_trips").fetchall() == before


def test_a_trip_left_unnotified_is_picked_up_after_restart(rig):
    trip = _add_trip(rig.conn, T0)
    assert _trip_events(rig.conn) == []
    restarted = rig.env.service(state_store=rig.state,
                                paper_dd_health=PaperDDHealth(threading.RLock()))
    restarted.emit_pending_notices(improve_enabled=False)
    assert [e["generation"] for e in _trip_events(rig.conn)] == [trip]


def test_insert_failure_leaves_the_trip_unnotified_and_retries(rig, monkeypatch):
    first = _add_trip(rig.conn, T0 - timedelta(hours=1))
    second = _add_trip(rig.conn, T0)
    real = EventStore.insert
    calls = {"n": 0}

    def flaky(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("boom")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(EventStore, "insert", flaky)
    _sweep(rig)
    assert _trip_events(rig.conn) == []
    assert not rig.conn.in_transaction
    _sweep(rig)
    assert [e["generation"] for e in _trip_events(rig.conn)] == [first, second]


def test_a_second_sweeper_with_a_stale_list_does_not_insert_twice(rig, monkeypatch):
    trip = _add_trip(rig.conn, T0)
    _sweep(rig)
    stale = [(trip, T0.isoformat())]
    monkeypatch.setattr(events_mod, "unnotified_paper_dd_trips", lambda conn: stale)
    other = rig.env.service(state_store=rig.state)
    other.emit_pending_notices(improve_enabled=False)
    _sweep(rig)
    assert [e["generation"] for e in _trip_events(rig.conn)] == [trip]


def test_concurrent_sweeps_from_two_services_insert_once(rig):
    trip = _add_trip(rig.conn, T0)
    other_conn = rig.env.connect()
    other = rig.env.service(conn=other_conn, state_store=rig.state)
    errors = []

    def run(service):
        try:
            for _ in range(5):
                service.emit_pending_notices(improve_enabled=False)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(s,)) for s in (rig.service, other)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert errors == []
    assert [e["generation"] for e in _trip_events(rig.conn)] == [trip]


def test_trip_event_schema_is_the_existing_guard_shape(rig):
    _add_trip(rig.conn, T0)
    _sweep(rig)
    (ts, ref, fields), = _rows(rig.conn, "guard_state_changed")
    assert ref == "instance"
    assert set(fields) == {"guard_kind", "state", "generation"}
    events_mod.validate_fields("guard_state_changed", fields, ref)


# ----------------------------------------------------------------- 故障の通知

def _fail(rig, at):
    with rig.lock:
        return rig.health.record_failure(at, "x")


def _ok(rig, at):
    with rig.lock:
        return rig.health.record_valid(at)


def test_only_unverified_to_failed_ok_to_failed_and_failed_to_ok_are_notified(rig):
    t = lambda n: T0 + timedelta(minutes=n)
    _ok(rig, t(1))            # unverified -> ok: 出さない
    _sweep(rig)
    assert _health_events(rig.conn) == []
    _fail(rig, t(2))          # ok -> failed
    _fail(rig, t(3))          # failed -> failed: 出さない
    _ok(rig, t(4))            # failed -> ok
    _sweep(rig)
    assert _health_events(rig.conn) == ["failed", "restored"]
    _sweep(rig)
    assert _health_events(rig.conn) == ["failed", "restored"]


def test_failure_continuing_from_startup_yields_one_failed(rig):
    _fail(rig, T0)
    _fail(rig, T0 + timedelta(minutes=1))
    _sweep(rig)
    _sweep(rig)
    assert _health_events(rig.conn) == ["failed"]


def test_recovery_from_a_failure_present_at_startup_yields_restored(rig):
    _fail(rig, T0)
    _sweep(rig)
    _ok(rig, T0 + timedelta(minutes=2))
    _sweep(rig)
    assert _health_events(rig.conn) == ["failed", "restored"]


def test_health_event_carries_the_component_word_and_schema(rig):
    _fail(rig, T0)
    _sweep(rig)
    (ts, ref, fields), = _rows(rig.conn, "service_health_changed")
    assert fields == {"component_code": events_mod.PAPER_ACCOUNT_RECORD_COMPONENT,
                      "health_code": "failed"}
    assert events_mod.PAPER_ACCOUNT_RECORD_COMPONENT == "paper_account_record"
    events_mod.validate_fields("service_health_changed", fields, ref)


def test_a_failed_health_event_save_keeps_the_transition_and_does_not_touch_health(rig, monkeypatch):
    _fail(rig, T0)
    before = (rig.health.snapshot(), _under_lock(rig, rig.health.check))
    monkeypatch.setattr(EventStore, "emit", lambda self, *a, **k: (_ for _ in ()).throw(
        sqlite3.OperationalError("down")))
    _sweep(rig)
    assert _health_events(rig.conn) == []
    assert (rig.health.snapshot(), _under_lock(rig, rig.health.check)) == before
    assert [e["code"] for e in rig.health.pending_events()] == ["failed"]


def test_a_pending_health_transition_is_retried_in_order_after_the_store_recovers(rig, monkeypatch):
    _fail(rig, T0)
    _ok(rig, T0 + timedelta(minutes=1))
    real = EventStore.emit
    state = {"down": True}

    def maybe(self, *args, **kwargs):
        if state["down"]:
            raise sqlite3.OperationalError("down")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(EventStore, "emit", maybe)
    _sweep(rig)
    assert _health_events(rig.conn) == []
    state["down"] = False
    _sweep(rig)
    assert _health_events(rig.conn) == ["failed", "restored"]
    assert rig.health.pending_events() == []


def test_health_sweep_does_not_need_the_core_lock(rig):
    _fail(rig, T0)
    holder_ready, release = threading.Event(), threading.Event()

    def hold():
        with rig.lock:
            holder_ready.set()
            release.wait(10)

    t = threading.Thread(target=hold)
    t.start()
    holder_ready.wait(5)
    try:
        _sweep(rig)
    finally:
        release.set()
        t.join(5)
    assert _health_events(rig.conn) == ["failed"]


# ------------------------------------------------------------ 解除通知と移行

def _seed_guard(conn, state, generation, ts):
    conn.execute(
        "INSERT INTO ops_events(ts,code,ref,fields_json) VALUES (?,?,?,?)",
        (ts.isoformat(), "guard_state_changed", "instance",
         json.dumps({"guard_kind": "kill_switch", "state": state, "generation": generation},
                    sort_keys=True, separators=(",", ":"))))
    conn.commit()


def _kill_events(conn):
    return [(f["state"], f["generation"]) for _ts, _r, f in _rows(conn, "guard_state_changed")
            if f["guard_kind"] == "kill_switch"]


def _legacy_latch(rig):
    rig.state.update(kill_switch_latched=True)


def test_converged_legacy_latch_with_a_latched_event_yields_one_released(rig):
    _legacy_latch(rig)
    _seed_guard(rig.conn, "latched", 1, T0)
    rig.state.clear_for_record_only()
    _sweep(rig)
    _sweep(rig)
    assert _kill_events(rig.conn) == [("latched", 1), ("released", 1)]


def test_converged_legacy_latch_without_a_latched_event_yields_nothing(rig):
    _legacy_latch(rig)
    rig.state.clear_for_record_only()
    _sweep(rig)
    _sweep(rig)
    assert _kill_events(rig.conn) == []


def test_startup_sweep_after_convergence_never_invents_a_latched_event(rig):
    _legacy_latch(rig)
    rig.state.clear_for_record_only()
    shown = rig.state.load()
    assert shown.kill_switch_latched is False and shown.kill_switch_generation == 1
    ro = db.connect_readonly(rig.env.db_path)
    try:
        assert plan_kill_switch_notice(ro, shown) == (None, 1, False)
    finally:
        ro.close()
    _sweep(rig)
    assert _kill_events(rig.conn) == []
