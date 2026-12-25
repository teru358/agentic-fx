"""paper の DD 記録専用規則 (RECORD_ONLY) の配線・非停止・作動・例外境界。"""
import ast
import math
import sqlite3
import threading
from datetime import timedelta
from pathlib import Path

import pytest

from agentic_fx.activity import ActivityLog
from agentic_fx.core import accounting
from agentic_fx.core.contracts import Bar
from agentic_fx.core.executor import Executor
from agentic_fx.core.notifier import Notifier
from agentic_fx.core.paper_broker import PaperBroker
from agentic_fx.core.paper_dd import (
    DDPolicy, PaperDDHealth, PaperDDRecordError, dd_policy_for)
from agentic_fx.core.risk_gate import GateContext, evaluate
from agentic_fx.core.scheduler import Scheduler
from agentic_fx.store import orders, snapshots
from agentic_fx.store.db import AUTO_DD_CUT_SOURCE, connect, init_db
from agentic_fx.store.state import StateStore
from tests.core.test_risk_gate import RISK, _ctx, _intent
from tests.core.test_scheduler import SETTINGS, WED, Env
from agentic_fx.core.fill_quotes import CONFIGURED_SPREAD_ONLY

REACH = dict(o=148.30, h=148.35, l=148.15, c=148.25)
THRESHOLD = SETTINGS.risk.drawdown_kill_pct


def _bar(ts):
    return Bar("USDJPY", "1m", ts, REACH["o"], REACH["h"], REACH["l"],
               REACH["c"], 100)


def _tick(env, minutes=1):
    env.bars["USDJPY"] = _bar(WED + timedelta(minutes=minutes - 1))
    with env.lock:
        env.sched.tick(WED + timedelta(minutes=minutes))


def _set_equity(env, equity):
    env.executor.broker.equity = lambda: (equity, equity)


def _events(env):
    path = env.tmp_path / "a.log"
    if not path.exists():
        return []
    return [ln.split("\t")[2] for ln in
            path.read_text(encoding="utf-8").splitlines() if ln]


def _trips(env):
    return env.conn.execute("SELECT * FROM paper_dd_trips ORDER BY id").fetchall()


def _dd_equity(pct):
    return 1_000_000.0 * (1 - pct / 100)


# ---- 配線 ----

class _SubPaper(PaperBroker):
    pass


def test_dd_policy_for_is_exact_type_match(tmp_path):
    conn = connect(tmp_path / "t.db")
    clock = object()
    assert dd_policy_for(PaperBroker(conn, SETTINGS, clock)) is DDPolicy.RECORD_ONLY
    assert dd_policy_for(_SubPaper(conn, SETTINGS, clock)) is DDPolicy.LATCH
    assert dd_policy_for(object()) is DDPolicy.LATCH


def test_dd_policy_for_is_called_only_from_service_and_the_shell_judgement():
    root = Path(__file__).resolve().parents[2]
    callers = []
    for path in (root / "src").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                f = node.func
                name = f.id if isinstance(f, ast.Name) else (
                    f.attr if isinstance(f, ast.Attribute) else None)
                if name == "dd_policy_for":
                    callers.append(path.name)
    assert sorted(callers) == ["commands.py", "service.py"]


def _executor(tmp_path, *, broker_cls=PaperBroker, policy=DDPolicy.RECORD_ONLY):
    from agentic_fx.core.contracts import ConversionRate
    conn = connect(tmp_path / "x.db")
    init_db(conn)
    return Executor(
        conn=conn, broker=broker_cls(conn, SETTINGS, object()),
        settings=SETTINGS, state_store=StateStore(tmp_path / "s.json"),
        activity=ActivityLog(tmp_path / "a.log"),
        notifier=Notifier(enabled=False, webhook_url=None), clock=object(),
        dd_policy=policy,
        paper_dd_health=(PaperDDHealth(threading.RLock())
                         if policy is DDPolicy.RECORD_ONLY else None),
        quote_fn=lambda p: None, spec_fn=lambda p: None,
        rate_fn=lambda *a, **k: None)


def test_executor_rejects_bad_policy_and_record_only_on_non_paper(tmp_path):
    with pytest.raises(TypeError):
        _executor(tmp_path, policy="record_only")
    with pytest.raises(ValueError):
        _executor(tmp_path, broker_cls=_SubPaper)
    # PaperBroker に LATCH は許す (live の規則の検査用)
    assert _executor(tmp_path, policy=DDPolicy.LATCH).dd_policy is DDPolicy.LATCH


