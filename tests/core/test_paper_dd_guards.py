"""paper の DD 記録専用規則の守りを個別に固定する test。

構築時の整合検査、executor から gate への方針の配線、記録専用の scheduler の約定、
rollback 失敗時の例外の優先順位、残存 transaction の扱い、作動台帳の値。
"""
import sqlite3
import threading
from datetime import timedelta

import pytest

from agentic_fx.activity import ActivityLog
from agentic_fx.core import accounting, paper_dd
from agentic_fx.core.accounting import record_snapshot
from agentic_fx.core.contracts import Origin, TradeIntent
from agentic_fx.core.executor import Executor, intent_payload
from agentic_fx.core.notifier import Notifier
from agentic_fx.core.paper_broker import PaperBroker
from agentic_fx.core.paper_dd import (
    DDPolicy, HEALTH_FAILED, HEALTH_OK, PaperDDHealth, PaperDDRecordError,
    REASON_RECORD_FAILED, REASON_TRANSACTION_RESIDUAL, REASON_UNVERIFIED)
from agentic_fx.core.scheduler import Scheduler
from agentic_fx.store import intents as intents_store
from agentic_fx.store import missions, orders
from agentic_fx.store.db import connect, init_db
from agentic_fx.store.state import StateStore
from tests.core.test_paper_dd_record_only import (
    THRESHOLD, _count, _events, _set_equity, _tick)
from tests.core.test_paper_dd_residual import FailingRollbackConn, _make_env
from tests.core.test_scheduler import (
    SETTINGS, WED, Env as _SchedulerEnv, _default_rate_fn)
from agentic_fx.core.fill_quotes import CONFIGURED_SPREAD_ONLY


def _rate_fn(ccy, account_ccy, now, **_ignored):
    return _default_rate_fn(ccy, account_ccy, now)


def Env(tmp_path, **kwargs):  # noqa: N802 — gather 経路の deadline_check を受ける rate_fn
    kwargs.setdefault("rate_fn", _rate_fn)
    return _SchedulerEnv(tmp_path, **kwargs)


def _drawdown_without_daily_loss(env):
    """HWM を押し上げてから戻し、DD は閾値超・日初比の損失は 0 にする。"""
    record_snapshot(env.conn, now=WED, balance=1_050_000, equity=1_050_000)
    record_snapshot(env.conn, now=WED, balance=1_000_000, equity=1_000_000)
    assert accounting.drawdown_kill_reached(1_000_000, 1_050_000, THRESHOLD)


def _market_intent():
    return TradeIntent.from_llm_dict(
        {"action": "open", "pair": "USDJPY", "direction": "long",
         "entry_type": "market", "horizon": "day", "stop_loss": 147.80,
         "take_profit": 150.50, "reasoning": "t"}, origin=Origin.SCHEDULER)


def _open_direct(env, intent=None):
    intent = intent or _market_intent()
    mid = missions.start(env.conn, "trade", "local", "m", env.base)
    with env.lock:
        return env.executor.handle_intent(intent, mid)


def _open_from_snapshot(env, intent=None):
    from dataclasses import replace
    intent = intent or _market_intent()
    intent = replace(intent, ref_price=env.executor.quote_fn(intent.pair).ask)
    mid = missions.start(env.conn, "trade", "local", "m", env.base)
    iid = intents_store.insert(env.conn, mid, intent_payload(intent), env.base,
                               action=intent.action.value)
    with env.lock:
        snap = env.executor.gather_open_snapshot(intent, exposure_pairs=[])
        return env.executor.open_from_snapshot(
            intent, iid, snap, max_snapshot_age_sec=999.0)


def _latest_reject_reason(env):
    return env.conn.execute(
        "SELECT reject_reason FROM trade_intents ORDER BY id DESC LIMIT 1"
    ).fetchone()["reject_reason"]


# ---- 構築時の整合検査 ----

