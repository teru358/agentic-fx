from datetime import timedelta

import pytest

from agentic_fx.core.contracts import Bar, Quote
from agentic_fx.store import order_protection, order_uncertainties, orders, outage_facts
from tests.core.test_scheduler_protection import World, T, M, HALF, closed
from tests.core.test_scheduler import SETTINGS

SOURCE = "mt5-live" if SETTINGS.datafeed.primary == "mt5" else SETTINGS.datafeed.primary


class LateWorld(World):
    def __init__(self, tmp_path, **kw):
        super().__init__(tmp_path, late_bars_fn=self.late, **kw)
        self.reads = 0

    def late(self):
        self.reads += 1
        return [b for b, _at in outage_facts.list_late_bars(self.conn, SOURCE)]

    def arrive(self, *bars):
        outage_facts.add_late_bars(self.conn, bars, SOURCE, detected_at=self.now)
        self.conn.commit()

    def missing(self, pair="USDJPY"):
        oid = self.held()
        self.conn.execute("UPDATE orders SET pair=? WHERE id=?", (pair, oid))
        order_protection.advance(self.conn, oid, now=T + 5 * M,
                                 applied_through=T + 4 * M)
        return oid


def bar(pair="USDJPY", at=T + M, price=147.0):
    return Bar(pair, "1m", at, price, price, price, price, 1)


def test_late_stop_blocks_llm_then_closes_at_rule_price_and_is_consumed(tmp_path):
    w = LateWorld(tmp_path)
    oid = w.missing()
    w.now = T + 5 * M
    w.arrive(bar())
    out = w.llm_close(oid)
    assert out["result"] == "rejected" and "protection_due" in out["reasons"][0]
    before = w.reads
    w.tick(T + 6 * M)
    assert w.reads == before + 1
    assert closed(w.row(oid)) == ("closed", "sl", pytest.approx(147.0 - HALF))
    assert w.row(oid)["closed_at"] == (T + 6 * M).isoformat()
    assert w.row(oid)["realized_pnl"] == pytest.approx((147.0 - HALF - 148.2) * 10000)
    assert outage_facts.list_late_bars(w.conn, SOURCE) == []
    assert order_uncertainties.list_since(w.conn, T) == []
    assert w.log().count("protection_close_late") == 1
    w.tick(T + 7 * M)
    assert w.log().count("protection_close_late") == 1


def test_llm_rereads_late_bars_after_tick(tmp_path):
    w = LateWorld(tmp_path)
    oid = w.missing()
    w.tick(T + 5 * M)
    w.arrive(bar())
    assert "protection_due" in w.llm_close(oid)["reasons"][0]


class Crash(BaseException):
    pass


def test_restart_after_close_commit_does_not_close_or_record_the_same_bar_twice(tmp_path, monkeypatch):
    w = LateWorld(tmp_path)
    oid = w.missing()
    w.arrive(bar())
    write = w.sched.activity.write

    def crash(category, event, *a, **kw):
        if event == "protection_close_late":
            raise Crash
        return write(category, event, *a, **kw)

    monkeypatch.setattr(w.sched.activity, "write", crash)
    with pytest.raises(Crash):
        w.tick(T + 6 * M)
    pnl = w.row(oid)["realized_pnl"]
    assert w.row(oid)["status"] == "closed" and w.late()
    w.conn.close()
    again = LateWorld(tmp_path, base=T + 6 * M)
    again.tick(T + 7 * M)
    assert again.row(oid)["realized_pnl"] == pnl
    assert again.late() == []
    assert order_uncertainties.list_since(again.conn, T) == []


