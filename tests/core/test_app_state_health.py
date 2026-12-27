"""稼働中に状態ファイルを読めなくなったとき、新しいリスクと判断を止め、保護は続ける。"""
import fcntl
import json
import os
from datetime import timedelta

import pytest

from agentic_fx.core.app_state_health import (
    MISSING, OK, SETTINGS_HOLD_STATE, UNAVAILABLE_STATE, UNOBSERVED, UNREADABLE, AppStateHealth,
    classify_state_failure)
from agentic_fx.core.contracts import Bar, Origin, TradeIntent
from agentic_fx.store import missions, orders
from agentic_fx.store.state import (
    AppState, LockUnavailable, StateError, StateLockCancelled, StateLockTimeout,
    StateMissing, StateStore)
from tests.core.test_scheduler import FRI, SAT, WED, Env, _seed_decision_bar

REACH = dict(o=148.30, h=148.35, l=148.15, c=148.25)
DEEP_JSON = "[" * 100_000


def _bar(ts, **kw):
    v = {**REACH, **kw}
    return Bar("USDJPY", "1m", ts, v["o"], v["h"], v["l"], v["c"], 100)


def _wire(env, *, observe=False):
    """Env の scheduler・executor を、稼働中と同じ must_exist の store と観測値で配線する。"""
    path = env.tmp_path / "state.json"
    store = StateStore(path, must_exist=True)
    store.save(AppState(initialized=True))
    notes = []
    health = AppStateHealth(store, note=lambda *a: notes.append(a))
    fn = health.gate(lambda: "ready")
    env.state = store
    env.sched.state = store
    env.executor.state = store
    env.sched.state_fn = fn
    env.executor.state_fn = fn
    env.sched.app_state_health = health
    env.health_notes = notes
    env.app_health = health
    if observe:
        health.observe()
        notes.clear()
    return health


def _path(env):
    return env.tmp_path / "state.json"


def _break(env, how):
    if how == "missing":
        _path(env).unlink()
    elif how == "corrupt":
        _path(env).write_text("{not json", encoding="utf-8")
    elif how == "deep":
        _path(env).write_text(DEEP_JSON, encoding="utf-8")
    else:
        raise AssertionError(how)


def _restore(env):
    _path(env).write_text(json.dumps(
        {"initialized": True, "kill_switch_latched": False}), encoding="utf-8")


def _tick(env, minutes=1):
    env.bars["USDJPY"] = _bar(WED + timedelta(minutes=minutes - 1))
    env.sched.tick(WED + timedelta(minutes=minutes))


def _status(env, oid):
    return orders.get(env.conn, oid)["status"]


def _swing_open(env):
    return orders.insert(
        env.conn, pair="USDJPY", direction="long", entry_type="market",
        horizon="swing", status="open", now=WED, quantity=0.1,
        avg_fill_price=148.20, stop_loss=147.80, take_profit=149.00)


