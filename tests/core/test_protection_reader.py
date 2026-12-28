"""注文ごとに、どの足から・どこまでを判定するか。実際の約定時刻と足の境目で確かめる。"""
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.core import market_hours, protection_reader
from agentic_fx.core.contracts import Bar
from agentic_fx.core.order_protection import Close
from agentic_fx.core.protection_reader import ProtectionReader
from agentic_fx.store import order_protection, orders
from agentic_fx.store.db import connect, init_db

UTC = timezone.utc
M = timedelta(minutes=1)
D = datetime(2026, 12, 2, 21, 55, tzinfo=UTC)          # 冬の日次決済の期限 (NY 16:55)
S = timedelta(seconds=1)


class World:
    def __init__(self, tmp_path):
        self.conn = connect(tmp_path / "a.db")
        init_db(self.conn)
        self.bars, self.asked = [], []
        self.reader = ProtectionReader(
            conn=self.conn, bars_from_fn=self.bars_from, offsets_fn=lambda _bar: (0.0, 0.0), width=M,
            rollover_fn=lambda at, _now: market_hours.next_rollover(at))

    def bars_from(self, pair, start, now, limit):
        self.asked.append(start)
        return [b for b in self.bars if start <= b.ts and b.ts + M <= now][:limit]

    def order(self, *, at, entry_type="market", status="open", horizon="day", sl=99.0, tp=103.0):
        oid = orders.insert(
            self.conn, pair="USDJPY", direction="long", entry_type=entry_type, horizon=horizon,
            status=status, now=at, requested_price=100.0, stop_loss=sl, take_profit=tp,
            filled_at=at.isoformat() if status == "open" else None)
        return orders.get(self.conn, oid)

    def add(self, start, *opens, low=None, high=None):
        for i, o in enumerate(opens):
            self.bars.append(Bar("USDJPY", "1m", start + i * M, o, high or o, low or o, o, 1.0))


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


# ---- 最初の足 ----------------------------------------------------------------

def test_a_market_fill_inside_a_bar_starts_from_that_bar_without_its_take_profit(w):
    at = D - 60 * M + 30 * S
    row = w.order(at=at)
    w.add(D - 60 * M, 100.0, high=103.5)
    look = w.reader.held(row, D - 58 * M)
    assert w.asked == [D - 60 * M]
    assert look.plan.action is None and look.progress == {"applied_through": D - 60 * M}


def test_a_market_fill_on_the_boundary_starts_with_the_bar_that_begins_there(w):
    w.add(D - 61 * M, 90.0, 103.5)
    look = w.reader.held(w.order(at=D - 60 * M), D - 58 * M)
    assert look.plan.action == Close("tp", 103.0, D - 60 * M, "bar")


def test_a_limit_without_a_record_starts_after_the_processing_time(w):
    w.reader.held(w.order(at=D - 60 * M + 30 * S, entry_type="limit"), D)
    assert w.asked == [D - 59 * M]


def test_a_recorded_limit_fill_is_judged_on_its_own_bar_with_the_stop_only(w):
    row = w.order(at=D - 50 * M, entry_type="limit")
    bar = Bar("USDJPY", "1m", D - 60 * M, 100, 100, 98, 99, 1.0)
    w.bars.append(bar)
    order_protection.advance(w.conn, row["id"], now=D, applied_through=D - 61 * M,
                             **w.reader.limit_fill(bar))
    look = w.reader.held(row, D - 50 * M)
    assert look.plan.action == Close("sl", 99.0, D - 60 * M, "bar")
    w.bars[0] = Bar("USDJPY", "1m", D - 60 * M, 100, 104, 100, 104, 1.0)
    assert w.reader.held(row, D - 59 * M).plan.action is None


def test_the_next_look_continues_after_the_mark(w):
    row = w.order(at=D - 60 * M)
    order_protection.advance(w.conn, row["id"], now=D, applied_through=D - 30 * M)
    w.reader.held(row, D)
    assert w.asked == [D - 29 * M]


# ---- 期限の後の約定 ----------------------------------------------------------

def test_a_market_fill_after_the_deadline_never_closes_at_a_price_before_the_fill(w):
    at = D + 2 * M + 30 * S
    row = w.order(at=at)
    w.add(D + 2 * M, 101.0)                             # 約定より前に始まった足
    assert w.reader.held(row, D + 3 * M).plan.action is None
    w.add(D + 3 * M, 100.2)
    action = w.reader.held(row, D + 4 * M).plan.action
    assert action == Close("day_rollover", 100.2, D + 3 * M, "deadline_bar")
    assert action.price_at >= at


