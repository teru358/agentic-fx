from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.core.contracts import Bar
from agentic_fx.core.late_bars import late_differences

M = timedelta(minutes=1)
T = datetime(2026, 12, 2, 21, 0, tzinfo=timezone.utc)      # 発注
FILL = T + 5 * M
CLOSE = T + 20 * M
DAY = T + 15 * M


def bar(at, *, low=100.0, high=100.5, opened=100.2):
    return Bar("USDJPY", "1m", at, opened, high, low, opened, 1.0)


SL, TP, BOTH = {"low": 98.9}, {"high": 103.1}, {"low": 98.9, "high": 103.1}


def order(status="closed", **fields):
    row = {"id": 7, "pair": "USDJPY", "direction": "long", "entry_type": "market",
           "horizon": "day", "status": status, "created_at": T.isoformat(),
           "updated_at": (CLOSE + 9 * M).isoformat(), "filled_at": FILL.isoformat(),
           "closed_at": (CLOSE + 2 * M).isoformat() if status == "closed" else None,
           "requested_price": None, "avg_fill_price": 100.0, "close_price": 101.0,
           "stop_loss": 99.0, "take_profit": 103.0, "expires_at": None}
    return {**row, **fields}


def limit(status, **fields):
    unfilled = status in ("pending_fill", "expired", "cancelled")
    return order(status, **{"entry_type": "limit", "requested_price": 99.8,
                            **({"filled_at": None, "avg_fill_price": None} if unfilled else {}),
                            **fields})


def mark(basis="bar", at=CLOSE, price=101.0, reason="tp", **fields):
    return {"close_basis": basis, "close_price_at": at, "close_price": price,
            "close_reason": reason, **fields}


def found(row, *bars, first=FILL, deadline=None, fill_bar=None, protection=None):
    got = late_differences(row, bars, width=M, offsets_fn=lambda _bar: (-(0.0) / 2, (0.0) / 2), first=first, deadline=deadline,
                           fill_bar_time=fill_bar, mark=protection or {})
    return [(d.kind, d.bar.ts) for d in got]


@pytest.mark.parametrize("touch, kind", [(SL, "sl"), (TP, "tp"), (BOTH, "both"), ({}, None)])
@pytest.mark.parametrize("status", ["closed", "closing"])
def test_a_contact_before_the_close_is_a_difference(status, touch, kind):
    at = CLOSE - 3 * M
    expected = [(kind, at)] if kind else []
    assert found(order(status), bar(at, **touch), protection=mark()) == expected


@pytest.mark.parametrize("basis, at, seen", [
    ("bar", CLOSE - M, True), ("bar", CLOSE, False), ("bar", CLOSE + M, False),
    # 気配で決めた決済は、その時刻までに終わった足とだけ比べる
    (None, CLOSE - M, True), (None, CLOSE - M / 2, False), (None, CLOSE, False)])
def test_the_close_bounds_the_bars_that_are_compared(basis, at, seen):
    assert bool(found(order(), bar(at, **SL), protection=mark(basis))) is seen


@pytest.mark.parametrize("at, seen", [(FILL - M, False), (FILL, True)])
def test_bars_before_the_position_are_not_compared(at, seen):
    assert bool(found(order(), bar(at, **SL), protection=mark())) is seen


def test_a_close_without_a_record_is_bounded_by_its_closed_at():
    end = CLOSE + 2 * M
    assert found(order(), bar(end - M, **SL)) == [("sl", end - M)]
    assert found(order(), bar(end, **SL)) == []


def test_the_fill_bar_counts_its_stop_but_not_its_target():
    assert found(order(), bar(FILL, **TP), fill_bar=FILL, protection=mark()) == []
    assert found(order(), bar(FILL, **BOTH), fill_bar=FILL, protection=mark()) == [("sl", FILL)]


def test_only_the_first_contact_is_reported_whatever_the_order_of_arrival():
    early, late = FILL + M, FILL + 4 * M
    assert found(order(), bar(late, **SL), bar(early, **TP), protection=mark()) == [("tp", early)]


def test_the_decided_price_and_time_are_the_stored_ones():
    (got,) = late_differences(order(), [bar(FILL, **SL)], width=M, offsets_fn=lambda _bar: (-(0.0) / 2, (0.0) / 2), first=FILL,
                              deadline=None, fill_bar_time=None, mark=mark())
    assert (got.order_id, got.pair, got.decided_price, got.decided_at) == (7, "USDJPY", 101.0, CLOSE)


@pytest.mark.parametrize("basis", ["late_bar", "live_quote"])
@pytest.mark.parametrize("opened, kind", [(98.0, "sl"), (103.5, "tp"), (100.7, "deadline"),
                                          (101.0, None)])
def test_the_missing_deadline_bar_is_compared_by_its_open(basis, opened, kind):
    late = bar(DAY, opened=opened, low=90.0, high=110.0)     # 高値・安値は期限の後の値動き
    got = found(order(), late, deadline=DAY, protection=mark(basis, reason="day_rollover"))
    assert got == ([(kind, DAY)] if kind else [])