def _executor_kwargs(tmp_path):
    conn = connect(tmp_path / "x.db")
    init_db(conn)
    return dict(
        conn=conn, broker=PaperBroker(conn, SETTINGS, object()),
        settings=SETTINGS, state_store=StateStore(tmp_path / "s.json"),
        activity=ActivityLog(tmp_path / "a.log"),
        notifier=Notifier(enabled=False, webhook_url=None), clock=object(),
        quote_fn=lambda p: None, spec_fn=lambda p: None,
        rate_fn=lambda *a, **k: None)


def test_executor_requires_health_exactly_when_record_only(tmp_path):
    kw = _executor_kwargs(tmp_path)
    health = PaperDDHealth(threading.RLock())
    assert Executor(dd_policy=DDPolicy.RECORD_ONLY, paper_dd_health=health,
                    **kw).paper_dd_health is health
    assert Executor(dd_policy=DDPolicy.LATCH, **kw).paper_dd_health is None
    with pytest.raises(ValueError):
        Executor(dd_policy=DDPolicy.RECORD_ONLY, **kw)
    with pytest.raises(ValueError):
        Executor(dd_policy=DDPolicy.RECORD_ONLY, paper_dd_health=None, **kw)
    with pytest.raises(ValueError):
        Executor(dd_policy=DDPolicy.LATCH, paper_dd_health=health, **kw)


def test_scheduler_requires_the_same_health_instance_as_the_executor(tmp_path):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    common = dict(conn=env.conn, executor=env.executor, settings=SETTINGS,
                  dd_policy=DDPolicy.RECORD_ONLY, state_store=env.state,
                  activity=env.sched.activity, bars_fn=lambda p: None,
                  on_trade_mission=lambda: None, on_news_cycle=None,
                  on_econ_cycle=None)
    same = Scheduler(fill_quotes=CONFIGURED_SPREAD_ONLY, paper_dd_health=env.health, **common)
    assert same.paper_dd_health is env.health
    with pytest.raises(ValueError):
        Scheduler(fill_quotes=CONFIGURED_SPREAD_ONLY, paper_dd_health=PaperDDHealth(threading.RLock()), **common)
    with pytest.raises(ValueError):
        Scheduler(fill_quotes=CONFIGURED_SPREAD_ONLY, paper_dd_health=None, **common)
    latch = Env(tmp_path / "latch", dd_policy=DDPolicy.LATCH)
    with pytest.raises(ValueError):
        Scheduler(
            conn=latch.conn, executor=latch.executor, settings=SETTINGS,
            dd_policy=DDPolicy.LATCH, state_store=latch.state,
            activity=latch.sched.activity, bars_fn=lambda p: None,
            on_trade_mission=lambda: None, on_news_cycle=None,
            fill_quotes=CONFIGURED_SPREAD_ONLY, on_econ_cycle=None,
            paper_dd_health=PaperDDHealth(threading.RLock()))


# ---- executor から gate への方針の配線 ----

def test_record_only_open_is_not_rejected_for_drawdown_through_either_entry(
        tmp_path):
    for name, open_fn in (("direct", _open_direct),
                          ("snapshot", _open_from_snapshot)):
        env = Env(tmp_path / name, dd_policy=DDPolicy.RECORD_ONLY)
        _drawdown_without_daily_loss(env)
        out = open_fn(env)
        assert out["result"] == "opened", (name, out["reasons"])
        assert env.state.load().kill_switch_latched is False


def test_latch_open_still_rejects_and_latches_at_the_same_drawdown(tmp_path):
    for name, open_fn in (("direct", _open_direct),
                          ("snapshot", _open_from_snapshot)):
        env = Env(tmp_path / name, dd_policy=DDPolicy.LATCH)
        _drawdown_without_daily_loss(env)
        out = open_fn(env)
        assert out["result"] == "rejected"
        assert any("kill switch: drawdown" in r for r in out["reasons"])
        assert env.state.load().kill_switch_latched is True