def test_failed_record_rolls_back_with_bars_and_retry_records_once(tmp_path, monkeypatch):
    w = LateWorld(tmp_path)
    oid = w.missing()
    w.now = T + 5 * M
    w.executor.close_order(w.row(oid), 148.5, "llm_close")
    w.arrive(bar())
    delete = outage_facts.delete_late_bars

    def broken(*a):
        delete(*a)
        raise RuntimeError("write failed")

    with monkeypatch.context() as m:
        m.setattr(outage_facts, "delete_late_bars", broken)
        w.tick(T + 6 * M)
        w.tick(T + 7 * M)
    assert w.late() and order_uncertainties.list_since(w.conn, T) == []
    assert order_uncertainties.pending_notices(w.conn) == []
    assert not w.conn.in_transaction
    assert w.log().count("late_bar_settle_error") == 1
    w.tick(T + 8 * M)
    w.tick(T + 9 * M)
    assert w.late() == []
    differences = order_uncertainties.list_since(w.conn, T)
    assert [(r["order_id"], r["kind"], r["decided_price"]) for r in differences] == [(oid, "sl", 148.5)]
    assert order_uncertainties.pending_notices(w.conn) == [oid]
    assert w.log().count("late_bar_uncertain") == 1
    assert "保存済みの決済 価格 148.5" in w.log()


def test_one_failed_pair_does_not_hold_the_other_pair(tmp_path, monkeypatch):
    w = LateWorld(tmp_path)
    first = w.missing()
    second = w.missing("GBPJPY")
    w.arrive(bar(), bar("GBPJPY"))
    held = w.sched.protection.held

    def broken(row, now):
        if row["id"] == first:
            raise RuntimeError("pair unavailable")
        return held(row, now)

    monkeypatch.setattr(w.sched.protection, "held", broken)
    w.tick(T + 6 * M)
    assert w.row(first)["status"] == "open" and w.row(second)["status"] == "closed"
    assert [b.symbol for b in w.late()] == ["USDJPY"]


def test_pair_with_more_bars_keeps_its_late_bars(tmp_path, monkeypatch):
    from agentic_fx.core import protection_reader
    w = LateWorld(tmp_path)
    w.missing()
    w.arrive(bar(price=148.2))
    w.add(T + 5 * M, *[148.2] * 4)
    monkeypatch.setattr(protection_reader, "BAR_LIMIT", 2)
    w.tick(T + 9 * M)
    assert w.late()
    w.tick(T + 10 * M)
    assert w.late() == []


def test_a_fill_that_could_not_be_recovered_keeps_the_late_bars_of_its_pair(tmp_path, monkeypatch):
    from agentic_fx.core import transitions
    w = LateWorld(tmp_path)
    oid = w.missing()
    w.conn.execute("UPDATE orders SET status='protection_pending' WHERE id=?", (oid,))
    w.conn.commit()
    w.arrive(bar())

    def broken(*_a, **_kw):
        raise RuntimeError("transition failed")

    with monkeypatch.context() as m:
        m.setattr(transitions, "transition", broken)
        w.tick(T + 6 * M)
    assert w.late() and w.executor.protection_behind
    assert order_uncertainties.list_since(w.conn, T) == []
    w.tick(T + 7 * M)
    assert closed(w.row(oid)) == ("closed", "sl", pytest.approx(147.0 - HALF))
    assert w.late() == []


def test_a_close_without_a_known_result_keeps_the_late_bars_and_stops_new_risk(tmp_path, monkeypatch):
    from agentic_fx.core.contracts import OrderStatus
    w = LateWorld(tmp_path)
    w.missing()
    w.arrive(bar())
    monkeypatch.setattr(w.executor, "close_order", lambda *_a, **_kw: OrderStatus.CLOSE_UNKNOWN)
    w.tick(T + 6 * M)
    assert w.late() and w.executor.protection_behind


def test_late_bars_are_consumed_while_market_is_closed(tmp_path):
    from datetime import datetime, timezone
    friday = datetime(2026, 12, 4, 21, 55, tzinfo=timezone.utc)
    w = LateWorld(tmp_path, base=friday)
    oid = w.held(at=friday)
    order_protection.advance(w.conn, oid, now=friday + 5 * M, applied_through=friday + 4 * M)
    w.arrive(bar(at=friday + M))
    w.tick(friday + 6 * M)
    assert w.row(oid)["status"] == "closed" and w.late() == []


