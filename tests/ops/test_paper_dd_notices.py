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
    at = [T0 - timedelta(hours=5), T0 - timedelta(hours=2), T0 + timedelta(hours=3)]
    ids = [_add_trip(rig.conn, t) for t in at]
    rig.service.events._wall_clock = rig.clock.now
    _sweep(rig)
    assert _trip_events(rig.conn) == [
        {"guard_kind": "paper_dd", "state": "tripped", "generation": g} for g in ids]
    rows = _rows(rig.conn, "guard_state_changed")
    assert [r[1] for r in rows] == ["instance"] * 3
    # 各 event の時刻は対応する trip ごとに max(wall clock, tripped_at)
    wall = rig.clock.now()
    assert [datetime.fromisoformat(r[0]) for r in rows] == [max(wall, t) for t in at]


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


# ------------------------------------------------ 公開順序と queue の境界

class _SpyLock:
    """queue を触る瞬間に health の状態を覗く (sweep 相当の割込みの代役)。"""

    def __init__(self, health, seen):
        self._real, self._health, self._seen = threading.Lock(), health, seen

    def __enter__(self):
        self._seen.append((self._health._state, self._health._since,
                           dict(self._health.snapshot())))
        return self._real.__enter__()

    def __exit__(self, *exc):
        return self._real.__exit__(*exc)


@pytest.mark.parametrize("direction", ["failed", "restored"])
def test_a_transition_visible_in_the_queue_is_already_reflected_in_state_and_snapshot(rig, direction):
    if direction == "restored":
        _fail(rig, T0)
        rig.health.ack_event(rig.health.pending_events()[-1]["seq"])
    seen = []
    rig.health._pending_lock = _SpyLock(rig.health, seen)
    at = T0 + timedelta(minutes=5)
    _fail(rig, at) if direction == "failed" else _ok(rig, at)
    assert [e["code"] for e in rig.health.pending_events()] == [direction]
    want = "failed" if direction == "failed" else "ok"
    # 公開 (queue の lock) に入った時点で、状態・since・status 用 snapshot は更新済み
    assert seen[0][0] == want
    assert seen[0][2]["state"] == want
    assert seen[0][1] == (at.isoformat() if direction == "failed" else None)


@pytest.mark.parametrize("direction", ["failed", "restored"])
def test_a_sweep_running_between_state_update_and_publish_sees_consistent_health(rig, direction):
    if direction == "restored":
        _fail(rig, T0)
        _sweep(rig)
    publishing, resume = threading.Event(), threading.Event()
    real_publish = rig.health._publish

    def gated(move):
        publishing.set()
        assert resume.wait(10)
        real_publish(move)

    rig.health._publish = gated
    at = T0 + timedelta(minutes=5)
    worker = threading.Thread(target=_fail if direction == "failed" else _ok, args=(rig, at))
    worker.start()
    try:
        assert publishing.wait(10)
        # 公開の直前: まだ queue には出ていないが、状態は更新済み
        want = "failed" if direction == "failed" else "ok"
        assert rig.health.snapshot()["state"] == want
        assert all(e["code"] != direction for e in rig.health.pending_events())
        _sweep(rig)
        assert _health_events(rig.conn) == (["failed"] if direction == "restored" else [])
    finally:
        resume.set()
        worker.join(10)
    _sweep(rig)
    assert _health_events(rig.conn) == (["failed", "restored"] if direction == "restored"
                                        else ["failed"])


def _flap(rig, n):
    """failed/restored を n 件分積む (最初は failed)。"""
    for i in range(n):
        at = T0 + timedelta(minutes=i + 1)
        _fail(rig, at) if i % 2 == 0 else _ok(rig, at)


def test_the_pending_queue_keeps_only_the_newest_64_transitions(rig):
    _flap(rig, 70)
    pending = rig.health.pending_events()
    assert len(pending) == 64
    assert [e["seq"] for e in pending] == list(range(7, 71))
    assert [e["code"] for e in pending][0] == "failed"  # seq 7 は奇数番 = failed


