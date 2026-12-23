from datetime import timedelta

import pytest

from tests.core.test_scheduler import Env, WED, _seed_decision_bar


@pytest.mark.parametrize("signal", [False, True])
def test_unapplied_bars_hold_mission_cursor_until_caught_up(tmp_path, signal):
    env = Env(tmp_path, seed_cron_bar=not signal)
    env.sched.signal_due_fn = lambda now: signal
    cursor = dict(env.sched._cron_watermarks)
    env.sched._bars_unapplied = True
    assert env.sched._trade_mission_due(WED) is None
    assert env.sched._cron_watermarks == cursor
    env.sched._bars_unapplied = False
    assert env.sched._trade_mission_due(WED) == ("signal" if signal else "cron")


def test_recovered_scheduler_blocks_new_orders_fills_and_mission_until_protection_catches_up(tmp_path, monkeypatch):
    from agentic_fx.core import protection_reader
    from tests.core.test_scheduler_protection import World, T, M
    mode = ["ready"]
    w = World(tmp_path, state_fn=lambda: mode[0], seed_cron_bar=False)
    pending = w.place_limit()
    w.held(at=T)
    w.add(T, *[148.2] * 8)
    _seed_decision_bar(w, T - timedelta(hours=1))
    mode[0] = "stopped"
    monkeypatch.setattr(protection_reader, "BAR_LIMIT", 2)
    w.tick(T + 8 * M)
    mode[0] = "ready"
    w.tick(T + 9 * M)
    assert w.executor.account_hold_reason() == "protection_behind"
    from tests.core.test_executor_snapshot import _open_intent
    from agentic_fx.store import missions
    mid = missions.start(w.conn, "trade", "local", "m", w.now)
    with w.lock:
        result = w.executor.handle_intent(_open_intent(pair="USDJPY"), mid)
    assert result["result"] == "rejected"
    assert "protection_behind" in " ".join(result["reasons"])
    assert w.row(pending)["status"] == "pending_fill"
    assert w.trade_calls == 0
    assert w.sched._cron_watermarks == {}
    w.tick(T + 10 * M)
    w.tick(T + 11 * M)
    assert not w.executor.protection_behind
    assert w.trade_calls == 1
    assert w.sched._cron_watermarks == {("USDJPY", "1h"): T - timedelta(hours=1)}
    w.add(T + 11 * M, 148.2, low=148.1)
    w.tick(T + 12 * M)
    assert w.row(pending)["status"] == "open"
    assert w.trade_calls == 1


def test_protection_retries_every_tick_and_reports_per_order_then_resets(tmp_path, monkeypatch, caplog):
    from tests.core.test_scheduler_protection import World, T, M
    w = World(tmp_path)
    one = w.held()
    two = w.held()
    original = w.sched.protection.held
    attempts = []
    def broken(row, now):
        attempts.append(row["id"])
        raise RuntimeError("broken")
    monkeypatch.setattr(w.sched.protection, "held", broken)
    for minute in range(9):
        w.tick(T + minute * M)
    assert attempts.count(one) == attempts.count(two) == 9
    assert w.log().count("exit_check_error") == 8
    monkeypatch.setattr(w.sched.protection, "held", original)
    w.tick(T + 9 * M)
    monkeypatch.setattr(w.sched.protection, "held", broken)
    w.tick(T + 10 * M)
    assert w.log().count("exit_check_error") == 10


def test_decisions_resume_when_the_bars_are_applied_even_if_the_account_cannot_be_recorded(
        tmp_path, monkeypatch):
    from agentic_fx.core import protection_reader
    from tests.core.test_scheduler_protection import World, T, M
    w = World(tmp_path, seed_cron_bar=False)
    w.held(at=T)
    w.add(T, *[148.2] * 4)
    _seed_decision_bar(w, T - timedelta(hours=1))
    monkeypatch.setattr(protection_reader, "BAR_LIMIT", 2)
    monkeypatch.setattr(w.sched, "_mark_to_market", lambda _now: True)     # snapshot は書かれない
    w.tick(T + 4 * M)
    assert w.trade_calls == 0
    w.tick(T + 5 * M)
    w.tick(T + 6 * M)
    assert w.trade_calls == 1
    assert w.executor.account_hold_reason() == "protection_behind"         # 新規は口座の記録を待つ


def test_a_failed_protection_right_after_a_fill_holds_the_decision_of_that_tick(tmp_path, monkeypatch):
    from tests.core.test_scheduler_protection import World, T, M
    w = World(tmp_path, seed_cron_bar=False)
    pending = w.place_limit()
    w.tick(T)
    w.sched.signal_due_fn = lambda _now: True
    calls = w.trade_calls
    held = w.sched.protection.held

    def broken(*_a):
        raise RuntimeError("broken")

    monkeypatch.setattr(w.sched.protection, "held", broken)
    w.add(T + M, 148.2, low=148.1)
    w.tick(T + 2 * M)
    assert w.row(pending)["status"] == "open"
    assert w.trade_calls == calls
    monkeypatch.setattr(w.sched.protection, "held", held)
    w.tick(T + 3 * M)
    assert w.trade_calls == calls + 1