def test_residual_transaction_prevents_late_bar_consumption(tmp_path):
    w = LateWorld(tmp_path)
    w.arrive(bar())
    w.sched._dirty_txn = True
    w.sched._protect_held(T + 6 * M)
    assert w.late()


def test_december_20_cancelled_overdue_limit_and_bulk_late_bars_need_no_human(tmp_path):
    from datetime import datetime, timezone
    from agentic_fx.datafeed.outage import IngestTickReport, OutageStateMachine
    from agentic_fx.store import ohlcv
    start = datetime(2026, 12, 20, 23, tzinfo=timezone.utc)
    w = LateWorld(tmp_path, base=start)
    oid = orders.insert(w.conn, pair="USDJPY", direction="long", entry_type="limit",
                        horizon="swing", status="pending_fill", now=start, requested_price=148.2,
                        expires_at=(start + 60 * M).isoformat())
    w.now = start + 70 * M
    w.executor.cancel_order(w.row(oid), reason="expired")
    machine = OutageStateMachine(w.conn, hard_keys=frozenset({("USDJPY", "1m")}),
                                interval_widths={"1m": M}, grace=timedelta(seconds=30),
                                storage_source=SOURCE)
    now = start + 80 * M
    machine._ensure_row(now - M)
    w.conn.execute("UPDATE datafeed_outage_state SET state='degraded',confirmed=1,"
                   "pending_human_confirmation=1")
    outage_facts.save_key_facts(w.conn, "USDJPY", "1m", SOURCE, observed_through=start,
                                stall_start=None, last_attempt_ok=True, now=now - M)
    w.conn.commit()
    w.arrive(*(bar(at=start - i * M) for i in range(2137)),
             *(bar(at=start + (i + 1) * M) for i in range(60)))
    report = IngestTickReport(attempted=frozenset({("USDJPY", "1m")}),
                              succeeded=frozenset({("USDJPY", "1m")}),
                              failed=frozenset(), deferred=frozenset(), empty=frozenset())
    w.sched.state_fn = lambda: machine.state
    states = []
    for i in range(3):
        at = now + i * M
        ohlcv.upsert_cache_bars(w.conn, [bar(at=at - 2 * M, price=148.2)], source=SOURCE)
        w.conn.commit()
        states.append(machine.observe(at, report))
        if i == 0:
            assert len(w.late()) == 2197
        w.tick(at)
    assert states == ["ready", "ready", "ready"]
    assert w.row(oid)["status"] == "cancelled" and w.late() == []
    assert w.conn.execute("SELECT COUNT(*) FROM datafeed_outage_contacts").fetchone()[0] == 0
    assert [(r["order_id"], r["kind"]) for r in order_uncertainties.list_since(w.conn, start)] == [
        (oid, "limit")]
    assert order_uncertainties.pending_notices(w.conn) == []


def test_a_failed_late_bar_read_is_attempted_once_per_tick_and_reread_outside(tmp_path):
    w = LateWorld(tmp_path)
    w.missing()
    w.missing()
    w.arrive(bar())
    reads = []

    def broken():
        reads.append(1)
        raise RuntimeError("late bars unavailable")

    w.sched._late_bars_fn = broken
    w.tick(T + 6 * M)
    assert len(reads) == 1
    w.sched._late_bars_fn = w.late
    assert list(w.sched.protection._late("USDJPY")) == [bar()]
    w.tick(T + 7 * M)
    assert w.late() == []


def test_a_process_interrupted_during_settlement_rolls_back_and_restarts_once(tmp_path, monkeypatch):
    w = LateWorld(tmp_path)
    oid = w.missing()
    w.now = T + 5 * M
    w.executor.close_order(w.row(oid), 148.5, "llm_close")
    w.arrive(bar())
    add = order_uncertainties.add

    def interrupted(*a, **kw):
        add(*a, **kw)
        raise Crash

    with monkeypatch.context() as m:
        m.setattr(order_uncertainties, "add", interrupted)
        with pytest.raises(Crash):
            w.tick(T + 6 * M)
    assert not w.conn.in_transaction
    assert order_uncertainties.pending_notices(w.conn) == []
    assert order_uncertainties.list_since(w.conn, T) == []
    assert w.late()
    w.conn.close()
    again = LateWorld(tmp_path, base=T + 6 * M)
    again.tick(T + 7 * M)
    again.tick(T + 8 * M)
    assert again.late() == []
    assert len(order_uncertainties.list_since(again.conn, T)) == 1
    assert order_uncertainties.pending_notices(again.conn) == [oid]