def test_a_stale_ack_does_not_remove_newer_transitions(rig):
    _flap(rig, 4)
    first = rig.health.pending_events()[1]["seq"]
    rig.health.ack_event(first)
    assert [e["seq"] for e in rig.health.pending_events()] == [3, 4]
    rig.health.ack_event(first)           # 古い seq の再 ack
    rig.health.ack_event(1)
    assert [e["seq"] for e in rig.health.pending_events()] == [3, 4]


def test_a_transition_added_after_a_read_survives_the_ack_of_that_read(rig):
    _flap(rig, 2)
    got = rig.health.pending_events()
    _flap_more = _fail(rig, T0 + timedelta(minutes=9))  # ok -> failed、取得後の追加
    assert _flap_more == "failed"
    rig.health.ack_event(got[-1]["seq"])
    assert [(e["seq"], e["code"]) for e in rig.health.pending_events()] == [(3, "failed")]


# ------------------------------------------- 移行直後: released と最初の trip

def test_legacy_latched_drawdown_account_converges_then_first_mtm_yields_released_and_tripped(rig):
    from agentic_fx.core import accounting

    # 旧ラッチ (latched event あり)・旧 HWM・DD 超過の口座
    start = T0 - timedelta(hours=3)
    accounting.record_snapshot(rig.conn, now=start, balance=1_000_000.0, equity=1_000_000.0)
    accounting.record_snapshot(rig.conn, now=start + timedelta(minutes=1),
                               balance=1_000_000.0, equity=1_000_000.0)
    _legacy_latch(rig)
    _seed_guard(rig.conn, "latched", 1, T0)
    rig.state.clear_for_record_only()
    assert rig.conn.execute("SELECT COUNT(*) FROM paper_dd_trips").fetchone()[0] == 0
    # 実 MTM: 旧 HWM のまま閾値を超えて下がる → trip と cut
    info = accounting.record_snapshot(rig.conn, now=T0, balance=800_000.0, equity=800_000.0,
                                      paper_dd_threshold_pct=10.0)
    trips = rig.conn.execute("SELECT id FROM paper_dd_trips").fetchall()
    assert len(trips) == 1 and info is not None
    _sweep(rig)
    assert _kill_events(rig.conn) == [("latched", 1), ("released", 1)]
    assert [e["generation"] for e in _trip_events(rig.conn)] == [trips[0]["id"]]
    _sweep(rig)
    _sweep(rig)
    assert _kill_events(rig.conn) == [("latched", 1), ("released", 1)]
    assert [e["generation"] for e in _trip_events(rig.conn)] == [trips[0]["id"]]


# ------------------------------------------------ 起動をまたぐ回復の通知

def _restart_rig(ops_env, rig):
    health = PaperDDHealth(threading.RLock())
    service = ops_env.service(state_store=rig.state, paper_dd_health=health)
    return SimpleNamespace(env=ops_env, clock=rig.clock, state=rig.state, lock=health._lock,
                           health=health, service=service, conn=ops_env.conn)


@pytest.mark.parametrize("last", ["failed", "residual"])
def test_a_restart_after_an_unrestored_failure_notifies_restored_at_the_first_ok(ops_env, rig, last):
    with rig.lock:
        (rig.health.record_failure if last == "failed" else rig.health.note_residual)(
            *((T0, "x") if last == "failed" else (T0,)))
    _sweep(rig)
    assert _health_events(rig.conn) == [last]
    fresh = _restart_rig(ops_env, rig)
    _ok(fresh, T0 + timedelta(minutes=1))
    _sweep(fresh)
    assert _health_events(fresh.conn) == [last, "restored"]
    _ok(fresh, T0 + timedelta(minutes=2))
    _sweep(fresh)
    assert _health_events(fresh.conn) == [last, "restored"]


def test_a_restart_after_a_restored_or_without_any_event_stays_silent(ops_env, rig):
    fresh = _restart_rig(ops_env, rig)
    _ok(fresh, T0)
    _sweep(fresh)
    assert _health_events(fresh.conn) == []
    _fail(fresh, T0 + timedelta(minutes=1))
    _ok(fresh, T0 + timedelta(minutes=2))
    _sweep(fresh)
    assert _health_events(fresh.conn) == ["failed", "restored"]
    again = _restart_rig(ops_env, fresh)
    _ok(again, T0 + timedelta(minutes=3))
    _sweep(again)
    assert _health_events(again.conn) == ["failed", "restored"]
