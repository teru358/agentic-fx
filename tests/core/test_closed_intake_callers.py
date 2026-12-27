"""閉じた受付の拒否を、呼び出し元が「今は忙しい」と同じに扱うこと。"""
from __future__ import annotations

from datetime import timedelta

from agentic_fx.core.supervisor import MissionSupervisor
from agentic_fx.service import _SupervisorAsk
from tests.core.test_scheduler_decision_timeframe import (
    THU, _activity, _at, _env, _seed_bar)
from tests.core.test_scheduler_signal import (
    WED, Env, _add_pending_signal, _baseline_cron, _signal_due_fn, SETTINGS)


def _supervisor(calls):
    return MissionSupervisor(
        trade_fn=lambda trigger, **kw: calls.append("trade"),
        reflection_fn=lambda: calls.append("reflection"),
        ask_fn=lambda q: calls.append("ask"))


def _wire(env, calls):
    sup = _supervisor(calls)
    env.sched.on_trade_mission = (
        lambda reason, **kw: sup.try_submit("trade", trigger=reason, **kw))
    return sup


def test_cron_bar_is_deferred_while_closed_and_taken_after_reopen(tmp_path):
    env, _slot = _env(tmp_path, THU)
    sup = _wire(env, [])
    _seed_bar(env, _at(THU, 12, 15))
    assert sup.try_close_intake("a")

    env.sched.tick(_at(THU, 12, 30, 31))
    env.sched.tick(_at(THU, 12, 31, 31))

    assert env.sched._cron_watermarks.get(("USDJPY", "15m")) is None
    assert _activity(env, "cron_mission_deferred") == [
        "USDJPY 15m bar=2026-09-24T12:15 UTC busy (closed)"]
    assert sup.open_intake("a")
    env.sched.tick(_at(THU, 12, 32, 31))
    assert env.sched._cron_watermarks[("USDJPY", "15m")] == _at(THU, 12, 15)


def test_pending_signal_and_its_counts_survive_a_closed_intake(tmp_path):
    env = Env(tmp_path)
    _baseline_cron(env, WED)
    calls: list = []
    sup = _wire(env, calls)
    _add_pending_signal(env, bar_ts=WED - timedelta(hours=1))
    env.sched.signal_due_fn = _signal_due_fn(env.conn, SETTINGS)
    assert sup.try_close_intake("a")

    env.sched.tick(WED + timedelta(minutes=5))

    row = env.conn.execute("SELECT status, requeue_count FROM signals").fetchone()
    assert (row["status"], row["requeue_count"]) == ("pending", 0)
    assert env.conn.execute("SELECT COUNT(*) FROM missions").fetchone()[0] == 0
    assert calls == []
    assert sup.open_intake("a")
    assert env.sched.signal_due_fn(WED + timedelta(minutes=5)) is True


def test_ask_answers_busy_while_closed():
    calls: list = []
    sup = _supervisor(calls)
    assert sup.try_close_intake("a")

    answer = _SupervisorAsk(sup, wait_timeout_sec=1.0).ask_once("q")

    assert "Mission 実行中" in answer and calls == []
