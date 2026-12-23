"""発注・取消の途中で落ちても、再起動後の tick で注文が終端か通常の状態に落ち着く。"""
import sqlite3
from datetime import timedelta

import pytest

from agentic_fx.core import transitions
from agentic_fx.core.contracts import Bar, OrderStatus as S
from agentic_fx.core.executor import has_unresolved_unknown
from agentic_fx.store import order_protection, orders

from tests.core._fund_system import NOW, Crash, CrashConnection, System

STRANDED = {"submitting", "submitted", "protection_pending", "cancelling",
            "submit_unknown", "cancel_unknown"}
LATER = NOW + timedelta(minutes=1)
EXPIRED_AT = NOW + timedelta(hours=5)


def _commits_of(tmp_path, entry_type: str) -> int:
    system = System(tmp_path)
    mid = system.mission()
    system.conn.arm()
    system.open(mid, entry_type)
    count = system.conn.commits
    system.close_process()
    return count


def _crash(system: System, operation) -> None:
    with pytest.raises(Crash):
        operation()
    system.close_process()


def _restart(tmp_path, now=LATER) -> System:
    system = System(tmp_path, now=now)
    system.tick(now)
    return system


def _assert_settled(system: System, expected: str) -> None:
    assert [r["status"] for r in system.rows()] == [expected]
    assert not has_unresolved_unknown(system.conn)


@pytest.mark.parametrize("entry_type, placed", [("market", "open"), ("limit", "pending_fill")])
def test_a_crash_around_every_commit_of_the_open_path(tmp_path, entry_type, placed):
    (tmp_path / "clean").mkdir()
    count = _commits_of(tmp_path / "clean", entry_type)
    seen = set()
    for nth in range(1, count + 1):
        for side in ("before", "after"):
            root = tmp_path / f"{nth}-{side}"
            root.mkdir()
            system = System(root)
            mid = system.mission()
            system.conn.arm(nth, side)
            _crash(system, lambda: system.open(mid, entry_type))

            before = System(root)
            left = [r["status"] for r in before.rows()]
            before.close_process()
            assert left in ([], ["submitting"], [placed]), (nth, side)

            after = _restart(root)
            expected = {"submitting": "rejected", placed: placed}
            assert [r["status"] for r in after.rows()] == [expected[s] for s in left]
            assert not has_unresolved_unknown(after.conn)
            seen.update(left)
    assert seen == {"submitting", placed}


@pytest.mark.parametrize("entry_type", ["market", "limit"])
@pytest.mark.parametrize("side", ["before", "after"])
def test_a_crash_around_the_broker_submit(tmp_path, entry_type, side):
    system = System(tmp_path)
    mid = system.mission()
    system.broker.crash = ("submit", side)
    _crash(system, lambda: system.open(mid, entry_type))

    after = _restart(tmp_path)

    _assert_settled(after, "rejected")
    assert after.row()["avg_fill_price"] is None
    assert after.log("stranded_order_recovered")


def test_a_limit_placement_writes_no_protection_record(tmp_path):
    system = System(tmp_path)
    system.open(system.mission(), "limit")

    assert system.row()["status"] == "pending_fill"
    assert system.row()["broker_order_id"] == "paper-1"
    assert order_protection.get(system.conn, 1) is None


@pytest.mark.parametrize("entry_type, steps", [
    ("market", ["submitted", "protection_pending", "open"]),
    ("limit", ["submitted", "pending_fill"]),
])
def test_the_observer_sees_the_steps_in_order_after_one_commit(tmp_path, entry_type, steps):
    system = System(tmp_path)
    mid = system.mission()
    seen = []
    token = transitions.observe(
        system.conn, lambda row, old, new: seen.append((new, system.conn.in_transaction)))
    try:
        system.open(mid, entry_type)
    finally:
        transitions.unobserve(token)

    assert seen == [(step, False) for step in steps]


@pytest.mark.parametrize("status", ["submitting", "submitted"])
def test_a_leftover_market_order_is_never_treated_as_filled(tmp_path, status):
    system = System(tmp_path)
    orders.insert(system.conn, pair="EURUSD", direction="long", entry_type="market",
                  horizon="day", status=status, now=NOW, quantity=0.1,
                  requested_price=1.1, stop_loss=1.095, take_profit=1.11)

    system.tick(LATER)

    _assert_settled(system, "rejected")
    assert system.row()["filled_at"] is None
    assert system.log(f"{status} -> submit_unknown")


def test_an_unresolved_stranded_order_blocks_new_opens_until_reconciled(tmp_path):
    system = System(tmp_path)
    mid = system.mission()
    system.broker.crash = ("submit", "after")
    _crash(system, lambda: system.open(mid, "market"))

    system = System(tmp_path, now=LATER)
    system.broker.reconcile_pending = 1
    system.tick(LATER)
    assert system.row()["status"] == "submit_unknown"
    assert system.open(system.mission())["result"] == "rejected"

    system.tick(LATER + timedelta(minutes=1))
    assert system.row()["status"] == "rejected"
    assert system.open(system.mission())["result"] == "opened"


