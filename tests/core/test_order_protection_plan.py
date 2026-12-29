"""足・期限・約定・決済を時刻の順に見る純関数。実際に起きた並びと、期限の前後の境目で確かめる。"""
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.core.contracts import Bar
from agentic_fx.core.order_protection import (Close, Expire, Fill, plan_late, plan_open, plan_pending)

UTC = timezone.utc
M = timedelta(minutes=1)
D = datetime(2026, 12, 2, 21, 55, tzinfo=UTC)          # 期限の例 (判定する関数には入力で渡す)
LONG = {"direction": "long", "stop_loss": 99.0, "take_profit": 103.0, "requested_price": 100.0}
SHORT = {"direction": "short", "stop_loss": 101.0, "take_profit": 97.0, "requested_price": 100.0}


def bar(ts, o, h=None, l=None, c=None, width="1m"):
    return Bar("USDJPY", width, ts, o, h if h is not None else o, l if l is not None else o,
               c if c is not None else o, 1.0)


def held(order, bars, *, deadline=D, width=M, spread=0.0, **kw):
    return plan_open(order, bars, width=width, offsets_fn=lambda _bar: (-(spread) / 2, (spread) / 2), deadline=deadline, **kw)


def waiting(order, bars, *, expires_at=None, width=M, spread=0.0, may_fill=lambda _b, _price: True, **kw):
    return plan_pending(order, bars, width=width, offsets_fn=lambda _bar: (-(spread) / 2, (spread) / 2), expires_at=expires_at,
                        may_fill=may_fill, **kw)


# ---- 保有中 ------------------------------------------------------------------

def test_the_first_touched_bar_closes_even_when_later_bars_moved_away():
    """停止していた間の足。最新の足だけを見ると、SL に届いたことが分からない。"""
    t = datetime(2026, 12, 3, 8, 46, tzinfo=UTC)
    order = {**LONG, "stop_loss": 160.51, "take_profit": 161.41}
    bars = [bar(t, 160.60, 160.61, 160.56), bar(t + M, 160.569, 160.570, 160.485, 160.526),
            bar(t + 2 * M, 160.526, 160.542, 160.497), bar(t + 3 * M, 160.9)]
    plan = held(order, bars, deadline=None, spread=0.01)
    assert plan.action == Close("sl", pytest.approx(160.51), t + M, "bar")
    assert plan.applied_through == t


def test_no_touch_advances_through_every_bar():
    bars = [bar(D - 3 * M + i * M, 100.0) for i in range(3)]
    plan = held(LONG, bars)
    assert (plan.action, plan.applied_through, plan.missing_bars) == (None, D - M, 0)
    assert held(LONG, []).applied_through is None


@pytest.mark.parametrize("order, stop, target", [
    (LONG, bar(D - M, 100, 100, 98.9), bar(D - M, 100, 103.1)),
    (SHORT, bar(D - M, 100, 101.1), bar(D - M, 100, 100, 96.9))])
def test_on_the_fill_bar_only_the_stop_closes(order, stop, target):
    assert held(order, [stop], fill_bar_time=D - M).action.reason == "sl"
    assert held(order, [target]).action.reason == "tp"
    plan = held(order, [target], fill_bar_time=D - M)
    assert (plan.action, plan.applied_through) == (None, D - M)


def test_the_bar_ending_at_the_deadline_is_judged_before_the_deadline():
    plan = held(LONG, [bar(D - M, 100, 100, 98.5), bar(D, 100.4)])
    assert plan.action == Close("sl", 99.0, D - M, "bar")


def test_the_deadline_uses_the_open_and_ignores_the_high_and_low():
    plan = held(LONG, [bar(D - M, 100), bar(D, 100.4, 110, 90)], spread=0.02)
    assert plan.action == Close("day_rollover", pytest.approx(100.39), D, "deadline_bar")
    assert plan.applied_through == D - M
    short = held(SHORT, [bar(D, 100.4, 110, 90)], spread=0.02)
    assert short.action.price == pytest.approx(100.41)


@pytest.mark.parametrize("order, opened, reason", [
    (LONG, 98.0, "sl"), (LONG, 99.0, "sl"), (LONG, 103.0, "tp"), (LONG, 99.1, "day_rollover"),
    (SHORT, 101.0, "sl"), (SHORT, 97.0, "tp"), (SHORT, 100.9, "day_rollover"),
    ({**LONG, "take_profit": None}, 110.0, "day_rollover")])
def test_a_gap_at_the_deadline_changes_only_the_reason(order, opened, reason):
    action = held(order, [bar(D, opened)]).action
    assert (action.reason, action.price) == (reason, opened)


def test_a_missing_deadline_bar_uses_the_first_later_bar_and_says_so():
    """金曜の期限の後に足が無ければ、週明けの最初の足。閉場中は欠けに数えない。"""
    friday = datetime(2026, 12, 4, 21, 55, tzinfo=UTC)
    sunday = datetime(2026, 12, 6, 22, 0, tzinfo=UTC)
    plan = held(LONG, [bar(friday - M, 100), bar(sunday, 99.5)], deadline=friday)
    assert plan.action == Close("day_rollover", 99.5, sunday, "late_bar")
    assert (plan.missing_bars, plan.missing_from) == (5, friday)