# ---- 記録専用の scheduler: 作動後でない口座の DD でも約定は続く ----

def _stale_evaluation(env):
    env.sched._evaluate_positions = lambda now: (1_000_000.0, 0.0, True)


def test_record_only_fills_a_limit_while_the_account_is_in_drawdown(tmp_path):
    """MTM が保存されない tick (cut が入らない) でも、DD を理由に約定を止めない。"""
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    oid = env.place_limit(price=148.20)
    _drawdown_without_daily_loss(env)
    _stale_evaluation(env)
    _tick(env, 1)
    assert orders.get(env.conn, oid)["status"] == "open"
    assert "drawdown_fill_hold" not in _events(env)
    assert env.state.load().kill_switch_latched is False
    assert _count(env.conn, "paper_dd_trips") == 0


def test_latch_holds_the_same_fill_in_the_same_account(tmp_path):
    env = Env(tmp_path, dd_policy=DDPolicy.LATCH)
    oid = env.place_limit(price=148.20)
    _drawdown_without_daily_loss(env)
    _stale_evaluation(env)
    _tick(env, 1)
    assert orders.get(env.conn, oid)["status"] == "pending_fill"
    assert "drawdown_fill_hold" in _events(env)


# ---- trip_in_txn の入口と台帳の値 ----

@pytest.mark.parametrize("field", ["equity", "hwm", "balance"])
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
def test_trip_in_txn_rejects_non_finite_values_before_deciding(
        tmp_path, field, bad):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    record_snapshot(conn, now=WED, balance=1e6, equity=1e6)
    source = {"id": 1, "ts": (WED + timedelta(minutes=1)).isoformat(),
              "balance": 9e5, "equity": 9e5, "hwm": 1e6, "cashflow": 0.0,
              "source": "paper"}
    source[field] = bad
    with pytest.raises(PaperDDRecordError):
        paper_dd.trip_in_txn(conn, source, THRESHOLD)
    assert _count(conn, "paper_dd_trips") == 0
    assert _count(conn, "account_snapshots") == 1


@pytest.mark.parametrize("hwm", [0.0, -5.0])
def test_trip_in_txn_ignores_a_non_positive_hwm(tmp_path, hwm):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    record_snapshot(conn, now=WED, balance=1e6, equity=1e6)
    source = {"id": 1, "ts": (WED + timedelta(minutes=1)).isoformat(),
              "balance": 9e5, "equity": 9e5, "hwm": hwm, "cashflow": 0.0,
              "source": "paper"}
    assert paper_dd.trip_in_txn(conn, source, THRESHOLD) is None
    assert _count(conn, "paper_dd_trips") == 0
    assert _count(conn, "account_snapshots") == 1