def test_a_limit_filled_after_the_deadline_is_judged_on_its_bar_then_closed_at_the_next(w):
    row = w.order(at=D + 2 * M, entry_type="limit", sl=98.0)
    bar = Bar("USDJPY", "1m", D + M, 101.0, 101.0, 99.5, 100.0, 1.0)
    w.bars.append(bar)
    order_protection.advance(w.conn, row["id"], now=D, **w.reader.limit_fill(bar))
    assert w.reader.held(row, D + 2 * M).plan.action is None
    w.add(D + 2 * M, 100.1)
    assert w.reader.held(row, D + 3 * M).plan.action \
        == Close("day_rollover", 100.1, D + 2 * M, "deadline_bar")


def test_the_deadline_comes_from_the_fill_bar_not_from_the_late_processing(w):
    """期限の直前の足で約定し、処理が日境界の後になっても、期限は当日のまま。"""
    row = w.order(at=D + 10 * M, entry_type="limit")
    bar = Bar("USDJPY", "1m", D - 2 * M, 100, 100, 100, 100, 1.0)
    order_protection.advance(w.conn, row["id"], now=D, **w.reader.limit_fill(bar))
    assert w.reader.held(row, D + 10 * M).deadline == D
    assert w.reader.held(w.order(at=D - M, horizon="swing"), D).deadline is None


# ---- 上限・欠け・期限切れ ----------------------------------------------------

def test_the_rest_beyond_the_limit_is_left_for_the_next_look(w, monkeypatch):
    monkeypatch.setattr(protection_reader, "BAR_LIMIT", 3)
    row = w.order(at=D - 60 * M)
    w.add(D - 60 * M, 100, 100, 100, 98)
    first = w.reader.held(row, D)
    assert (first.plan.action, first.more, first.applied_through) == (None, True, D - 58 * M)
    order_protection.advance(w.conn, row["id"], now=D, **first.progress)
    second = w.reader.held(row, D)
    assert second.more is False and second.plan.action.reason == "sl"


def test_missing_bars_accumulate_from_the_fill(w):
    row = w.order(at=D - 60 * M)
    w.add(D - 58 * M, 100)
    look = w.reader.held(row, D - 57 * M)
    assert (look.progress["missing_bars"], look.progress["missing_from"]) == (2, D - 60 * M)
    order_protection.advance(w.conn, row["id"], now=D, **look.progress)
    w.add(D - 55 * M, 100)
    look = w.reader.held(row, D - 54 * M)
    assert (look.progress["missing_bars"], look.progress["missing_from"]) == (4, D - 60 * M)


def test_a_pending_limit_starts_with_the_first_bar_after_the_order(w):
    row = w.order(at=D - 60 * M + 30 * S, entry_type="limit", status="pending_fill")
    w.add(D - 60 * M, 100, 101, 101)
    expires = D - 57 * M
    look = w.reader.pending(row, D - 57 * M, expires_at=expires, may_fill=lambda _b, _price: True)
    assert w.asked == [D - 59 * M] and look.plan.action is None
    assert w.reader.covers(look, expires) is True
    assert w.reader.covers(look, expires + M) is False


def test_nothing_is_covered_before_the_first_bar(w):
    row = w.order(at=D - 60 * M, entry_type="limit", status="pending_fill")
    look = w.reader.pending(row, D, expires_at=D, may_fill=lambda _b, _price: True)
    assert w.reader.covers(look, D) is False


def test_held_checks_late_bars_before_reading_after_the_watermark(w):
    row = w.order(at=D - 5 * M, horizon="swing")
    order_protection.advance(w.conn, row["id"], now=D, applied_through=D - 2 * M,
                             filled_effective_at=D - 5 * M)
    late = Bar("USDJPY", "1m", D - 3 * M, 100, 100, 98, 99, 1)
    reader = ProtectionReader(conn=w.conn, bars_from_fn=w.bars_from,
                              offsets_fn=lambda _bar: (0.0, 0.0), width=M,
                              rollover_fn=lambda at, _now: market_hours.next_rollover(at),
                              late_fn=lambda pair: [late])
    look = reader.held(row, D)
    assert look.plan.action == Close("sl", 99, D - 3 * M, "bar")
    assert look.progress == {}
    assert (look.more, look.applied_through) == (False, D - 2 * M)
    assert w.asked == []