def test_scheduler_requires_matching_valid_policy(tmp_path):
    env = Env(tmp_path, dd_policy=DDPolicy.LATCH)
    common = dict(conn=env.conn, executor=env.executor, settings=SETTINGS,
                  paper_dd_health=None,
                  state_store=env.state, activity=env.sched.activity,
                  bars_fn=lambda p: None, on_trade_mission=lambda: None,
                  on_news_cycle=lambda: None, on_econ_cycle=lambda: None)
    with pytest.raises(ValueError):
        Scheduler(fill_quotes=CONFIGURED_SPREAD_ONLY, dd_policy=DDPolicy.RECORD_ONLY, **common)
    with pytest.raises(TypeError):
        Scheduler(fill_quotes=CONFIGURED_SPREAD_ONLY, dd_policy="latch", **common)
    with pytest.raises(TypeError):
        Scheduler(fill_quotes=CONFIGURED_SPREAD_ONLY, **common)


# ---- gate ----

def test_gate_record_only_ignores_dd_and_latch_but_keeps_other_rules():
    ok = evaluate(_intent(), _ctx(equity=900_000.0, kill_switch_latched=True,
                                  daily_start_equity=900_000.0,
                                  dd_policy=DDPolicy.RECORD_ONLY), RISK)
    assert ok.accepted, ok.reasons
    daily = evaluate(_intent(), _ctx(equity=900_000.0,
                                     dd_policy=DDPolicy.RECORD_ONLY), RISK)
    assert any("daily loss" in r for r in daily.reasons)
    bad_hwm = evaluate(_intent(), _ctx(hwm=0.0,
                                       dd_policy=DDPolicy.RECORD_ONLY), RISK)
    assert not bad_hwm.accepted


def test_gate_record_only_keeps_position_slots_and_total_risk_rules():
    full = evaluate(_intent(), _ctx(open_position_count=RISK.max_positions,
                                    dd_policy=DDPolicy.RECORD_ONLY), RISK)
    assert not full.accepted
    assert any("max positions" in r for r in full.reasons), full.reasons
    heavy = evaluate(_intent(), _ctx(existing_risk_account=1e9,
                                     dd_policy=DDPolicy.RECORD_ONLY), RISK)
    assert any("total risk" in r for r in heavy.reasons), heavy.reasons


def test_gate_latch_still_rejects_dd_and_latch():
    r = evaluate(_intent(), _ctx(kill_switch_latched=True,
                                 dd_policy=DDPolicy.LATCH), RISK)
    assert any("latched" in x for x in r.reasons)
    r = evaluate(_intent(), _ctx(equity=979_000.0,
                                 dd_policy=DDPolicy.LATCH), RISK)
    assert any("drawdown" in x for x in r.reasons)


# ---- 作動 ----

def test_trip_at_threshold_cuts_hwm_and_records_ledger(tmp_path):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    _set_equity(env, _dd_equity(THRESHOLD))
    _tick(env)
    trips = _trips(env)
    assert len(trips) == 1
    t = trips[0]
    assert t["hwm_before"] == 1_000_000.0 and t["hwm_after"] == t["equity"]
    latest = snapshots.latest(env.conn)
    assert latest["id"] == t["cut_snapshot_id"]
    assert latest["source"] == AUTO_DD_CUT_SOURCE
    assert latest["equity"] == latest["hwm"]
    assert "paper_dd_trip" in _events(env)
    # state にラッチは書かれない
    assert env.state.load().kill_switch_latched is False


def test_below_threshold_no_trip_and_rearms_after_cut(tmp_path):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    _set_equity(env, _dd_equity(THRESHOLD - 0.01))
    _tick(env, 1)
    assert _trips(env) == []
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    _tick(env, 2)
    assert len(_trips(env)) == 1
    # cut 後は新しい HWM から測り直す。同じ equity では再作動しない
    _tick(env, 3)
    assert len(_trips(env)) == 1
    _set_equity(env, _dd_equity(THRESHOLD + 1) * (1 - THRESHOLD / 100))
    _tick(env, 4)
    assert len(_trips(env)) == 2


def test_nonpositive_equity_is_not_a_trip(tmp_path):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    _set_equity(env, -5.0)
    _tick(env)
    assert _trips(env) == []
    assert snapshots.latest(env.conn)["source"] == "paper"


def test_limit_fills_continue_at_drawdown_and_legacy_latch_is_ignored(tmp_path):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    # 同じ日の下落は日次損失と 1 取引の損失上限にも当たる。DD だけの扱いを見る
    env.sched.settings = SETTINGS.model_copy(update={"risk": SETTINGS.risk.model_copy(
        update={"daily_loss_limit_pct": 100, "risk_per_trade_pct": 1})})
    oid = env.place_limit(price=148.20)
    env.state.update(kill_switch_latched=True)
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    _tick(env)
    assert orders.get(env.conn, oid)["status"] == "open"
    assert "drawdown_fill_hold" not in _events(env)