def test_a_contact_before_the_deadline_wins_over_the_deadline_bar():
    got = found(order(), bar(DAY, opened=100.7), bar(DAY - M, **SL), deadline=DAY,
                protection=mark("late_bar", reason="day_rollover"))
    assert got == [("sl", DAY - M)]


@pytest.mark.parametrize("basis", ["bar", "deadline_bar"])
def test_bars_after_the_deadline_are_ignored_when_its_bar_was_used(basis):
    assert found(order(), bar(DAY, **SL), deadline=DAY, protection=mark(basis)) == []


@pytest.mark.parametrize("bar_time", [CLOSE, CLOSE + M])
def test_bars_from_the_price_used_for_the_day_close_are_ignored(bar_time):
    assert found(order(), bar(bar_time, opened=98.0), deadline=DAY,
                 protection=mark("late_bar", reason="day_rollover")) == []


TOUCH = {"low": 99.7}


@pytest.mark.parametrize("at, seen", [(T - M, False), (T, True), (T + 9 * M, True),
                                      (T + 10 * M, False)])
def test_a_waiting_limit_is_compared_up_to_its_watermark(at, seen):
    row = limit("pending_fill")
    got = found(row, bar(at, **TOUCH), protection={"applied_through": T + 9 * M})
    assert got == ([("limit", at)] if seen else [])
    assert found(row, bar(at, **TOUCH)) == []


@pytest.mark.parametrize("status", ["pending_fill", "expired", "cancelled", "closed"])
@pytest.mark.parametrize("over, seen", [(0, True), (1, False)])
def test_a_bar_that_ends_after_the_expiry_never_fills(status, over, seen):
    row = limit(status, expires_at=(T + 3 * M - timedelta(seconds=over)).isoformat())
    got = found(row, bar(T + 2 * M, **TOUCH),
                protection={**mark(), "applied_through": T + 9 * M})
    assert bool(got) is seen


@pytest.mark.parametrize("status", ["expired", "cancelled"])
def test_an_ended_limit_is_compared_up_to_its_end_without_the_watermark(status):
    end = CLOSE + 9 * M
    protection = {"applied_through": T}
    assert found(limit(status), bar(end - M, **TOUCH), protection=protection) == [("limit", end - M)]
    assert found(limit(status), bar(end - M / 2, **TOUCH), protection=protection) == []


@pytest.mark.parametrize("status", ["open", "closing", "closed"])
def test_a_filled_limit_is_compared_before_its_fill_bar(status):
    protection = mark()
    assert found(limit(status), bar(FILL - M, **TOUCH), fill_bar=FILL,
                 protection=protection) == [("limit", FILL - M)]
    assert found(limit(status), bar(FILL, **TOUCH), fill_bar=FILL, protection=protection) == []


def test_a_closed_limit_may_differ_both_before_its_fill_and_before_its_close():
    got = found(limit("closed"), bar(FILL + M, **SL), bar(FILL - M, **TOUCH), fill_bar=FILL,
                protection=mark())
    assert got == [("limit", FILL - M), ("sl", FILL + M)]


def test_an_open_position_is_left_to_the_protection():
    assert found(order("open"), bar(FILL + M, **SL), protection={"applied_through": CLOSE}) == []


@pytest.mark.parametrize("row", [
    order("submitted"), order("close_unknown"), order("cancel_unknown"), order("protection_pending"),
    order("mystery"), order("closed", stop_loss=None), order("closed", take_profit=float("nan")),
    order("closed", filled_at=None), order("closing"), order("closed", direction="?"),
    limit("expired", filled_at=FILL.isoformat()), limit("pending_fill", requested_price=None),
    limit("pending_fill", expires_at="soon"), limit("closed", filled_at=None)])
def test_an_order_that_cannot_be_judged_is_unknown_once(row):
    got = found(row, bar(T + 2 * M), bar(T + 3 * M))
    assert got == [("unknown", T + 2 * M)]


def test_an_unresolved_order_has_no_end():
    late = T + 500 * M
    assert found(order("close_unknown"), bar(late)) == [("unknown", late)]
    assert found(order("close_unknown"), bar(T - M)) == []


@pytest.mark.parametrize("at, seen", [
    (T - M, False), (T - M / 2, True), (CLOSE - M, True), (CLOSE, False)])
def test_an_unjudgeable_order_counts_only_the_bars_of_its_lifetime(at, seen):
    row = order(direction="sideways", closed_at=CLOSE.isoformat())
    assert found(row, bar(at)) == ([("unknown", at)] if seen else [])


def test_a_reversed_lifetime_is_unknown_rather_than_out_of_range():
    row = order("closed", closed_at=(T - 5 * M).isoformat())
    assert found(row, bar(T + 90 * M)) == [("unknown", T + 90 * M)]


@pytest.mark.parametrize("status", ["approval_pending", "rejected", "invalidated"])
def test_an_order_that_never_lived_is_skipped(status):
    assert found(order(status), bar(T + M, **BOTH)) == []


def test_unfilled_limits_do_not_need_a_stop():
    assert found(limit("cancelled", stop_loss=None), bar(T + M, **TOUCH)) == [("limit", T + M)]