def test_a_bar_crossing_the_deadline_is_not_judged():
    w = timedelta(minutes=15)
    start = D - timedelta(minutes=10)                       # 21:45〜22:00
    bars = [bar(start, 100, 110, 90, width="15m"), bar(start + w, 100.2, width="15m")]
    plan = held(LONG, bars, width=w)
    assert plan.action == Close("day_rollover", 100.2, start + w, "deadline_bar")
    assert plan.applied_through == start


def test_without_a_deadline_the_position_is_held_past_the_boundary():
    assert held(LONG, [bar(D, 100), bar(D + M, 100)], deadline=None).applied_through == D + M


@pytest.mark.parametrize("applied, expected", [(D + M, Close("sl", 99.0, D, "bar")),
                                                (D - M, None), (None, None)])
def test_late_plan_uses_only_the_inclusive_watermark_window(applied, expected):
    bars = [bar(D - M, 100, 100, 98), bar(D, 100, 100, 98), bar(D + M, 100, 100, 98)]
    assert plan_late(LONG, bars, width=M, offsets_fn=lambda _bar: (-(0) / 2, (0) / 2), first=D, applied_through=applied,
                     deadline=None, fill_bar_time=None) == expected


def test_late_plan_excludes_bar_ending_after_deadline():
    assert plan_late(LONG, [bar(D - M, 100, 100, 98), bar(D, 100, 100, 98)],
                     width=M, offsets_fn=lambda _bar: (-(0) / 2, (0) / 2), first=D - M, applied_through=D,
                     deadline=D, fill_bar_time=None) == Close("sl", 99, D - M, "bar")


def test_late_plan_never_uses_the_bar_that_crosses_the_deadline():
    assert plan_late(LONG, [bar(D, 100, 100, 98)], width=M, offsets_fn=lambda _bar: (-(0) / 2, (0) / 2), first=D - M,
                     applied_through=D, deadline=D, fill_bar_time=None) is None


def test_late_plan_takes_the_earliest_bar_whatever_the_order_of_arrival():
    bars = [bar(D + M, 104, 104, 100), bar(D, 100, 100, 98)]
    assert plan_late(LONG, bars, width=M, offsets_fn=lambda _bar: (-(0) / 2, (0) / 2), first=D, applied_through=D + M,
                     deadline=None, fill_bar_time=None) == Close("sl", 99.0, D, "bar")


@pytest.mark.parametrize("at, expected", [(D - M, None), (D, "tp"), (D + M, None)])
def test_late_plan_has_inclusive_first_and_watermark_edges(at, expected):
    bars = [bar(at, 104, 104, 100)]
    close = plan_late(LONG, bars, width=M, offsets_fn=lambda _bar: (-(0) / 2, (0) / 2), first=D,
                      applied_through=D, deadline=None, fill_bar_time=None)
    assert (close.reason if close else None) == expected


def test_late_plan_does_not_close_on_fill_bar_for_take_profit_only():
    assert plan_late(LONG, [bar(D, 104)], width=M, offsets_fn=lambda _bar: (-(0) / 2, (0) / 2), first=D,
                     applied_through=D, deadline=None, fill_bar_time=D) is None


# ---- 約定待ち ----------------------------------------------------------------

@pytest.mark.parametrize("order, reach, price", [
    (LONG, bar(D, 101, 101, 99.9), 100.0), (LONG, bar(D, 99.5), 99.5),
    (SHORT, bar(D, 99, 100.1, 99), 100.0)])
def test_a_reached_limit_fills_at_the_first_allowed_bar(order, reach, price):
    plan = waiting(order, [bar(D - M, 101 if order is LONG else 99), reach, bar(D + M, 100)])
    assert plan.action == Fill(reach, price) and plan.applied_through == D - M


def test_a_bar_that_may_not_fill_is_consumed_and_only_reached_bars_are_asked():
    asked = []

    def may_fill(b, price):
        asked.append((b.ts, price))
        return b.ts >= D + M
    bars = [bar(D - M, 101), bar(D, 99.5), bar(D + M, 100)]
    plan = waiting(LONG, bars, may_fill=may_fill)
    assert plan.action.bar.ts == D + M and plan.applied_through == D
    assert asked == [(D, 99.5), (D + M, 100.0)]


def test_the_bar_ending_at_the_expiry_can_fill_and_the_next_cannot():
    assert isinstance(waiting(LONG, [bar(D - M, 100)], expires_at=D).action, Fill)
    plan = waiting(LONG, [bar(D - M, 101), bar(D, 100)], expires_at=D)
    assert plan.action == Expire() and plan.applied_through == D - M
    crossing = waiting(LONG, [bar(D - M, 100)], expires_at=D - timedelta(seconds=1))
    assert crossing.action == Expire() and crossing.applied_through is None


# ---- 順序と欠け --------------------------------------------------------------

def test_missing_bars_are_counted_from_the_previous_mark():
    plan = held(LONG, [bar(D - 5 * M, 100), bar(D - 2 * M, 100)], after=D - 7 * M)
    assert (plan.missing_bars, plan.missing_from) == (3, D - 6 * M)


@pytest.mark.parametrize("run", [held, waiting])
@pytest.mark.parametrize("bars, after", [
    ([bar(D - M, 101), bar(D - 2 * M, 101)], None), ([bar(D - M, 101), bar(D - M, 101)], None),
    ([bar(D - M, 101)], D - M)])
def test_bars_out_of_order_are_refused(run, bars, after):
    with pytest.raises(ValueError):
        run(LONG, bars, after=after)
