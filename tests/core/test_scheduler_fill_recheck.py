"""指値に届いた足で資金制約を再検査する。"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.core import accounting, risk_gate, scheduler, sizing, time_cutover
from agentic_fx.store import orders
from tests.core.test_scheduler_protection import World, T, M, HALF


def pending(w, *, direction="long", horizon="day", quantity=0.01, at=None):
    return orders.insert(
        w.conn, pair="USDJPY", direction=direction, entry_type="limit", horizon=horizon,
        status="pending_fill", now=at or w.now, quantity=quantity, requested_price=148.2,
        stop_loss=147.8 if direction == "long" else 148.6,
        take_profit=149.0 if direction == "long" else 147.0,
        expires_at=(w.now + timedelta(hours=4)).isoformat())


def broken(*args, **kwargs):
    raise RuntimeError("unreadable")


@pytest.mark.parametrize("base,held", [(1_000_000, False), (1_020_000, False),
    (1_000_000 / .97, True), (None, True), (0, True), (-1, True),
    (float("inf"), True), (float("nan"), True), ("error", True)])
def test_daily_loss_boundaries_keep_watermark_and_expiry(tmp_path, monkeypatch, base, held):
    w = World(tmp_path)
    w.sched.settings = w.sched.settings.model_copy(update={"risk": w.sched.settings.risk.model_copy(update={"daily_loss_limit_pct": 3})})
    oid = pending(w)
    monkeypatch.setattr(accounting, "daily_start_equity", broken if base == "error" else lambda *a: base)
    w.add(T, 148.1)
    w.tick(T + M)
    assert (w.row(oid)["status"] == "pending_fill") is held
    if held:
        assert w.mark(oid)["applied_through"] == T
        w.tick(T + 245 * M)
        assert w.row(oid)["status"] == "expired"


def test_daily_hold_protects_sl_and_notices_once_and_prunes(tmp_path, monkeypatch):
    w = World(tmp_path)
    oid = pending(w)
    held = w.held()
    monkeypatch.setattr(accounting, "daily_start_equity", lambda *a: None)
    w.add(T, 147.0, 148.1)
    w.tick(T + M)
    w.tick(T + 2 * M)
    assert w.row(held)["close_reason"] == "sl"
    assert w.row(oid)["status"] == "pending_fill"
    assert w.log().count("limit_fill_held") == 1
    assert w.sched.limit_fill_hold_reason
    monkeypatch.setattr(accounting, "daily_start_equity", lambda *a: 980_000)
    w.tick(T + 3 * M)
    assert w.row(oid)["status"] == "pending_fill"
    assert w.log().count("limit_fill_released") == 1
    w.add(T + 3 * M, 148.1)
    w.tick(T + 4 * M)
    assert w.row(oid)["status"] == "open"
    assert not w.sched.limit_fill_hold_reason
    assert not w.sched._fill_skip_notices


@pytest.mark.parametrize("direction,opened,allowed", [
    ("long", 147.7, False), ("long", 147.81, False), ("long", 147.8 + .05 - HALF, True),
    ("short", 148.7, False), ("short", 148.59, False), ("short", 148.6 - .05 + HALF, True)])
def test_gap_stop_side_and_minimum_distance(tmp_path, direction, opened, allowed):
    w = World(tmp_path)
    oid = pending(w, direction=direction)
    w.add(T, opened)
    w.tick(T + M)
    assert (w.row(oid)["status"] == "open") is allowed
    if not allowed:
        assert w.mark(oid)["applied_through"] == T


@pytest.mark.parametrize("age,allowed", [(10, True), (10.01, False)])
def test_fill_bar_age_boundary(tmp_path, age, allowed):
    w = World(tmp_path)
    oid = pending(w)
    w.add(T, 148.1)
    w.tick(T + (1 + age) * M)
    assert (w.row(oid)["status"] == "open") is allowed
    if not allowed:
        assert w.mark(oid)["applied_through"] == T


@pytest.mark.parametrize("status", ["submit_unknown", "cancel_unknown", "close_unknown", "closing"])
def test_unknown_is_read_immediately_before_fill(tmp_path, status):
    w = World(tmp_path)
    oid = pending(w)
    orders.insert(w.conn, pair="USDJPY", direction="long", entry_type="market",
                  horizon="swing", status=status, now=T, quantity=.01, avg_fill_price=148.2)
    w.add(T, 148.1)
    w.sched._advance_pending(w.row(oid), T + M)
    assert w.row(oid)["status"] == "pending_fill"
    assert w.mark(oid)["applied_through"] == T


@pytest.mark.parametrize("cutoff", [datetime(2026, 7, 24, 19, tzinfo=timezone.utc),
                                    datetime(2026, 12, 4, 20, tzinfo=timezone.utc)])
@pytest.mark.parametrize("horizon,offset,allowed", [("swing", -1, True), ("swing", 0, False), ("day", 0, True)])
def test_friday_uses_bar_end_even_for_delayed_batch(tmp_path, cutoff, horizon, offset, allowed):
    w = World(tmp_path, base=cutoff - 5 * M)
    w.sched.settings = w.sched.settings.model_copy(update={"risk": w.sched.settings.risk.model_copy(update={"friday_swing_cutoff_ny": "15:00"})})
    oid = pending(w, horizon=horizon)
    w.add(cutoff + (offset - 1) * M, 148.1, 148.1)
    w.tick(cutoff + 2 * M)
    assert (w.row(oid)["status"] == "open") is allowed


def test_position_limit_trims_only_newest_and_keeps_equality(tmp_path):
    w = World(tmp_path)
    w.held()
    first, second = pending(w), pending(w)
    w.sched.settings = w.sched.settings.model_copy(update={"risk": w.sched.settings.risk.model_copy(update={"max_positions": 2})})
    w.tick(T)
    assert w.row(second)["status"] == "cancelled"
    assert w.row(first)["status"] == "pending_fill"
    w.tick(T + M)
    assert w.row(first)["status"] == "pending_fill"


def test_only_one_limit_fills_per_account_snapshot(tmp_path):
    w = World(tmp_path)
    first, second = pending(w), pending(w)
    w.add(T, 148.1)
    w.tick(T + M)
    assert w.row(first)["status"] == "open"
    assert w.row(second)["status"] == "pending_fill"
    assert w.mark(second)["applied_through"] == T
    w.add(T + M, 148.1)
    w.tick(T + 2 * M)
    assert w.row(second)["status"] == "open"


@pytest.mark.parametrize("source", ["rate", "account", "unknown"])
def test_candidate_read_failure_consumes_bar_without_blocking_other_orders(tmp_path, monkeypatch, source):
    w = World(tmp_path)
    first, second = pending(w), pending(w)
    w.add(T, 148.1)
    if source == "rate":
        obj, name = w.executor, "cycle_rate_fn"
    elif source == "account":
        obj, name = accounting, "current_account"
    else:
        obj, name = scheduler, "has_unresolved_unknown"
    original = getattr(obj, name)
    monkeypatch.setattr(obj, name, broken)
    w.sched._advance_pending(w.row(first), T + M)
    assert w.row(first)["status"] == "pending_fill"
    assert w.mark(first)["applied_through"] == T
    monkeypatch.setattr(obj, name, original)
    w.sched._advance_pending(w.row(second), T + M)
    assert w.row(second)["status"] == "open"


def test_fixed_quantity_loss_recovers_on_next_bar_and_accepts_equality(tmp_path, monkeypatch):
    w = World(tmp_path)
    oid = pending(w, quantity=.1)
    price = 148.1 + HALF
    loss = .1 * ((price - 147.8 + 2 * HALF) * 100_000 + w.sched.settings.risk.commission_per_lot)
    cap_equity = loss / (w.sched.settings.risk.risk_per_trade_pct / 100)
    monkeypatch.setattr(accounting, "current_account", lambda *a: (cap_equity - 1, cap_equity))
    w.add(T, 148.1)
    w.sched._advance_pending(w.row(oid), T + M)
    assert w.row(oid)["status"] == "pending_fill"
    monkeypatch.setattr(accounting, "current_account", lambda *a: (cap_equity, cap_equity))
    w.add(T + M, 148.1)
    w.sched._advance_pending(w.row(oid), T + 2 * M)
    assert w.row(oid)["status"] == "open"
    assert w.row(oid)["quantity"] == .1


def test_daily_loss_resumes_at_ny_boundary_without_replaying_older_bars(tmp_path):
    start = datetime(2026, 12, 2, 21, 58, tzinfo=timezone.utc)
    from agentic_fx.core.paper_dd import DDPolicy
    w = World(tmp_path, base=start, dd_policy=DDPolicy.RECORD_ONLY)
    oid = pending(w, horizon="swing")
    w.executor.broker.equity = lambda: (980_000, 980_000)
    w.add(start, 148.1, 148.1)
    w.tick(start + M)
    assert w.row(oid)["status"] == "pending_fill"
    boundary = start + 2 * M
    w.tick(boundary)
    assert w.row(oid)["status"] == "pending_fill"
    assert w.sched.limit_fill_hold_reason is None
    w.add(boundary, 148.1)
    w.tick(boundary + M)
    assert w.row(oid)["status"] == "open"
    assert w.log().count("limit_fill_held") == w.log().count("limit_fill_released") == 1


@pytest.mark.parametrize("old,new,held", [(1_000_000, 980_000, True),
    (980_000, 1_000_000, True), (None, 980_000, True), (980_000, None, True),
    (980_000, 980_000, False)])
def test_cutover_uses_larger_daily_reference(tmp_path, monkeypatch, old, new, held):
    from agentic_fx.core import market_hours
    now = datetime(2026, 12, 2, 21, 30, tzinfo=timezone.utc)
    from agentic_fx.core.paper_dd import DDPolicy
    w = World(tmp_path, base=now, dd_policy=DDPolicy.RECORD_ONLY)
    oid = pending(w)
    w.executor.broker.equity = lambda: (980_000, 980_000)
    monkeypatch.setattr(time_cutover, "active_window", lambda *a: (now - M, now + 30 * M))
    def reference(conn, at, day_start, **kw):
        value = new if day_start == market_hours.trading_day_start(at) else old
        return None if value is None else (value, now.isoformat())
    monkeypatch.setattr(accounting, "daily_start_snapshot", reference)
    w.add(now, 148.1)
    w.tick(now + M)
    assert (w.row(oid)["status"] == "pending_fill") is held


@pytest.mark.parametrize("cause", ["reservation", "expiry"])
def test_unknown_created_by_cancellation_blocks_later_fill(tmp_path, monkeypatch, cause):
    from agentic_fx.core.contracts import BrokerResult
    from agentic_fx.store import order_protection
    w = World(tmp_path)
    first = pending(w)
    second = pending(w)
    if cause == "reservation":
        w.held()
    else:
        w.conn.execute("UPDATE orders SET expires_at=? WHERE id=?", ((T + M).isoformat(), first))
        w.conn.commit()
    monkeypatch.setattr(w.executor.broker, "cancel", lambda *a: BrokerResult(status="unknown", message="lost"))
    w.add(T + M, 148.1)
    w.tick(T + 2 * M)
    cancelled, waiting = (second, first) if cause == "reservation" else (first, second)
    assert w.row(cancelled)["status"] == "cancel_unknown"
    assert w.row(waiting)["status"] == "pending_fill"
    assert order_protection.get(w.conn, waiting)["applied_through"] == T + M


def test_repeated_candidate_read_failure_cannot_fill_old_bar_after_recovery(tmp_path, monkeypatch):
    w = World(tmp_path)
    oid = pending(w)
    w.add(T, 148.1)
    real = w.sched.protection._bars_from
    monkeypatch.setattr(w.sched.protection, "_bars_from", broken)
    for minute in (1, 5, 10):
        with pytest.raises(RuntimeError):
            w.sched._advance_pending(w.row(oid), T + minute * M)
    monkeypatch.setattr(w.sched.protection, "_bars_from", real)
    w.sched._advance_pending(w.row(oid), T + 12 * M)
    assert w.row(oid)["status"] == "pending_fill"
    assert w.mark(oid)["applied_through"] == T


def test_rechecks_fetch_rates_only_on_reached_bars_and_deduplicate_reasons(tmp_path, monkeypatch):
    w = World(tmp_path)
    oid = pending(w)
    calls = []
    real = w.executor.rate_fn
    def rate(*a, **kw):
        calls.append(a[0])
        return real(*a, **kw)
    monkeypatch.setattr(w.executor, "rate_fn", rate)
    w.add(T, 148.4)
    w.sched._advance_pending(w.row(oid), T + M)
    assert calls == []
    monkeypatch.setattr(accounting, "current_account", lambda *a: (1, 1))
    w.add(T + M, 148.1, 148.1)
    w.sched._advance_pending(w.row(oid), T + 3 * M)
    assert calls == ["JPY", "JPY"]
    assert w.log().count("limit_fill_skipped") == 1
    w.conn.execute("UPDATE orders SET status='cancelled' WHERE id=?", (oid,))
    w.conn.commit()
    w.sched._refresh_suppressed_count()
    assert not w.sched._fill_skip_notices


@pytest.mark.parametrize("direction,sl,tp,entry,expected", [
    ("long", 100, 120, 105, []), ("short", 110, 90, 105, []),
    ("long", 100, 120, 104.99, ["distance"]), ("short", 110, 90, 105.01, ["distance"]),
    ("long", 100, 120, 111, ["rr"]), ("long", 100, 120, 121, ["side", "distance", "rr"]),
    ("short", 110, 90, 89, ["side", "distance", "rr"]),
    ("long", 100, None, 105, ["take_profit"]),
])
def test_shared_entry_rules_exact_distance_rr_and_sides(direction, sl, tp, entry, expected):
    from agentic_fx.core.contracts import Direction
    from tests.core.test_scheduler import SETTINGS, SPEC
    spec = replace(SPEC, pip_size=1)
    rule = SETTINGS.risk.pair_rules["USDJPY"].model_copy(update={
        "sl_distance_min_pips": 5, "sl_distance_max_pips": 20, "assumed_spread_pips": 0})
    risk = SETTINGS.risk.model_copy(update={"pair_rules": {"USDJPY": rule}})
    reasons = risk_gate.entry_reasons(pair="USDJPY", direction=Direction(direction),
        entry=entry, sl=sl, tp=tp, spec=spec, risk=risk, spread=0.0)
    assert len(reasons) == len(expected)
    assert all(word in reason for word, reason in zip(expected, reasons))


@pytest.mark.parametrize("horizon,lots,exceeds", [("day", 1, False), ("day", 1.0001, True),
                                                 ("swing", .5, False), ("swing", .5001, True)])
def test_fixed_quantity_risk_boundary_and_swing_factor(horizon, lots, exceeds):
    from agentic_fx.core.contracts import ConversionRate, Horizon
    from tests.core.test_scheduler import SETTINGS, SPEC
    risk = SETTINGS.risk
    rule = risk.pair_rules["USDJPY"]
    per_lot = (.4 + rule.assumed_spread_pips * SPEC.pip_size) * SPEC.contract_size + risk.commission_per_lot
    equity = per_lot / (risk.risk_per_trade_pct / 100)
    factor = 1 if horizon == "day" else risk.swing_risk_factor / .5
    assert sizing.exceeds_trade_risk(
        quantity=lots * factor, equity=equity, entry_price=148.2, stop_loss=147.8,
        horizon=Horizon(horizon), pair="USDJPY", spec=SPEC, risk=risk, account_currency="JPY",
        quote_to_account=ConversionRate(1.0, "JPY", "JPY", (T,)),
        spread=rule.assumed_spread_pips * SPEC.pip_size) is exceeds


def test_a_quantity_just_sized_is_never_over_its_own_limit():
    from agentic_fx.core.contracts import ConversionRate, Horizon
    from tests.core.test_scheduler import SETTINGS, SPEC
    rate = ConversionRate(1.0, "JPY", "JPY", (T,))
    for step in range(1, 400):
        common = dict(equity=1_000_000 + step * 137.31, entry_price=148.2, horizon=Horizon.DAY,
                      stop_loss=148.2 - .05 - step * .003, pair="USDJPY", spec=SPEC,
                      risk=SETTINGS.risk, account_currency="JPY", quote_to_account=rate,
                      spread=SETTINGS.risk.pair_rules["USDJPY"].assumed_spread_pips
                      * SPEC.pip_size)
        size = sizing.compute_size(**common)
        assert not sizing.exceeds_trade_risk(quantity=size.quantity, **common)


def test_an_unreadable_price_width_keeps_the_bar_for_a_retry_and_does_not_block_expiry(tmp_path, monkeypatch):
    w = World(tmp_path)
    oid = pending(w)
    w.add(T, 148.1)
    real = w.executor.spec_fn
    monkeypatch.setattr(w.executor, "spec_fn", broken)
    with pytest.raises(RuntimeError):
        w.sched._advance_pending(w.row(oid), T + M)
    assert w.mark(oid) is None or w.mark(oid)["applied_through"] is None
    monkeypatch.setattr(w.executor, "spec_fn", real)
    w.sched._advance_pending(w.row(oid), T + 2 * M)
    assert w.row(oid)["status"] == "open"


def test_an_unknown_account_is_not_reported_as_a_daily_loss(tmp_path, monkeypatch):
    w = World(tmp_path)
    pending(w)
    monkeypatch.setattr(accounting, "current_account", broken)
    w.tick(T + M)
    assert "limit_fill_held" not in w.log() and w.sched.limit_fill_hold_reason is None


def test_shared_rr_includes_configured_spread():
    from agentic_fx.core.contracts import Direction
    from tests.core.test_scheduler import SETTINGS, SPEC
    spec = replace(SPEC, pip_size=1)
    rule = SETTINGS.risk.pair_rules["USDJPY"].model_copy(update={"assumed_spread_pips": 1})
    risk = SETTINGS.risk.model_copy(update={"pair_rules": {"USDJPY": rule}})
    assert risk_gate.entry_reasons(pair="USDJPY", direction=Direction.LONG,
        entry=105, sl=100, tp=114, spec=spec, risk=risk, spread=1.0) == ["rr 1.33 < 1.5"]


def test_gap_skip_notice_is_once_per_rule_even_when_distance_changes(tmp_path):
    w = World(tmp_path)
    oid = pending(w)
    w.add(T, 147.82, 147.83)
    w.tick(T + 2 * M)
    assert w.row(oid)["status"] == "pending_fill"
    assert w.log().count("limit_fill_skipped") == 1


def test_recorded_fill_stops_other_fills_even_if_activity_fails(tmp_path, monkeypatch):
    w = World(tmp_path)
    first, second = pending(w), pending(w)
    w.add(T, 148.1)
    real = w.sched.activity.write
    def write(category, event, *args, **kwargs):
        if event == "limit_filled":
            raise RuntimeError("log unavailable")
        return real(category, event, *args, **kwargs)
    monkeypatch.setattr(w.sched.activity, "write", write)
    w.tick(T + M)
    assert w.row(first)["status"] == "open"
    assert w.row(second)["status"] == "pending_fill"
    assert w.mark(second)["applied_through"] == T


def test_daily_loss_boundaries_exact_equity():
    from tests.core.test_scheduler import SETTINGS
    risk = SETTINGS.risk.model_copy(update={"daily_loss_limit_pct": 3})
    assert risk_gate.daily_loss_reasons(100, 97, risk) == ["daily loss 3.00% >= 3%"]
    assert risk_gate.daily_loss_reasons(100, 97.001, risk) == []


def _over(equity, *, account_currency="JPY"):
    from agentic_fx.core.contracts import ConversionRate, Horizon
    from tests.core.test_scheduler import SETTINGS, SPEC
    risk = SETTINGS.risk
    per_lot = ((.4 + risk.pair_rules["USDJPY"].assumed_spread_pips * SPEC.pip_size)
               * SPEC.contract_size + risk.commission_per_lot)
    return sizing.exceeds_trade_risk(
        quantity=1, equity=(per_lot + equity) / (risk.risk_per_trade_pct / 100), entry_price=148.2,
        stop_loss=147.8, horizon=Horizon.DAY, pair="USDJPY", spec=SPEC, risk=risk,
        account_currency=account_currency, quote_to_account=ConversionRate(1.0, "JPY", "JPY", (T,)),
        spread=risk.pair_rules["USDJPY"].assumed_spread_pips * SPEC.pip_size)


def test_rounding_noise_is_not_an_excess_but_a_real_one_is():
    assert _over(-5e-7) is False
    assert _over(-1e-3) is True


def test_a_rate_to_another_currency_is_refused():
    with pytest.raises(sizing.SizingError):
        _over(0, account_currency="USD")


def test_a_missing_account_snapshot_refuses_the_fill(tmp_path, monkeypatch):
    w = World(tmp_path)
    oid = pending(w)
    w.add(T, 148.1)
    monkeypatch.setattr(accounting, "current_account", lambda *a: None)
    w.sched._advance_pending(w.row(oid), T + M)
    assert w.row(oid)["status"] == "pending_fill"
    assert "no fresh account snapshot" in w.log()


def test_the_next_fill_waits_until_a_snapshot_includes_the_previous_one(tmp_path, monkeypatch):
    w = World(tmp_path)
    first, second = pending(w), pending(w)
    w.add(T, 148.1)
    w.tick(T + M)
    assert w.row(first)["status"] == "open"
    assert "account snapshot does not include it yet" in w.log()
    with monkeypatch.context() as m:
        m.setattr(w.sched, "_mark_to_market", lambda now: True)    # 記録できずに続けた tick
        w.add(T + M, 148.1)
        w.tick(T + 2 * M)
        assert w.row(second)["status"] == "pending_fill"
    w.add(T + 2 * M, 148.1)
    w.tick(T + 3 * M)
    assert w.row(second)["status"] == "open"


def test_the_shown_hold_reason_is_dropped_when_it_can_no_longer_be_judged(tmp_path, monkeypatch):
    from agentic_fx.core import market_hours
    w = World(tmp_path)
    pending(w)
    monkeypatch.setattr(accounting, "daily_start_equity", lambda *a: None)
    w.tick(T + M)
    assert w.sched.limit_fill_hold_reason
    with monkeypatch.context() as m:
        m.setattr(market_hours, "is_market_open", lambda now: False)
        w.tick(T + 2 * M)
        assert w.sched.limit_fill_hold_reason is None
    w.tick(T + 3 * M)
    assert w.sched.limit_fill_hold_reason
    with monkeypatch.context() as m:
        m.setattr(accounting, "current_account", broken)
        w.tick(T + 4 * M)
        assert w.sched.limit_fill_hold_reason is None
    w.tick(T + 5 * M)
    assert w.log().count("limit_fill_held") == 1


def test_a_non_positive_equity_is_only_recorded_as_the_cancel(tmp_path, monkeypatch):
    w = World(tmp_path)
    oid = pending(w)
    monkeypatch.setattr(accounting, "current_account", lambda *a: (-1.0, 1_000_000.0))
    w.tick(T + M)
    assert w.row(oid)["status"] == "cancelled"
    assert "limit_fill_held" not in w.log()


def test_a_skip_notice_that_failed_to_write_is_written_on_the_retry(tmp_path, monkeypatch):
    w = World(tmp_path)
    oid = pending(w)
    w.add(T, 147.81)
    real = w.sched.activity.write
    with monkeypatch.context() as m:
        def write(category, event, *a, **k):
            if event == "limit_fill_skipped":
                raise OSError("disk")
            return real(category, event, *a, **k)
        m.setattr(w.sched.activity, "write", write)
        w.tick(T + M)
    w.tick(T + 2 * M)
    assert w.row(oid)["status"] == "pending_fill"
    assert w.log().count("limit_fill_skipped") == 1


def test_an_order_left_unread_does_not_fill_later_on_the_bar_that_filled_another(tmp_path, monkeypatch):
    w = World(tmp_path)
    first, second = pending(w), pending(w)
    w.add(T, 148.1)
    real = w.sched.protection.pending
    with monkeypatch.context() as m:
        m.setattr(w.sched.protection, "pending",
                  lambda row, *a, **k: broken() if row["id"] == second else real(row, *a, **k))
        w.tick(T + M)
    assert w.row(first)["status"] == "open"
    w.add(T + M, 148.4)
    w.tick(T + 2 * M)
    assert w.row(second)["status"] == "pending_fill"
    w.add(T + 2 * M, 148.1)
    w.tick(T + 3 * M)
    assert w.row(second)["status"] == "open"