# ---- 取消・期限切れ ----------------------------------------------------

def _pending_limit(tmp_path) -> System:
    system = System(tmp_path)
    system.open(system.mission(), "limit")
    return system


@pytest.mark.parametrize("operation", ["cancel", "expire"])
@pytest.mark.parametrize("point", [
    (1, "before"), (1, "after"), "broker-before", "broker-after",
    (2, "before"), (2, "after")])
def test_a_crash_during_cancel_or_expiry(tmp_path, operation, point):
    system = _pending_limit(tmp_path)
    now = NOW if operation == "cancel" else EXPIRED_AT
    system.clock.at = system.now = now
    row = system.row()
    if isinstance(point, str):
        system.broker.crash = ("cancel", point.split("-")[1])
    else:
        system.conn.arm(*point)
    run = ((lambda: system.executor.cancel_order(row, "llm_cancel")) if operation == "cancel"
           else (lambda: system.sched._expire_limit(row, now)))
    _crash(system, run)

    after = _restart(tmp_path, now + timedelta(minutes=1))

    finished = "cancelled" if operation == "cancel" else "expired"
    if point == (1, "before"):
        # 何も書けていない。期限内は指値のまま、期限後はその tick が期限切れにする
        expected = "pending_fill" if operation == "cancel" else "expired"
    elif point == (2, "after"):
        expected = finished
    else:
        expected = "cancelled"
    _assert_settled(after, expected)


def test_a_normal_expiry_stays_expired(tmp_path):
    system = _pending_limit(tmp_path)

    system.tick(EXPIRED_AT)
    system.tick(EXPIRED_AT + timedelta(minutes=1))

    _assert_settled(system, "expired")
    assert not system.log("stranded_order_recovered")


def test_a_failed_write_after_the_broker_answered_is_recovered_next_tick(tmp_path, monkeypatch):
    system = _pending_limit(tmp_path)
    real = transitions.transition

    def fail_expired(conn, order_id, to, now, **fields):
        if to is S.EXPIRED:
            raise RuntimeError("disk full")
        return real(conn, order_id, to, now, **fields)
    monkeypatch.setattr(transitions, "transition", fail_expired)
    system.tick(EXPIRED_AT)
    assert system.row()["status"] == "cancelling"

    system.tick(EXPIRED_AT + timedelta(minutes=1))

    _assert_settled(system, "cancelled")


# ---- 回収の失敗 --------------------------------------------------------

@pytest.mark.parametrize("failing", ["transition", "activity"])
def test_one_failed_recovery_stops_neither_the_others_nor_protection(
        tmp_path, monkeypatch, failing):
    system = System(tmp_path)
    system.open(system.mission())
    held = system.row()
    assert held["status"] == "open"
    ids = [orders.insert(system.conn, pair="EURUSD", direction="long", entry_type="market",
                         horizon="day", status=status, now=NOW, quantity=0.1,
                         requested_price=1.1, stop_loss=1.095)
           for status in ("submitting", "cancelling")]
    if failing == "transition":
        real = transitions.transition_with_record

        def broken(conn, order_id, *args, **kwargs):
            if order_id == ids[0]:
                raise RuntimeError("row is broken")
            return real(conn, order_id, *args, **kwargs)
        monkeypatch.setattr(transitions, "transition_with_record", broken)
    else:
        real_write = system.sched.activity.write

        def broken_write(category, kind, *args, **kwargs):
            if kind == "stranded_order_recovered" and kwargs.get("ref_id") == str(ids[0]):
                raise OSError("log is full")
            return real_write(category, kind, *args, **kwargs)
        monkeypatch.setattr(system.sched.activity, "write", broken_write)
    ts = NOW + timedelta(minutes=1)
    system.bars["EURUSD"] = Bar("EURUSD", "1m", ts, 1.1000, 1.1001, 1.0900, 1.0920, 0.0)

    system.tick(ts + timedelta(seconds=90))

    statuses = {r["id"]: r["status"] for r in system.rows()}
    assert statuses[held["id"]] == "closed"
    assert statuses[ids[1]] == "cancelled"
    assert statuses[ids[0]] == ("submitting" if failing == "transition" else "rejected")


@pytest.mark.parametrize("status", ["submitting", "submitted", "cancelling"])
def test_a_stranded_order_blocks_new_opens_even_before_it_is_recovered(tmp_path, status):
    system = System(tmp_path)
    oid = orders.insert(system.conn, pair="EURUSD", direction="long", entry_type="market",
                        horizon="day", status=status, now=NOW, quantity=0.1,
                        requested_price=1.1, stop_loss=1.095)

    blocked = system.open(system.mission())

    assert blocked["result"] == "rejected"
    assert any("unknown" in reason for reason in blocked["reasons"])
    system.tick(LATER)
    assert system.row(oid)["status"] in ("rejected", "cancelled")
    system.bars["EURUSD"] = Bar("EURUSD", "1m", LATER, 1.1000, 1.1001, 1.0999, 1.1000, 0.0)
    assert system.open(system.mission())["result"] == "opened"


