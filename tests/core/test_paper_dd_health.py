"""口座記録の故障状態 (PaperDDHealth) の遷移・拒否・tick 継続・残存 transaction。"""
import threading
from datetime import timedelta

import pytest

from agentic_fx.core import paper_dd
from agentic_fx.core.contracts import Origin, TradeIntent
from agentic_fx.core.paper_dd import (
    DDPolicy, HEALTH_FAILED, HEALTH_OK, HEALTH_UNVERIFIED, PaperDDHealth,
    REASON_RECORD_FAILED, REASON_UNVERIFIED)
from agentic_fx.store import missions, orders
from tests.core.test_paper_dd_record_only import (
    THRESHOLD, _count, _dd_equity, _events, _set_equity, _tick)
from tests.core.test_scheduler import WED, Env


def _fail_trip(monkeypatch):
    def boom(*a, **k):
        raise ValueError("injected")
    monkeypatch.setattr(paper_dd, "trip_in_txn", boom)


def _health(env):
    return env.health.snapshot()


def _open_market(env):
    it = TradeIntent.from_llm_dict(
        {"action": "open", "pair": "USDJPY", "direction": "long",
         "entry_type": "market", "horizon": "day", "stop_loss": 147.80,
         "take_profit": 150.50, "reasoning": "t"}, origin=Origin.SCHEDULER)
    mid = missions.start(env.conn, "trade", "local", "m", env.base)
    with env.lock:
        return env.executor.handle_intent(it, mid)


# ---- 状態機械の単体 ----

def test_health_requires_core_lock_for_check_and_marks():
    h = PaperDDHealth(threading.RLock())
    with pytest.raises(AssertionError):
        h.check()
    with pytest.raises(AssertionError):
        h.record_valid(WED)
    with pytest.raises(AssertionError):
        h.record_failure(WED, "x")
    assert h.snapshot()["state"] == HEALTH_UNVERIFIED  # snapshot は lock 不要


def test_transition_table_events():
    lock = threading.RLock()
    h = PaperDDHealth(lock)
    with lock:
        assert h.check() == REASON_UNVERIFIED
        assert h.record_valid(WED) is None            # unverified -> ok
        assert h.check() is None
        assert h.record_failure(WED, "r") == "failed"  # ok -> failed
        assert h.record_failure(WED, "r") is None      # failed -> failed
        assert h.snapshot()["failures"] == 2
        since = h.snapshot()["since"]
        h.note_skipped("stale")                        # failed のまま
        assert h.snapshot()["state"] == HEALTH_FAILED
        assert h.snapshot()["since"] == since
        assert h.check() == REASON_RECORD_FAILED
        assert h.record_valid(WED) == "restored"       # failed -> ok
        assert h.snapshot()["last_reason"] is None
        assert [(x["from"], x["to"]) for x in h.history()] == [
            (HEALTH_UNVERIFIED, HEALTH_OK), (HEALTH_OK, HEALTH_FAILED),
            (HEALTH_FAILED, HEALTH_OK)]


def test_unverified_failure_goes_to_failed():
    lock = threading.RLock()
    h = PaperDDHealth(lock)
    with lock:
        assert h.record_failure(WED, "r") == "failed"
        assert h.record_valid(WED) == "restored"


# ---- 起動直後 (未検証) ----

def test_unverified_blocks_open_and_fill_until_first_valid_mtm(tmp_path):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY, health_verified=False)
    r = _open_market(env)
    assert r["result"] == "rejected"
    assert any(REASON_UNVERIFIED in x for x in r["reasons"])
    # MTM が正常 commit する tick の同じ tick で解除され、その後は通る
    _tick(env, 1)
    assert env.health.snapshot()["state"] == HEALTH_OK
    assert "paper_dd_record_restored" not in _events(env)  # 起動直後は通知しない
    r = _open_market(env)
    assert r["result"] == "opened", r["reasons"]


# ---- 故障 ----

def test_record_failure_blocks_open_in_same_tick_and_recovers(tmp_path, monkeypatch):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    with monkeypatch.context() as m:
        _fail_trip(m)
        _tick(env, 1)
    assert _health(env)["state"] == HEALTH_FAILED
    assert _count(env.conn, "paper_dd_trips") == 0
    assert _count(env.conn, "account_snapshots") == 1  # MTM ごと rollback
    assert "paper_dd_record_failed" in _events(env)
    r = _open_market(env)
    assert r["result"] == "rejected"
    assert any(REASON_RECORD_FAILED in x for x in r["reasons"])
    _tick(env, 2)                                      # 回復 (trip も確定)
    assert _health(env)["state"] == HEALTH_OK
    assert _count(env.conn, "paper_dd_trips") == 1
    assert _events(env).count("paper_dd_record_restored") == 1
    assert _events(env).count("paper_dd_record_failed") == 1


def test_failed_tick_blocks_fill_and_still_runs_exits(tmp_path, monkeypatch):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    oid = env.place_limit(price=148.20)
    ran = []
    monkeypatch.setattr(env.sched, "_protect_held",
                        lambda now: ran.append(1) or True)
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    with monkeypatch.context() as m:
        _fail_trip(m)
        _tick(env, 1)
    assert ran == [1]
    assert orders.get(env.conn, oid)["status"] == "pending_fill"