def test_late_fn_none_keeps_the_existing_watermark_read(w):
    row = w.order(at=D - 5 * M, horizon="swing")
    order_protection.advance(w.conn, row["id"], now=D, applied_through=D - 2 * M,
                             filled_effective_at=D - 5 * M)
    w.add(D - M, 100, low=98)
    old = w.reader.held(row, D)
    reader = ProtectionReader(conn=w.conn, bars_from_fn=w.bars_from,
                              offsets_fn=lambda _bar: (0.0, 0.0), width=M,
                              rollover_fn=lambda at, _now: market_hours.next_rollover(at),
                              late_fn=None)
    assert reader.held(row, D) == old


@pytest.mark.parametrize("status,basis,price_at,expected", [
    ("closed", "bar", D - 2 * M, ["sl"]),
    ("closing", None, D - 2 * M, ["sl"]),
    ("closed", "bar", D - 3 * M, []),
    ("closed", None, D - 3 * M, []),
    ("closed", "live_quote", D + 2 * M, ["deadline"]),
    ("closed", "late_bar", D + 2 * M, ["deadline"]),
])
def test_late_differences_reads_the_persisted_fill_and_close(w, status, basis, price_at, expected):
    row = w.order(at=D - 5 * M)
    w.conn.execute("UPDATE orders SET status=?,closed_at=?,close_price=101 WHERE id=?",
                   (status, (D + 5 * M).isoformat(), row["id"]))
    order_protection.advance(w.conn, row["id"], now=D + 5 * M,
                             filled_effective_at=D - 5 * M, applied_through=D - M,
                             close_price_at=price_at, close_price=101,
                             close_reason="day_rollover", close_basis=basis)
    at = D if basis in ("late_bar", "live_quote") else D - 3 * M
    late = Bar("USDJPY", "1m", at, 100, 100, 98, 99, 1)
    w.reader._late = lambda pair: [late]
    differences = w.reader.late_differences(orders.get(w.conn, row["id"]), D + 6 * M)
    assert [d.kind for d in differences] == expected
    if differences:
        assert (differences[0].decided_price, differences[0].decided_at) == (101, price_at)


def test_late_differences_uses_persisted_limit_fill_and_expiry(w):
    row = w.order(at=D - 10 * M, entry_type="limit", status="pending_fill")
    w.conn.execute("UPDATE orders SET expires_at=? WHERE id=?", ((D - 3 * M).isoformat(), row["id"]))
    order_protection.advance(w.conn, row["id"], now=D, applied_through=D - 2 * M)
    late = Bar("USDJPY", "1m", D - 4 * M, 100, 101, 99.5, 100, 1)
    w.reader._late = lambda pair: [late]
    assert [d.kind for d in w.reader.late_differences(orders.get(w.conn, row["id"]), D)] == ["limit"]
    w.conn.execute("UPDATE orders SET status='open',filled_at=? WHERE id=?", (D.isoformat(), row["id"]))
    order_protection.advance(w.conn, row["id"], now=D, filled_effective_at=D - 4 * M,
                             fill_bar_time=D - 5 * M)
    assert w.reader.late_differences(orders.get(w.conn, row["id"]), D) == []


def test_reader_uses_spread_of_late_bar_even_when_current_bar_is_narrow(w):
    row = w.order(at=D - 5 * M, horizon='swing', sl=99)
    row['direction'] = 'short'
    row['stop_loss'] = 100.6
    row['take_profit'] = None
    order_protection.advance(w.conn, row['id'], now=D, applied_through=D - 2 * M,
                             filled_effective_at=D - 5 * M)
    late = Bar('USDJPY', '1m', D - 3 * M, 100, 100.5, 99.5, 100, 1, spread=.2)
    reader = ProtectionReader(conn=w.conn, bars_from_fn=w.bars_from,
                              offsets_fn=lambda b: (0, b.spread), width=M,
                              rollover_fn=lambda at, now: market_hours.next_rollover(at),
                              late_fn=lambda pair: [late])
    look = reader.held(row, D)
    assert look.plan.action == Close('sl', 100.6, late.ts, 'bar')
    assert look.progress == {}
    assert w.asked == []