def test_state_read_failure_still_stops_fills(tmp_path):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    oid = env.place_limit(price=148.20)

    def boom(**_kw):
        raise OSError("unreadable")
    env.state.shared_guard = boom
    _tick(env)
    assert orders.get(env.conn, oid)["status"] == "pending_fill"
    assert "kill_switch_fill_guard_unavailable" in _events(env)


def test_latch_policy_unchanged_holds_fill_and_writes_no_trip(tmp_path):
    env = Env(tmp_path, dd_policy=DDPolicy.LATCH)
    oid = env.place_limit(price=148.20)
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    _tick(env)
    assert orders.get(env.conn, oid)["status"] == "pending_fill"
    assert _trips(env) == []


# ---- record_snapshot (txn 内 hook・例外境界) ----

def _conn(tmp_path):
    conn = connect(tmp_path / "r.db")
    init_db(conn)
    return conn


def _count(conn, table):
    return conn.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"]


def test_record_snapshot_trip_is_atomic_with_mtm(tmp_path):
    conn = _conn(tmp_path)
    accounting.record_snapshot(conn, now=WED, balance=1e6, equity=1e6)
    r = accounting.record_snapshot(
        conn, now=WED + timedelta(minutes=1), balance=9e5, equity=9e5,
        paper_dd_threshold_pct=2.0)
    assert r["trip"]["cut"] == pytest.approx(1e5)
    assert _count(conn, "account_snapshots") == 3
    assert _count(conn, "paper_dd_trips") == 1


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
@pytest.mark.parametrize("field", ["balance", "equity"])
def test_nonfinite_values_fail_closed_and_leave_nothing(tmp_path, bad, field):
    conn = _conn(tmp_path)
    accounting.record_snapshot(conn, now=WED, balance=1e6, equity=1e6)
    kw = dict(balance=1e6, equity=1e6)
    kw[field] = bad
    with pytest.raises(PaperDDRecordError):
        accounting.record_snapshot(
            conn, now=WED + timedelta(minutes=1), paper_dd_threshold_pct=2.0,
            **kw)
    assert _count(conn, "account_snapshots") == 1
    assert not conn.in_transaction


def test_hook_failure_rolls_back_whole_txn_and_wraps(tmp_path, monkeypatch):
    from agentic_fx.core import paper_dd
    conn = _conn(tmp_path)
    accounting.record_snapshot(conn, now=WED, balance=1e6, equity=1e6)

    def boom(conn_, source, threshold):
        conn_.execute("INSERT INTO account_snapshots (ts,balance,equity,hwm,"
                      "cashflow,source) VALUES (?,?,?,?,?,?)",
                      (source["ts"], 1, 1, 1, 0, "auto_dd_cut"))
        raise sqlite3.OperationalError("disk")
    monkeypatch.setattr(paper_dd, "trip_in_txn", boom)
    with pytest.raises(PaperDDRecordError):
        accounting.record_snapshot(
            conn, now=WED + timedelta(minutes=1), balance=9e5, equity=9e5,
            paper_dd_threshold_pct=2.0)
    assert _count(conn, "account_snapshots") == 1
    assert _count(conn, "paper_dd_trips") == 0
    assert not conn.in_transaction


def test_time_regression_is_snapshot_out_of_order_in_both_modes(tmp_path):
    conn = _conn(tmp_path)
    accounting.record_snapshot(conn, now=WED, balance=1e6, equity=1e6)
    for thr in (None, 2.0):
        with pytest.raises(accounting.SnapshotOutOfOrder):
            accounting.record_snapshot(
                conn, now=WED - timedelta(minutes=1), balance=1e6,
                equity=1e6, paper_dd_threshold_pct=thr)
    assert issubclass(accounting.SnapshotOutOfOrder, ValueError)
    assert not issubclass(PaperDDRecordError, ValueError)


def test_trip_ledger_is_append_only(tmp_path):
    conn = _conn(tmp_path)
    accounting.record_snapshot(conn, now=WED, balance=1e6, equity=1e6)
    accounting.record_snapshot(
        conn, now=WED + timedelta(minutes=1), balance=9e5, equity=9e5,
        paper_dd_threshold_pct=2.0)
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE paper_dd_trips SET cut=0")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM paper_dd_trips")