def test_stale_or_error_does_not_restore_failed(tmp_path, monkeypatch):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    with monkeypatch.context() as m:
        _fail_trip(m)
        _set_equity(env, _dd_equity(THRESHOLD + 1))
        _tick(env, 1)
    monkeypatch.setattr(env.sched, "_evaluate_positions",
                        lambda now: (_ for _ in ()).throw(RuntimeError("x")))
    _tick(env, 2)
    assert _health(env)["state"] == HEALTH_FAILED
    assert _health(env)["last_reason"] == "mark_to_market_error"


def test_record_failure_when_already_failed_writes_no_second_activity(
        tmp_path, monkeypatch):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    _set_equity(env, _dd_equity(THRESHOLD + 1))
    with monkeypatch.context() as m:
        _fail_trip(m)
        _tick(env, 1)
        _tick(env, 2)
    assert _events(env).count("paper_dd_record_failed") == 1
    assert _health(env)["failures"] == 2


def test_residual_transaction_stops_rest_of_tick_until_cleared(
        tmp_path, monkeypatch):
    env = Env(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    ran = []
    monkeypatch.setattr(env.sched, "_protect_held",
                        lambda now: ran.append(1) or True)
    # 失敗の後も transaction が残る状況を作る (rollback が効かない接続)
    real_conn = env.conn

    class Dirty:
        def __init__(self):
            self.stuck = True

        def __getattr__(self, name):
            return getattr(real_conn, name)

        @property
        def in_transaction(self):
            return self.stuck

        def rollback(self):
            if self.stuck:
                raise RuntimeError("cannot rollback")
            real_conn.rollback()

    dirty = Dirty()
    env.sched.conn = dirty
    import agentic_fx.core.accounting as acc

    def fail(*a, **k):
        raise paper_dd.PaperDDRecordError("x")
    with monkeypatch.context() as m:
        m.setattr(acc, "record_snapshot", fail)
        _tick(env, 1)
        assert ran == [1]                    # 保護は記録の失敗より前に済んでいる
        assert env.sched._dirty_txn is True
        _tick(env, 2)                        # まだ残存 -> 入口で止まる
        assert ran == [1]
    dirty.stuck = False                      # 解消
    _tick(env, 3)
    assert env.sched._dirty_txn is False
    assert ran == [1, 1]
    assert _health(env)["state"] == HEALTH_OK


# ---- 故障の原因 (残存 transaction) と通知の遷移 ----

def _codes(h):
    return [e["code"] for e in h.pending_events()]


def _locked(h, fn, *a):
    with h._lock:
        return fn(*a)


@pytest.mark.parametrize("start", ["unverified", "ok"])
def test_a_residual_failure_is_notified_as_residual_and_carries_its_cause(start):
    h = PaperDDHealth(threading.RLock())
    if start == "ok":
        _locked(h, h.record_valid, WED)
    assert _locked(h, h.note_residual, WED) == "failed"
    assert _codes(h) == ["residual"]
    snap = h.snapshot()
    assert snap["state"] == HEALTH_FAILED and snap["cause"] == "residual"
    assert snap["failures"] == 0


def test_a_residual_after_an_ordinary_failure_is_notified_once_and_keeps_since():
    h = PaperDDHealth(threading.RLock())
    _locked(h, h.record_valid, WED)
    _locked(h, h.record_failure, WED, "x")
    assert _codes(h) == ["failed"] and h.snapshot()["cause"] == "record"
    since = h.snapshot()["since"]
    assert _locked(h, h.note_residual, WED + timedelta(minutes=1)) == "failed"
    assert _codes(h) == ["failed", "residual"]
    assert h.snapshot()["since"] == since and h.snapshot()["cause"] == "residual"
    _locked(h, h.note_residual, WED + timedelta(minutes=2))
    _locked(h, h.record_failure, WED + timedelta(minutes=3), "x")
    assert _codes(h) == ["failed", "residual"]
    _locked(h, h.record_valid, WED + timedelta(minutes=4))
    assert _codes(h) == ["failed", "residual", "restored"]
    assert h.snapshot()["cause"] is None


def test_an_ordinary_failure_after_a_residual_does_not_downgrade_the_cause():
    h = PaperDDHealth(threading.RLock())
    _locked(h, h.record_valid, WED)
    _locked(h, h.note_residual, WED)
    _locked(h, h.record_failure, WED, "x")
    assert h.snapshot()["cause"] == "residual" and _codes(h) == ["residual"]


def test_an_ordinary_failure_has_the_record_cause():
    h = PaperDDHealth(threading.RLock())
    _locked(h, h.record_valid, WED)
    _locked(h, h.record_failure, WED, "x")
    assert h.snapshot()["cause"] == "record"


def test_an_armed_restore_notice_fires_on_the_first_ok_only():
    h = PaperDDHealth(threading.RLock())
    _locked(h, h.arm_restore_notice)
    _locked(h, h.record_valid, WED)
    assert _codes(h) == ["restored"]
    _locked(h, h.record_failure, WED, "x")
    _locked(h, h.record_valid, WED)
    assert _codes(h) == ["restored", "failed", "restored"]


def test_an_unarmed_first_ok_is_not_notified_and_a_failure_disarms():
    h = PaperDDHealth(threading.RLock())
    _locked(h, h.record_valid, WED)
    assert _codes(h) == []
    h2 = PaperDDHealth(threading.RLock())
    _locked(h2, h2.arm_restore_notice)
    _locked(h2, h2.record_failure, WED, "x")
    _locked(h2, h2.record_valid, WED)
    assert _codes(h2) == ["failed", "restored"]