def test_ledger_row_records_the_cut_amount_and_percentage(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    record_snapshot(conn, now=WED, balance=1e6, equity=1e6)
    result = record_snapshot(
        conn, now=WED + timedelta(minutes=1), balance=9e5, equity=9e5,
        paper_dd_threshold_pct=THRESHOLD)
    row = conn.execute("SELECT * FROM paper_dd_trips").fetchone()
    assert row["id"] == result["trip"]["id"]
    assert row["cut"] == pytest.approx(1e5)
    assert row["cut_pct"] == pytest.approx(10.0)
    assert row["hwm_before"] == 1e6 and row["hwm_after"] == 9e5
    assert row["drawdown_pct"] == pytest.approx(10.0)
    assert row["threshold_pct"] == THRESHOLD
    assert row["cut"] == row["hwm_before"] - row["hwm_after"]


# ---- rollback が失敗したときの例外の優先順位 ----

def _failing_conn(tmp_path):
    conn = connect(tmp_path / "f.db", factory=FailingRollbackConn)
    init_db(conn)
    record_snapshot(conn, now=WED, balance=1e6, equity=1e6)
    return conn


def _record(conn, **kw):
    return accounting.record_snapshot(
        conn, now=WED + timedelta(minutes=1), balance=1e6, equity=1e6, **kw)


def test_interrupt_from_rollback_wins_over_an_ordinary_record_failure(tmp_path):
    conn = _failing_conn(tmp_path)
    conn.fail_rollback = True
    conn.rollback_error = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        _record(conn, paper_dd_threshold_pct=-1.0)
    assert conn.commit_blocked


def test_rollback_failure_wins_when_the_original_is_an_interrupt(
        tmp_path, monkeypatch):
    conn = _failing_conn(tmp_path)
    conn.fail_rollback = True

    def interrupted(*a, **k):
        raise KeyboardInterrupt()
    monkeypatch.setattr(paper_dd, "trip_in_txn", interrupted)
    with pytest.raises(BaseException) as caught:  # noqa: PT011
        _record(conn, paper_dd_threshold_pct=THRESHOLD)
    assert isinstance(caught.value, sqlite3.OperationalError)
    assert conn.commit_blocked


def test_without_the_record_only_rule_a_rollback_failure_is_what_propagates(
        tmp_path):
    conn = _failing_conn(tmp_path)
    conn.fail_rollback = True
    with pytest.raises(sqlite3.OperationalError):
        accounting.record_snapshot(
            conn, now=WED - timedelta(minutes=1), balance=1e6, equity=1e6)
    assert conn.commit_blocked


def test_a_record_error_raised_by_the_hook_is_not_wrapped_again(
        tmp_path, monkeypatch):
    conn = _failing_conn(tmp_path)

    def failing(*a, **k):
        raise PaperDDRecordError("original")
    monkeypatch.setattr(paper_dd, "trip_in_txn", failing)
    with pytest.raises(PaperDDRecordError) as caught:
        _record(conn, paper_dd_threshold_pct=THRESHOLD)
    assert str(caught.value) == "original"
    assert caught.value.__cause__ is None


# ---- scheduler: 故障として数える例外・見送りの記録 ----

def test_only_a_record_error_counts_as_an_account_record_failure(
        tmp_path, monkeypatch):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    ran = []
    monkeypatch.setattr(env.sched, "_protect_held",
                        lambda now: ran.append(1) or True)

    def unexpected(*a, **k):
        raise RuntimeError("not a record error")
    monkeypatch.setattr(accounting, "record_snapshot", unexpected)
    _tick(env, 1)
    assert ran == [1]
    assert "mark_to_market_error" in _events(env)
    snap = env.health.snapshot()
    assert snap["state"] == HEALTH_OK and snap["failures"] == 0
    assert "paper_dd_record_failed" not in _events(env)


def test_an_evaluation_error_leaves_the_health_state_unchanged(
        tmp_path, monkeypatch):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)

    def boom(now):
        raise RuntimeError("x")
    monkeypatch.setattr(env.sched, "_evaluate_positions", boom)
    before = env.health.snapshot()
    _tick(env, 1)
    after = env.health.snapshot()
    assert after["state"] == before["state"] == HEALTH_OK
    assert after["failures"] == before["failures"] == 0
    assert after["since"] is None
    assert after["last_reason"] == "mark_to_market_error"
    assert "paper_dd_record_failed" not in _events(env)
    assert _count(env.conn, "account_snapshots") == 1


def test_trip_skipped_is_noted_once_per_change_of_state(tmp_path):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    _set_equity(env, -5.0)
    _tick(env, 1)
    assert _events(env).count("paper_dd_trip_skipped") == 1
    _tick(env, 2)
    assert _events(env).count("paper_dd_trip_skipped") == 1
    _set_equity(env, 1_000_000.0)
    _tick(env, 3)
    _set_equity(env, -5.0)
    _tick(env, 4)
    assert _events(env).count("paper_dd_trip_skipped") == 2


# ---- 共有末尾の最終検査 ----