def test_scheduler_continues_tick_when_record_fails(tmp_path, monkeypatch):
    from agentic_fx.core import paper_dd
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    ran = []
    monkeypatch.setattr(paper_dd, "trip_in_txn",
                        lambda *a, **k: (_ for _ in ()).throw(ValueError("x")))
    monkeypatch.setattr(env.sched, "_protect_held",
                        lambda now: ran.append("exits") or True)
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    _tick(env)
    assert ran == ["exits"]
    assert "mark_to_market_error" in _events(env)
    assert _count(env.conn, "paper_dd_trips") == 0


def test_latch_tick_continues_on_non_ordering_value_error(tmp_path, monkeypatch):
    env = Env(tmp_path, dd_policy=DDPolicy.LATCH)
    ran = []

    def bad(*a, **k):
        raise ValueError("broken ts")
    monkeypatch.setattr(accounting, "record_snapshot", bad)
    monkeypatch.setattr(env.sched, "_protect_held",
                        lambda now: ran.append("exits") or True)
    _tick(env)
    assert ran == ["exits"]


# ---- state の収束 ----

def test_clear_for_record_only_keeps_generation_and_is_idempotent(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.update(kill_switch_latched=True)
    before = store.load()
    assert store.clear_for_record_only() == (True, False)
    after = store.load()
    assert after.kill_switch_latched is False
    assert after.kill_switch_generation == before.kill_switch_generation
    assert after.kill_switch_latched_at == before.kill_switch_latched_at
    assert store.clear_for_record_only() == (False, False)


def test_clear_for_record_only_removes_reset_marker(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.update(kill_switch_latched=True)
    gen = store.load().kill_switch_generation
    store._write_marker(gen)
    assert store.reconcile_marker() is not None
    assert store.clear_for_record_only() == (True, True)
    assert store.reconcile_marker() is None
    assert store.load().kill_switch_latched is False


def test_replay_runner_injects_record_only_explicitly():
    root = Path(__file__).resolve().parents[2]
    tree = ast.parse((root / "src/agentic_fx/backtest/runner.py").read_text(
        encoding="utf-8"))
    seen = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id in ("Executor", "Scheduler"):
            kw = {k.arg: k.value for k in node.keywords}
            v = kw.get("dd_policy")
            assert isinstance(v, ast.Attribute) and v.attr == "RECORD_ONLY" \
                and v.value.id == "DDPolicy", node.func.id
            seen[node.func.id] = True
    assert seen == {"Executor": True, "Scheduler": True}


def test_busy_begin_is_wrapped_and_leaves_nothing(tmp_path):
    conn = _conn(tmp_path)
    accounting.record_snapshot(conn, now=WED, balance=1e6, equity=1e6)
    other = connect(tmp_path / "r.db")
    other.execute("PRAGMA busy_timeout=0")
    other.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("PRAGMA busy_timeout=0")
        with pytest.raises(PaperDDRecordError):
            accounting.record_snapshot(
                conn, now=WED + timedelta(minutes=1), balance=9e5,
                equity=9e5, paper_dd_threshold_pct=2.0)
    finally:
        other.rollback()
    assert _count(conn, "account_snapshots") == 1


def test_next_mtm_inherits_cut_hwm_and_daily_base_is_unchanged(tmp_path):
    conn = _conn(tmp_path)
    t0 = WED
    accounting.record_snapshot(conn, now=t0, balance=1e6, equity=1e6)
    base_before = accounting.daily_start_equity(conn, t0 + timedelta(minutes=1))
    r = accounting.record_snapshot(
        conn, now=t0 + timedelta(minutes=1), balance=9e5, equity=9e5,
        paper_dd_threshold_pct=2.0)
    assert r["trip"] is not None
    assert accounting.daily_start_equity(
        conn, t0 + timedelta(minutes=1)) == base_before
    nxt = accounting.record_snapshot(
        conn, now=t0 + timedelta(minutes=2), balance=8.9e5, equity=8.9e5,
        paper_dd_threshold_pct=2.0)
    assert nxt["hwm"] == 9e5
    assert nxt["trip"] is None


def test_trip_leaves_orders_untouched(tmp_path):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    oid = env.place_limit(price=148.00)  # 到達しない指値
    before = dict(orders.get(env.conn, oid))
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    _tick(env)
    assert len(_trips(env)) == 1
    assert dict(orders.get(env.conn, oid)) == before


def test_threshold_must_be_valid(tmp_path):
    conn = _conn(tmp_path)
    accounting.record_snapshot(conn, now=WED, balance=1e6, equity=1e6)
    for bad in (0.0, -1.0, 101.0, float("nan")):
        with pytest.raises(PaperDDRecordError):
            accounting.record_snapshot(
                conn, now=WED + timedelta(minutes=1), balance=9e5,
                equity=9e5, paper_dd_threshold_pct=bad)
    assert _count(conn, "account_snapshots") == 1


def test_threshold_of_exactly_100_percent_is_accepted(tmp_path):
    conn = _conn(tmp_path)
    accounting.record_snapshot(conn, now=WED, balance=1e6, equity=1e6)
    snap = accounting.record_snapshot(
        conn, now=WED + timedelta(minutes=1), balance=9e5, equity=9e5,
        paper_dd_threshold_pct=100.0)
    assert snap["trip"] is None
    assert _count(conn, "account_snapshots") == 2


@pytest.mark.parametrize("exc", [ValueError("x"), sqlite3.OperationalError("x"),
                                 sqlite3.IntegrityError("x")])
def test_hook_exceptions_never_stop_protection(tmp_path, monkeypatch, exc):
    from agentic_fx.core import paper_dd
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    ran = []
    monkeypatch.setattr(paper_dd, "trip_in_txn",
                        lambda *a, **k: (_ for _ in ()).throw(exc))
    monkeypatch.setattr(env.sched, "_protect_held",
                        lambda now: ran.append("exits") or True)
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    _tick(env)
    assert ran == ["exits"]
    assert _count(env.conn, "account_snapshots") == 1
    assert not env.conn.in_transaction


def test_hook_failure_after_inserting_rows_leaves_nothing(tmp_path, monkeypatch):
    from agentic_fx.core import paper_dd
    real = paper_dd.trip_in_txn
    calls = []

    def partial(conn, source, threshold):
        conn.execute("INSERT INTO account_snapshots (ts,balance,equity,hwm,"
                     "cashflow,source) VALUES (?,?,?,?,?,?)",
                     (source["ts"], 1.0, 1.0, 1.0, 0.0, "auto_dd_cut"))
        calls.append(1)
        raise RuntimeError("mid-hook")
    conn = _conn(tmp_path)
    accounting.record_snapshot(conn, now=WED, balance=1e6, equity=1e6)
    monkeypatch.setattr(paper_dd, "trip_in_txn", partial)
    with pytest.raises(PaperDDRecordError):
        accounting.record_snapshot(
            conn, now=WED + timedelta(minutes=1), balance=9e5, equity=9e5,
            paper_dd_threshold_pct=2.0)
    assert calls == [1]
    assert _count(conn, "account_snapshots") == 1
    assert real is not partial


def test_clear_for_record_only_propagates_a_marker_removal_failure(
        tmp_path, monkeypatch):
    store = StateStore(tmp_path / "state.json")
    store.update(kill_switch_latched=True)
    store._write_marker(store.load().kill_switch_generation)

    def denied():
        raise PermissionError("read-only")
    monkeypatch.setattr(store, "_remove_marker", denied)
    with pytest.raises(PermissionError):
        store.clear_for_record_only()


def test_clear_for_record_only_tolerates_a_marker_that_is_already_gone(
        tmp_path, monkeypatch):
    store = StateStore(tmp_path / "state.json")
    store.update(kill_switch_latched=True)
    store._write_marker(store.load().kill_switch_generation)

    def gone():
        raise FileNotFoundError("raced")
    monkeypatch.setattr(store, "_remove_marker", gone)
    assert store.clear_for_record_only() == (True, True)


def test_clear_for_record_only_treats_an_empty_object_marker_as_present(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.update(kill_switch_latched=True)
    store._marker.write_text("{}", encoding="utf-8")
    assert store.reconcile_marker() == {}
    assert store.clear_for_record_only() == (True, True)
    assert store.reconcile_marker() is None
    assert store.load().kill_switch_latched is False


def test_clear_for_record_only_removes_an_empty_object_marker_when_not_latched(
        tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.update(kill_switch_latched=False)
    store._marker.write_text("{}", encoding="utf-8")
    assert store.clear_for_record_only() == (False, True)
    assert not store._marker.exists()


def test_clear_for_record_only_propagates_a_save_failure(tmp_path, monkeypatch):
    store = StateStore(tmp_path / "state.json")
    store.update(kill_switch_latched=True)

    def denied(state):
        raise PermissionError("read-only")
    monkeypatch.setattr(store, "save", denied)
    with pytest.raises(PermissionError):
        store.clear_for_record_only()


def test_clear_for_record_only_propagates_a_state_read_failure(
        tmp_path, monkeypatch):
    store = StateStore(tmp_path / "state.json")
    store.update(kill_switch_latched=True)

    def unreadable():
        raise OSError("unreadable")
    monkeypatch.setattr(store, "_load_unlocked", unreadable)
    with pytest.raises(OSError):
        store.clear_for_record_only()