def test_failed_rollback_blocks_other_pair_settlement_until_residual_is_cleared(tmp_path, monkeypatch):
    from tests.core.test_paper_dd_residual import FailingRollbackConn, _committed
    w = LateWorld(tmp_path, conn_factory=FailingRollbackConn)
    oid = w.missing()
    w.now = T + 5 * M
    w.executor.close_order(w.row(oid), 148.5, "llm_close")
    w.arrive(bar(), bar("GBPJPY"))
    delete = outage_facts.delete_late_bars

    def broken(*a):
        delete(*a)
        raise RuntimeError("disk I/O error")

    w.conn.fail_rollback = True
    with monkeypatch.context() as m:
        m.setattr(outage_facts, "delete_late_bars", broken)
        w.tick(T + 6 * M)
    assert w.conn.in_transaction and w.conn.commit_blocked
    assert _committed(w, "SELECT COUNT(*) FROM order_uncertainties") == [(0,)]
    assert _committed(w, "SELECT COUNT(*) FROM datafeed_late_bars") == [(2,)]
    w.conn.fail_rollback = False
    w.tick(T + 7 * M)
    assert not w.conn.in_transaction and not w.conn.commit_blocked
    assert w.late() == [] and len(order_uncertainties.list_since(w.conn, T)) == 1


def test_protection_skipped_by_a_leftover_transaction_stops_new_risk(tmp_path):
    w = LateWorld(tmp_path)
    w.missing()
    w.sched._dirty_txn = True
    assert w.sched._protect_held(T + 6 * M) is False
    assert w.executor.protection_behind is True


def test_unreadable_late_bars_stop_new_risk_but_not_the_protection(tmp_path):
    w = LateWorld(tmp_path)
    oid = w.missing()
    w.arrive(bar(price=148.2))

    def broken():
        raise RuntimeError("late bars unavailable")

    w.sched._late_bars_fn = broken
    w.add(T + 5 * M, 148.2, 147.0)
    w.tick(T + 7 * M)
    assert closed(w.row(oid))[:2] == ("closed", "sl")
    assert w.executor.protection_behind is True
    assert w.log().count("late_bar_settle_error") == 1
    w.sched._late_bars_fn = w.late
    w.tick(T + 8 * M)
    assert w.late() == [] and w.executor.protection_behind is False


def test_a_difference_without_a_stored_result_is_not_written_as_a_close(tmp_path):
    w = LateWorld(tmp_path)
    oid = w.missing()
    w.conn.execute("UPDATE orders SET status='close_unknown' WHERE id=?", (oid,))
    w.conn.commit()
    w.arrive(bar())
    w.sched._settle_late_bars(T + 6 * M)
    line = next(line for line in w.log().splitlines() if "late_bar_uncertain" in line)
    assert "保存済みの決済は無い" in line and "None" not in line


def test_a_discretionary_close_waits_while_the_late_bars_cannot_be_read(tmp_path):
    w = LateWorld(tmp_path)
    oid = w.missing()
    w.now = T + 5 * M
    w.arrive(bar())

    def broken():
        raise RuntimeError("late bars unavailable")

    w.sched._late_bars_fn = broken
    out = w.llm_close(oid)
    assert out["result"] == "rejected" and "protection_unknown" in out["reasons"][0]
    assert w.row(oid)["status"] == "open"
    w.sched._late_bars_fn = w.late
    w.tick(T + 6 * M)
    assert closed(w.row(oid)) == ("closed", "sl", pytest.approx(147.0 - HALF))