def _hold_lock(env):
    fd = os.open(str(_path(env)) + ".lock", os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


BREAKS = ["missing", "corrupt", "deep"]
EXPECTED = {"missing": MISSING, "corrupt": UNREADABLE, "deep": UNREADABLE}


# ---- 分類 ------------------------------------------------------------

@pytest.mark.parametrize("previous", [UNOBSERVED, OK, MISSING, UNREADABLE])
@pytest.mark.parametrize("exc", [StateLockTimeout("t"), StateLockCancelled("c")])
def test_lock_deadline_and_cancel_keep_the_previous_value(exc, previous):
    assert classify_state_failure(exc, previous) == previous


def test_missing_is_missing_even_though_it_is_a_state_error():
    assert isinstance(StateMissing("x"), StateError)
    assert classify_state_failure(StateMissing("x"), OK) == MISSING


@pytest.mark.parametrize("exc", [
    StateError("bad"), LockUnavailable("lock"), ValueError("json"),
    OSError("disk"), RecursionError("deep"), RuntimeError("boom")])
def test_every_other_exception_is_unreadable(exc):
    assert classify_state_failure(exc, OK) == UNREADABLE


def test_lock_errors_are_state_errors_so_the_order_of_the_checks_matters():
    # StateError を先に見ると、期限・中止が unreadable に化ける
    assert issubclass(StateLockTimeout, StateError)
    assert issubclass(StateLockCancelled, StateError)
    assert issubclass(LockUnavailable, StateError)
    assert classify_state_failure(StateLockTimeout("t"), OK) == OK
    assert classify_state_failure(LockUnavailable("l"), OK) == UNREADABLE


# ---- 観測 ------------------------------------------------------------

def test_initial_value_is_unobserved_and_stops_new_risk(tmp_path):
    env = Env(tmp_path)
    health = _wire(env)
    assert health.value == UNOBSERVED
    assert health.ok is False
    assert env.sched.state_fn() == UNAVAILABLE_STATE
    assert env.executor.state_fn() == UNAVAILABLE_STATE
    assert health.observe() == OK
    assert env.sched.state_fn() == "ready"


def test_first_ok_after_unobserved_is_not_a_transition(tmp_path):
    env = Env(tmp_path)
    health = _wire(env)
    health.observe()
    assert env.health_notes == []


@pytest.mark.parametrize("how", BREAKS)
def test_observation_records_each_change_once(tmp_path, how):
    env = Env(tmp_path)
    health = _wire(env)
    health.observe()
    _break(env, how)
    health.observe()
    health.observe()
    assert health.value == EXPECTED[how]
    assert [n[:2] for n in env.health_notes] == [(OK, EXPECTED[how])]
    _restore(env)
    health.observe()
    assert [n[:2] for n in env.health_notes] == [
        (OK, EXPECTED[how]), (EXPECTED[how], OK)]


def test_observation_never_raises_even_if_the_note_does(tmp_path):
    env = Env(tmp_path)
    health = _wire(env)
    health.observe()
    health._note = lambda *a: (_ for _ in ()).throw(RuntimeError("log"))
    _break(env, "missing")
    assert health.observe() == MISSING


def test_observation_survives_any_exception_from_the_store(tmp_path, monkeypatch):
    env = Env(tmp_path)
    health = _wire(env)
    monkeypatch.setattr(
        env.state, "load",
        lambda **kw: (_ for _ in ()).throw(MemoryError("x")))
    assert health.observe() == UNREADABLE


def test_lock_contention_leaves_the_value_as_it_was_and_never_waits(tmp_path):
    env = Env(tmp_path)
    health = _wire(env)
    health.observe()
    fd = _hold_lock(env)
    try:
        _break(env, "missing")
        assert health.observe() == OK
    finally:
        os.close(fd)
    assert health.observe() == MISSING


def test_contention_before_the_first_observation_stays_unobserved(tmp_path):
    env = Env(tmp_path)
    health = _wire(env)
    fd = _hold_lock(env)
    try:
        assert health.observe() == UNOBSERVED
    finally:
        os.close(fd)
    assert env.health_notes == []


def test_missing_parent_directory_is_missing(tmp_path):
    store = StateStore(tmp_path / "gone" / "app_state.json", must_exist=True)
    assert AppStateHealth(store).observe() == MISSING


def test_lock_file_alone_is_missing(tmp_path):
    env = Env(tmp_path)
    health = _wire(env)
    health.observe()
    _path(env).unlink()
    assert os.path.exists(str(_path(env)) + ".lock")
    assert health.observe() == MISSING


# ---- tick: 止めるもの ----------------------------------------------------

@pytest.mark.parametrize("how", BREAKS)
def test_decision_and_cursor_wait_and_resume_with_the_latest_one(tmp_path, how):
    env = Env(tmp_path, seed_cron_bar=False)
    _wire(env)
    _seed_decision_bar(env, WED - timedelta(hours=1))
    env.sched.tick(WED + timedelta(seconds=1))
    assert env.trade_calls == 0
    _break(env, how)
    env.sched.tick(WED + timedelta(seconds=30))
    assert env.trade_calls == 0
    assert ("USDJPY", "1h") not in env.sched._cron_watermarks
    _seed_decision_bar(env, WED)
    env.sched.tick(WED + timedelta(hours=1, seconds=30))
    assert env.trade_calls == 0
    _restore(env)
    env.sched.tick(WED + timedelta(hours=1, minutes=1, seconds=30))
    assert env.trade_reasons == ["cron"]
    assert env.sched._cron_watermarks[("USDJPY", "1h")] == WED


@pytest.mark.parametrize("how", BREAKS)
def test_signal_start_is_held_and_started_once_after_recovery(tmp_path, how):
    env = Env(tmp_path, seed_cron_bar=False, signal_due_fn=lambda now: True)
    _wire(env)
    _break(env, how)
    env.sched.tick(WED)
    env.sched.tick(WED + timedelta(minutes=1))
    assert env.trade_calls == 0
    _restore(env)
    env.sched.tick(WED + timedelta(minutes=2))
    assert env.trade_reasons == ["signal"]


@pytest.mark.parametrize("how", BREAKS)
def test_closed_market_tick_observes_and_does_not_move_the_cursor(tmp_path, how):
    closed = FRI.replace(hour=22)
    opened = closed + timedelta(days=2)
    env = Env(tmp_path, base=FRI, seed_cron_bar=False)
    health = _wire(env)
    _seed_decision_bar(env, FRI - timedelta(hours=1, seconds=30))
    _break(env, how)
    env.sched.tick(closed)
    assert health.value == EXPECTED[how]
    assert env.trade_calls == 0
    assert ("USDJPY", "1h") not in env.sched._cron_watermarks
    _restore(env)
    env.sched.tick(opened)
    assert health.value == OK
    assert env.sched._cron_watermarks[("USDJPY", "1h")] == (
        FRI - timedelta(hours=1, seconds=30))


def test_saturday_tick_observes_too(tmp_path):
    env = Env(tmp_path)
    health = _wire(env)
    _break(env, "missing")
    env.sched.tick(SAT)
    assert health.value == MISSING


@pytest.mark.parametrize("how", BREAKS)
def test_pending_limit_is_neither_filled_nor_cancelled(tmp_path, how):
    env = Env(tmp_path)
    _wire(env, observe=True)
    oid = env.place_limit(price=148.20)
    _break(env, how)
    _tick(env, 1)
    _tick(env, 2)
    row = orders.get(env.conn, oid)
    assert row["status"] == "pending_fill"
    assert row["close_reason"] is None
    _restore(env)
    _tick(env, 3)                       # 止めていた間に始まった足では約定しない
    assert _status(env, oid) == "pending_fill"
    _tick(env, 4)
    assert _status(env, oid) == "open"


@pytest.mark.parametrize("how", BREAKS)
def test_sl_and_expiry_keep_running_while_the_state_is_unreadable(tmp_path, how):
    env = Env(tmp_path)
    _wire(env, observe=True)
    open_id = _swing_open(env)
    expiring = env.place_limit(price=148.20, hours=1)
    _break(env, how)
    env.bars["USDJPY"] = _bar(WED + timedelta(hours=2), o=148.0, h=148.05,
                              l=147.5, c=147.6)
    env.sched.tick(WED + timedelta(hours=2))
    assert orders.get(env.conn, open_id)["close_reason"] == "sl"
    assert _status(env, expiring) == "expired"


@pytest.mark.parametrize("how", BREAKS)
def test_tp_keeps_running_while_the_state_is_unreadable(tmp_path, how):
    env = Env(tmp_path)
    _wire(env)
    open_id = _swing_open(env)
    _break(env, how)
    env.bars["USDJPY"] = _bar(WED + timedelta(minutes=1), o=148.9, h=149.2,
                              l=148.8, c=149.1)
    env.sched.tick(WED + timedelta(minutes=1))
    assert orders.get(env.conn, open_id)["close_reason"] == "tp"


def test_deeply_nested_json_does_not_stop_the_protection(tmp_path):
    env = Env(tmp_path)
    health = _wire(env)
    open_id = _swing_open(env)
    _break(env, "deep")
    env.bars["USDJPY"] = _bar(WED + timedelta(minutes=1), o=148.0, h=148.05,
                              l=147.5, c=147.6)
    env.sched.tick(WED + timedelta(minutes=1))
    assert health.value == UNREADABLE
    assert orders.get(env.conn, open_id)["close_reason"] == "sl"


def test_observation_runs_before_the_residual_transaction_is_settled(
        tmp_path, monkeypatch):
    env = Env(tmp_path)
    health = _wire(env)
    seen = []
    monkeypatch.setattr(env.sched, "settle_residual",
                        lambda now: seen.append(health.value) or False)
    _break(env, "missing")
    env.sched.tick(WED + timedelta(minutes=1))
    assert seen == [MISSING]


def test_lock_contention_in_a_tick_does_not_change_the_value(tmp_path):
    env = Env(tmp_path)
    health = _wire(env)
    _tick(env, 1)
    assert health.value == OK
    fd = _hold_lock(env)
    try:
        _break(env, "missing")
        _tick(env, 2)
        assert health.value == OK
    finally:
        os.close(fd)


# ---- 注入しない構成 ---------------------------------------------------------

def test_without_the_health_the_tick_never_reads_the_state(tmp_path, monkeypatch):
    env = Env(tmp_path)
    assert env.sched.app_state_health is None
    calls = []
    monkeypatch.setattr(env.state, "load", lambda **kw: calls.append(1))
    _tick(env)
    assert calls == []


def test_replay_does_not_use_the_health_or_must_exist():
    import inspect

    import agentic_fx.backtest.runner as runner
    source = inspect.getsource(runner)
    assert "app_state_health" not in source
    assert "must_exist" not in source


# ---- 控えの設定で動く間 --------------------------------------------------

def _fallback(env, *, data_state="ready"):
    """控えの設定で動いているときの配線。`env.differs` が、設定 file が違うかの答え。"""
    _wire(env)
    env.compared = 0
    env.differs = True

    def differ():
        env.compared += 1
        if isinstance(env.differs, Exception):
            raise env.differs
        return env.differs
    health = AppStateHealth(env.state, settings_differ=differ)
    fn = health.gate(lambda: data_state)
    env.sched.state_fn = env.executor.state_fn = fn
    env.sched.app_state_health = health
    return health


def test_settings_hold_starts_held_and_follows_the_file_once_a_tick(tmp_path):
    env = Env(tmp_path)
    health = _fallback(env)
    env.differs = False
    health._value = OK
    assert env.sched.state_fn() == SETTINGS_HOLD_STATE, "比べる前は止める"
    _tick(env, 1)
    assert env.sched.state_fn() == "ready" and env.compared == 1
    env.differs = True
    _tick(env, 2)
    assert env.executor.state_fn() == SETTINGS_HOLD_STATE and env.compared == 2
    env.differs = OSError("x")
    health.observe()
    assert env.sched.state_fn() == SETTINGS_HOLD_STATE, "比べられなければ止めたまま"


def test_settings_hold_does_not_hide_or_weaken_the_other_gates(tmp_path):
    env = Env(tmp_path)
    health = _fallback(env, data_state="outage")
    health.observe()
    assert env.sched.state_fn() == "outage"
    env.differs = False
    health.observe()
    assert env.sched.state_fn() == "outage"
    _break(env, "missing")
    health.observe()
    assert env.sched.state_fn() == UNAVAILABLE_STATE


def test_no_decision_starts_while_settings_are_held(tmp_path):
    env = Env(tmp_path, seed_cron_bar=False, signal_due_fn=lambda now: True)
    _fallback(env)
    _seed_decision_bar(env, WED - timedelta(hours=1))
    env.sched.tick(WED + timedelta(seconds=1))
    assert env.trade_calls == 0
    env.differs = False
    env.sched.tick(WED + timedelta(seconds=31))
    assert env.trade_calls == 1


def test_new_order_is_refused_with_its_own_reason_while_settings_are_held(tmp_path):
    env = Env(tmp_path)
    health = _fallback(env)
    health.observe()
    intent = TradeIntent.from_llm_dict(
        {"action": "open", "pair": "USDJPY", "direction": "long", "entry_type": "market",
         "horizon": "day", "stop_loss": 147.80, "take_profit": 149.00, "reasoning": "t"},
        origin=Origin.SCHEDULER)
    mission = missions.start(env.conn, "trade", "local", "m", WED)
    with env.lock:
        result = env.executor.handle_intent(intent, mission)
    assert result["reasons"] == ["settings file is not in effect (fail closed)"]
    assert env.conn.execute("SELECT count(*) FROM orders").fetchone()[0] == 0


def test_pending_limit_waits_and_protection_runs_while_settings_are_held(tmp_path):
    env = Env(tmp_path)
    health = _fallback(env)
    env.differs = False
    health.observe()
    waiting = env.place_limit(price=148.20)
    env.differs = True
    _tick(env, 1)
    _tick(env, 2)
    assert _status(env, waiting) == "pending_fill"
    env.differs = False
    _tick(env, 3)
    _tick(env, 4)
    assert _status(env, waiting) == "open"


@pytest.mark.parametrize("bar,reason", [
    (dict(o=148.0, h=148.05, l=147.5, c=147.6), "sl"),
    (dict(o=148.9, h=149.2, l=148.8, c=149.1), "tp")])
def test_close_and_expiry_keep_running_while_settings_are_held(tmp_path, bar, reason):
    env = Env(tmp_path)
    health = _fallback(env)
    env.differs = False
    health.observe()
    open_id = _swing_open(env)
    expiring = env.place_limit(price=148.20, hours=1)
    env.differs = True
    env.bars["USDJPY"] = _bar(WED + timedelta(hours=2), **bar)
    env.sched.tick(WED + timedelta(hours=2))
    assert orders.get(env.conn, open_id)["close_reason"] == reason
    assert _status(env, expiring) == "expired"


def test_closed_market_flattening_still_closes_while_settings_are_held(tmp_path):
    env = Env(tmp_path, base=FRI)
    _fallback(env)
    day = orders.insert(
        env.conn, pair="USDJPY", direction="long", entry_type="market", horizon="day",
        status="open", now=FRI, quantity=0.1, avg_fill_price=148.20, stop_loss=147.80,
        take_profit=149.00)
    at = FRI.replace(hour=20, minute=59)
    env.bars["USDJPY"] = _bar(at)
    env.sched.tick(at)
    assert orders.get(env.conn, day)["status"] in ("closing", "closed")