def _degrade_health_just_before_the_gate(env, monkeypatch):
    """入口の検査を通ったあと、gate の直前で口座記録が故障する。"""
    real = accounting.daily_start_equity

    def degrading(conn, now, **kw):
        with env.lock:
            env.health.record_failure(now, "late")
        return real(conn, now, **kw)
    monkeypatch.setattr(accounting, "daily_start_equity", degrading)


@pytest.mark.parametrize("open_fn", [_open_direct, _open_from_snapshot])
def test_health_failing_after_the_entry_check_still_rejects_the_open(
        tmp_path, monkeypatch, open_fn):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    _degrade_health_just_before_the_gate(env, monkeypatch)
    out = open_fn(env)
    assert out["result"] == "rejected"
    assert out["reasons"] == [f"{REASON_RECORD_FAILED} (fail closed)"]
    assert _latest_reject_reason(env) == f"{REASON_RECORD_FAILED} (fail closed)"
    assert _count(env.conn, "orders") == 0


@pytest.mark.parametrize("open_fn", [_open_direct, _open_from_snapshot])
def test_rejection_text_marks_the_state_as_fail_closed(tmp_path, open_fn):
    env = Env(tmp_path / "unverified", dd_policy=DDPolicy.RECORD_ONLY,
              health_verified=False)
    out = open_fn(env)
    assert out["reasons"] == [f"{REASON_UNVERIFIED} (fail closed)"]
    assert _latest_reject_reason(env) == f"{REASON_UNVERIFIED} (fail closed)"
    env = Env(tmp_path / "failed", dd_policy=DDPolicy.RECORD_ONLY)
    with env.lock:
        env.health.record_failure(WED, "r")
    out = open_fn(env)
    assert out["reasons"] == [f"{REASON_RECORD_FAILED} (fail closed)"]
    assert _latest_reject_reason(env) == f"{REASON_RECORD_FAILED} (fail closed)"


# ---- 残存 transaction ----

def test_a_transaction_the_failed_record_left_behind_blocks_commits(
        tmp_path, monkeypatch):
    """record_snapshot が transaction を残したまま失敗し、rollback もできないとき、
    scheduler 自身が接続に commit を拒否させる。"""
    env = _make_env(tmp_path)
    ran = []
    monkeypatch.setattr(env.sched, "_protect_held",
                        lambda now: ran.append(1) or True)

    def leave_open(conn, **kw):
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO account_snapshots (ts,balance,equity,hwm,cashflow,"
            "source) VALUES (?,?,?,?,?,?)",
            ((WED + timedelta(minutes=1)).isoformat(), 1.0, 1.0, 1.0, 0.0,
             "auto_dd_cut"))
        raise PaperDDRecordError("left open")
    monkeypatch.setattr(accounting, "record_snapshot", leave_open)
    env.conn.fail_rollback = True
    _tick(env, 1)
    assert env.conn.in_transaction
    assert env.conn.commit_blocked
    with pytest.raises(sqlite3.OperationalError):
        env.conn.commit()
    assert ran == [1]
    snap = env.health.snapshot()
    assert snap["state"] == HEALTH_FAILED
    assert snap["last_reason"] == REASON_TRANSACTION_RESIDUAL
    assert snap["failures"] == 1


def test_residual_found_at_the_tick_entry_marks_health_and_notes_it(tmp_path):
    env = _make_env(tmp_path)
    env.conn.execute("BEGIN IMMEDIATE")
    env.conn.fail_rollback = True
    env.sched._dirty_txn = True
    assert env.health.snapshot()["state"] == HEALTH_OK
    with env.lock:
        assert env.sched.settle_residual(WED + timedelta(minutes=1)) is False
    snap = env.health.snapshot()
    assert snap["state"] == HEALTH_FAILED
    assert snap["last_reason"] == REASON_TRANSACTION_RESIDUAL
    assert snap["failures"] == 0
    assert _events(env).count("paper_dd_record_failed") == 1
    with env.lock:
        env.sched.settle_residual(WED + timedelta(minutes=2))
    assert _events(env).count("paper_dd_record_failed") == 1