@pytest.mark.parametrize("status", ["submit_unknown", "cancel_unknown", "submitting"])
def test_a_failed_reconcile_write_stops_neither_the_others_nor_protection(
        tmp_path, monkeypatch, status):
    system = System(tmp_path)
    system.open(system.mission())
    held = system.row()
    ids = [orders.insert(system.conn, pair="EURUSD", direction="long", entry_type="market",
                         horizon="day", status=each, now=NOW, quantity=0.1,
                         requested_price=1.1, stop_loss=1.095)
           for each in (status, "submit_unknown")]
    real = orders.write_fields

    def broken(conn, order_id, **fields):
        real(conn, order_id, **fields)
        if order_id == ids[0] and str(fields.get("status")) in ("rejected", "cancelled"):
            raise sqlite3.OperationalError("disk I/O error")
    ts = NOW + timedelta(minutes=1)
    system.bars["EURUSD"] = Bar("EURUSD", "1m", ts, 1.1000, 1.1001, 1.0900, 1.0920, 0.0)
    with monkeypatch.context() as patch:
        patch.setattr(orders, "write_fields", broken)
        system.tick(ts + timedelta(seconds=90))

    assert system.row(held["id"])["status"] == "closed"
    assert system.row(ids[1])["status"] == "rejected"
    assert system.row(ids[0])["status"] in ("submit_unknown", "cancel_unknown")
    assert not system.conn.in_transaction

    system.tick(ts + timedelta(seconds=150))
    assert system.row(ids[0])["status"] in ("rejected", "cancelled")


def test_an_uncleanable_recovery_write_stops_the_tick_without_committing_it(tmp_path, monkeypatch):
    system = System(tmp_path)
    orders.insert(system.conn, pair="EURUSD", direction="long", entry_type="market",
                  horizon="day", status="submitting", now=NOW, quantity=0.1,
                  requested_price=1.1, stop_loss=1.095)

    def fail(self):
        raise sqlite3.OperationalError("disk I/O error")
    with monkeypatch.context() as patch:
        patch.setattr(CrashConnection, "commit", fail)
        patch.setattr(CrashConnection, "rollback", fail)
        system.tick(LATER)    # 例外を出さず、後続の書込みもしない

    assert system.conn.commit_blocked
    system.close_process()
    assert _restart(tmp_path).row()["status"] == "rejected"


def test_an_uncleanable_reconcile_write_starts_no_close_retry(tmp_path, monkeypatch):
    system = System(tmp_path)
    for status in ("submit_unknown", "closing"):
        orders.insert(system.conn, pair="EURUSD", direction="long", entry_type="market",
                      horizon="day", status=status, now=NOW, quantity=0.1,
                      requested_price=1.1, stop_loss=1.095, avg_fill_price=1.1)
    closes = []
    monkeypatch.setattr(system.broker, "close", lambda *args: closes.append(args))

    def fail(self):
        raise sqlite3.OperationalError("disk I/O error")
    with monkeypatch.context() as patch:
        patch.setattr(CrashConnection, "commit", fail)
        patch.setattr(CrashConnection, "rollback", fail)
        system.tick(LATER)

    assert closes == []


def test_a_reconcile_write_cleaned_up_on_retry_does_not_skip_protection(tmp_path, monkeypatch):
    system = System(tmp_path)
    system.open(system.mission())
    held = system.row()
    oid = orders.insert(system.conn, pair="EURUSD", direction="long", entry_type="market",
                        horizon="day", status="submit_unknown", now=NOW, quantity=0.1,
                        requested_price=1.1, stop_loss=1.095)
    real_commit, real_rollback = CrashConnection.commit, CrashConnection.rollback
    failures = {"commit": 1, "rollback": 1}

    def commit(self):
        row = orders.get(self, oid)
        if failures["commit"] and row["status"] == "rejected":
            failures["commit"] = 0
            raise sqlite3.OperationalError("disk I/O error")
        real_commit(self)

    def rollback(self):
        if failures["rollback"] and not failures["commit"]:
            failures["rollback"] = 0
            raise sqlite3.OperationalError("disk I/O error")
        real_rollback(self)
    ts = NOW + timedelta(minutes=1)
    system.bars["EURUSD"] = Bar("EURUSD", "1m", ts, 1.1000, 1.1001, 1.0900, 1.0920, 0.0)
    with monkeypatch.context() as patch:
        patch.setattr(CrashConnection, "commit", commit)
        patch.setattr(CrashConnection, "rollback", rollback)
        system.tick(ts + timedelta(seconds=90))

    assert failures == {"commit": 0, "rollback": 0}
    assert system.row(held["id"])["status"] == "closed"
    assert system.row(oid)["status"] == "submit_unknown"


def test_submitted_may_move_to_submit_unknown():
    assert S.SUBMIT_UNKNOWN in transitions.ALLOWED[S.SUBMITTED]
