"""保護と約定を、注文ごとの水位から時刻の順に進める。停止・再起動・途中の失敗を挟んでも、
足の規則どおりの価格で 1 回だけ決済する。"""
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentic_fx.core import protection_reader, transitions
from agentic_fx.core.contracts import Bar, Origin, Quote, TradeIntent
from agentic_fx.core.paper_dd import DDPolicy
from agentic_fx.store import missions, order_protection, orders, snapshots

from tests.core.test_scheduler import SETTINGS, SPEC, Env

UTC = timezone.utc
M = timedelta(minutes=1)
T = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
D = datetime(2026, 12, 2, 21, 45, tzinfo=UTC)          # 日次決済の期限 (NY 16:45)
HALF = SETTINGS.risk.pair_rules["USDJPY"].assumed_spread_pips * SPEC.pip_size / 2


class World(Env):
    """範囲で足を読める scheduler。`series` に足した足が、確定した時刻から見える。"""

    def __init__(self, tmp_path, base=T, **kw):
        super().__init__(tmp_path, base=base, **kw)
        self.series: list[Bar] = []
        self.now = base
        self.executor.clock = SimpleNamespace(now=lambda: self.now)
        self.executor.broker._clock = self.executor.clock
        self.sched.protection._bars_from = self.bars_from
        self.sched.bars_fn = self.latest

    def bars_from(self, pair, start, now, limit):
        return [b for b in self.series if start <= b.ts and b.ts + M <= now][:limit]

    def latest(self, pair):
        done = [b for b in self.series if b.ts + M <= self.now]
        return done[-1] if done else None

    def add(self, start, *opens, low=None, high=None):
        for i, o in enumerate(opens):
            self.series.append(Bar("USDJPY", "1m", start + i * M, o, high or o, low or o, o, 1.0))

    def tick(self, now):
        self.now = now
        with self.lock:
            return self.sched.tick(now)

    def held(self, *, at=T, horizon="swing", sl=147.8, tp=149.0, entry_type="market"):
        return orders.insert(
            self.conn, pair="USDJPY", direction="long", entry_type=entry_type, horizon=horizon,
            status="open", now=at, quantity=0.1, avg_fill_price=148.2, stop_loss=sl,
            take_profit=tp, filled_at=at.isoformat())

    def row(self, oid):
        return orders.get(self.conn, oid)

    def mark(self, oid):
        return order_protection.get(self.conn, oid)

    def log(self):
        return (self.tmp_path / "a.log").read_text(encoding="utf-8")

    def llm_close(self, oid):
        intent = TradeIntent.from_llm_dict(
            {"action": "close", "order_id": oid, "reasoning": "t"}, origin=Origin.SCHEDULER)
        with self.lock:
            return self.executor.handle_intent(
                intent, missions.start(self.conn, "trade", "local", "m", self.now))


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def closed(row):
    return row["status"], row["close_reason"], row["close_price"]


# ---- 停止・再起動 ------------------------------------------------------------

def test_a_stop_touched_while_stopped_closes_at_the_price_of_that_bar(w):
    """5 時間止まっていた間に SL へ届いた建玉。復旧後の気配ではなく、届いた足の価格で決済する。"""
    oid = w.held(sl=147.8)
    w.add(T, 148.2, 148.2)
    w.tick(T + 2 * M)
    w.add(T + 2 * M, 148.0, low=147.7)
    w.add(T + 3 * M, *[148.3] * 300)
    w.tick(T + 303 * M)
    assert closed(w.row(oid)) == ("closed", "sl", pytest.approx(147.8))
    mark = w.mark(oid)
    assert (mark["applied_through"], mark["close_price_at"], mark["close_basis"]) \
        == (T + M, T + 2 * M, "bar")
    assert w.log().count("protection_close_late") == 1


def test_a_restarted_scheduler_continues_from_the_stored_mark(w, tmp_path):
    """同じ DB を新しい接続・executor・scheduler で開き直す。約定を許した時刻は引き継がない。"""
    oid = w.held()
    w.add(T, *[148.2] * 5)
    w.tick(T + 5 * M)
    assert w.mark(oid)["applied_through"] == T + 4 * M
    pending = w.place_limit()
    w.conn.close()
    again = World(tmp_path, base=T + 5 * M)
    again.sched._fills_open_since = None                # Env は稼働中を表すので、起動直後に戻す
    again.add(T, 147.0)                                 # 判定し終えた足は見直さない
    again.add(T + 5 * M, 148.1, 148.1)                  # 止まっていた間の足。指値には届く
    again.tick(T + 7 * M)
    assert again.row(oid)["status"] == "open"
    assert again.mark(oid)["applied_through"] == T + 6 * M
    assert again.row(pending)["status"] == "pending_fill"


def test_bars_beyond_the_limit_hold_new_risk_and_the_account_record(w, monkeypatch):
    monkeypatch.setattr(protection_reader, "BAR_LIMIT", 3)
    oid = w.held()
    w.add(T, *[148.2] * 4, 147.0)
    before = snapshots.latest(w.conn)
    w.tick(T + 5 * M)
    assert w.executor.account_hold_reason() == "protection_behind"
    assert w.row(oid)["status"] == "open" and snapshots.latest(w.conn) == before
    assert w.sched._fills_open_since is None
    w.tick(T + 5 * M + timedelta(seconds=30))
    assert w.row(oid)["status"] == "closed" and w.executor.account_hold_reason() is None
    assert snapshots.latest(w.conn)["equity"] == pytest.approx(
        1_000_000 + w.row(oid)["realized_pnl"])


def test_a_position_closed_by_an_old_bar_does_not_trip_the_drawdown_at_the_latest_price(
        tmp_path):
    """過去の足の TP で決済される建玉を、急落した最新の価格で評価して作動を記録しない。"""
    w = World(tmp_path, dd_policy=DDPolicy.RECORD_ONLY)
    oid = w.held(tp=149.0)
    w.conn.execute("UPDATE orders SET quantity=5")
    w.conn.commit()
    w.add(T, 149.2)
    w.add(T + M, 140.0)
    w.tick(T + 2 * M)
    assert w.row(oid)["close_reason"] == "tp"
    assert w.conn.execute("SELECT COUNT(*) FROM paper_dd_trips").fetchone()[0] == 0


def test_bars_that_arrived_are_judged_while_the_market_is_closed(w):
    friday = datetime(2026, 12, 4, 21, 59, tzinfo=UTC)
    oid = w.held(at=friday - M)
    w.add(friday - M, 148.2)
    w.add(friday, 147.0)
    w.tick(friday + 2 * M)
    assert w.row(oid)["close_reason"] == "sl"


def test_a_clock_that_went_back_still_judges_the_bars_it_can_tell_are_finished(w):
    w.tick(T + 5 * M)
    oid = w.held()
    w.add(T, 148.2, 147.9)
    w.add(T + 4 * M, 147.0)
    w.tick(T + 4 * M)                                   # 最新の口座記録より前
    assert w.row(oid)["status"] == "open"               # T + 4 の足は、この時計ではまだ途中
    assert w.mark(oid)["applied_through"] == T + M
    w.tick(T + 5 * M - timedelta(seconds=1))
    assert w.row(oid)["status"] == "open"
    w.tick(T + 6 * M)
    assert w.row(oid)["close_reason"] == "sl"


# ---- 途中の失敗 --------------------------------------------------------------

def test_a_failed_close_is_retried_from_the_same_bar(w):
    oid = w.held()
    w.add(T, 148.2, 147.5)
    real, attempts = w.executor.close_order, []

    def broken(row, price, **kw):
        attempts.append(price)
        raise RuntimeError("close unavailable")
    w.executor.close_order = broken
    w.sched.protection._offsets = lambda _bar: (0.0, 0.0)
    w.tick(T + 2 * M)
    assert attempts == [147.5]                       # 足の判定を経て決済まで届いた
    assert w.row(oid)["status"] == "open" and w.mark(oid) is None
    assert w.executor.protection_behind is True
    w.executor.close_order = real
    w.add(T + 2 * M, 148.5)
    w.tick(T + 3 * M)
    assert closed(w.row(oid)) == ("closed", "sl", 147.5)


def test_a_close_interrupted_after_it_began_is_finished_at_the_stored_price(w):
    oid = w.held()
    w.add(T, 147.5)

    class Crash(BaseException):
        pass

    def crash(*_a):
        raise Crash
    real, w.executor.broker.close = w.executor.broker.close, crash
    with pytest.raises(Crash):
        w.tick(T + M)
    assert w.row(oid)["status"] == "closing"
    w.executor.broker.close = real
    w.executor.close_sent.clear()                       # 落ちた process の記憶は残らない
    w.executor.quote_fn = None                          # 気配は使わない
    w.tick(T + 2 * M)
    assert closed(w.row(oid)) == ("closed", "sl", pytest.approx(147.5 - HALF))


def test_a_fill_whose_commit_failed_is_retried_from_the_same_bar(w, monkeypatch):
    oid = w.place_limit()
    w.tick(T)
    w.add(T, 148.1)
    real = order_protection.write

    def broken(conn, *a, **kw):
        raise sqlite3.OperationalError("disk I/O error")
    with monkeypatch.context() as m:
        m.setattr(transitions.order_protection, "write", broken)
        w.tick(T + M)
    assert w.row(oid)["status"] == "pending_fill" and w.mark(oid) is None
    assert order_protection.write is real and not w.conn.in_transaction
    w.tick(T + 2 * M)
    assert w.row(oid)["status"] == "open" and w.mark(oid)["fill_bar_time"] == T


def test_an_order_left_in_the_middle_of_a_fill_is_protected_again(w):
    oid = w.held(at=T)
    w.conn.execute("UPDATE orders SET status='protection_pending'")
    w.conn.commit()
    w.add(T, 147.0)
    w.tick(T + M)
    assert w.row(oid)["close_reason"] == "sl"
    assert "protection_pending_recovered" in w.log()


def test_an_order_left_in_the_middle_of_a_fill_is_protected_while_the_market_is_closed(w):
    friday = datetime(2026, 12, 4, 21, 59, tzinfo=UTC)
    oid = w.held(at=friday)
    other = w.held(at=friday)
    w.conn.execute("UPDATE orders SET status='protection_pending'")
    w.conn.commit()
    w.add(friday, 147.0)
    real = transitions.transition

    def flaky(conn, order_id, to, now, **kw):
        if order_id == oid and to.value == "open":
            raise sqlite3.OperationalError("locked")
        return real(conn, order_id, to, now, **kw)
    transitions.transition = flaky
    try:
        w.tick(friday + 2 * M)
    finally:
        transitions.transition = real
    assert w.row(other)["close_reason"] == "sl"         # 1 件の失敗で他を止めない
    assert w.row(oid)["status"] == "protection_pending" and w.executor.protection_behind
    w.tick(friday + 3 * M)
    assert w.row(oid)["close_reason"] == "sl"


# ---- 日次決済 ----------------------------------------------------------------

def test_the_stop_before_the_deadline_wins_over_the_day_close(w):
    oid = w.held(at=D - 10 * M, horizon="day")
    w.add(D - 10 * M, *[148.2] * 9, 147.0, 148.6)
    w.tick(D + 2 * M)
    assert w.row(oid)["close_reason"] == "sl"


def test_the_quote_is_used_only_after_the_wait_and_is_recorded_as_such(w):
    quote_at = [D - M]
    w.executor.quote_fn = lambda p: Quote(p, 148.49, 148.51, quote_at[0], "t", observed_spread=None)
    oid = w.held(at=D - 2 * M, horizon="day")
    w.add(D - 2 * M, 148.2, 148.2)
    w.tick(D + 3 * M - timedelta(seconds=1))
    assert w.row(oid)["status"] == "open"
    w.tick(D + 3 * M)                                   # 期限より前の気配では決済しない
    assert w.row(oid)["status"] == "open" and "day_close_deferred" in w.log()
    quote_at[0] = D + 2 * M
    w.tick(D + 4 * M)
    assert closed(w.row(oid)) == ("closed", "day_rollover", 148.49)
    mark = w.mark(oid)
    assert (mark["close_basis"], mark["deadline_at"], mark["close_price_at"]) \
        == ("live_quote", D, D + 2 * M)                 # 価格の時刻は気配の時刻


def test_the_quote_is_not_used_while_older_bars_are_left(w, monkeypatch):
    monkeypatch.setattr(protection_reader, "BAR_LIMIT", 3)
    oid = w.held(at=D - 5 * M, horizon="day")
    w.add(D - 5 * M, *[148.2] * 4, 147.0)
    w.tick(D + 4 * M)
    assert w.row(oid)["status"] == "open"
    w.tick(D + 5 * M)
    assert w.row(oid)["close_reason"] == "sl"


def test_without_bars_and_quotes_the_position_waits_for_the_next_bar(w):
    def down(_pair):
        raise RuntimeError("quote down")
    w.executor.quote_fn = down
    oid = w.held(at=D - 2 * M, horizon="day")
    w.add(D - 2 * M, 148.2, 148.2)
    for minute in (3, 4, 4.5):
        w.tick(D + minute * M)
    assert w.row(oid)["status"] == "open" and w.log().count("day_close_deferred") == 1
    w.add(D + 66 * M, 148.7)
    w.tick(D + 67 * M)
    assert closed(w.row(oid)) == ("closed", "day_rollover", pytest.approx(148.7 - HALF))
    assert w.mark(oid)["close_basis"] == "late_bar" and w.mark(oid)["missing_bars"] > 0


# ---- 指値 --------------------------------------------------------------------

def test_bars_from_the_time_fills_were_held_never_fill_later(tmp_path):
    state = ["ready"]
    w = World(tmp_path, state_fn=lambda: state[0])
    oid = w.place_limit()
    w.tick(T)
    state[0] = "degraded"
    w.tick(T + M)
    w.add(T + M, 148.1, 148.1)                          # 止めている間に指値へ届いた
    state[0] = "ready"
    w.tick(T + 3 * M)
    assert w.row(oid)["status"] == "pending_fill"
    assert w.mark(oid)["applied_through"] == T + 2 * M
    w.add(T + 3 * M, 148.1)
    w.tick(T + 4 * M)
    assert w.row(oid)["status"] == "open"


def test_a_bar_from_before_the_weekend_does_not_fill_on_sunday(tmp_path):
    friday = datetime(2026, 12, 4, 21, 58, tzinfo=UTC)
    w = World(tmp_path, base=friday)
    oid = w.place_limit(hours=4)
    w.tick(friday)
    w.add(friday + M, 148.1)                            # 金曜の最後の足。閉場の後に届いた
    w.tick(friday + 3 * M)
    sunday = datetime(2026, 12, 6, 22, 0, tzinfo=UTC)
    w.tick(sunday)
    assert w.row(oid)["status"] != "open"


def test_the_last_bar_before_the_expiry_fills_even_when_it_arrives_after(w):
    oid = w.place_limit(hours=1)
    w.tick(T)
    w.add(T, *[148.4] * 59)
    w.tick(T + 59 * M)
    w.tick(T + 61 * M)                                  # 期限は過ぎたが最後の足が未着
    assert w.row(oid)["status"] == "pending_fill"
    w.add(T + 59 * M, 148.1)
    w.tick(T + 62 * M)
    assert w.row(oid)["status"] == "open"


@pytest.mark.parametrize("bars, minute, status", [
    (60, 61, "expired"),                                # 期限までの足がそろった
    (59, 63, "pending_fill"), (59, 64, "expired")])     # 足りなければ 3 分だけ待つ
def test_an_overdue_limit_expires_when_covered_or_after_the_wait(w, bars, minute, status):
    oid = w.place_limit(hours=1)
    w.tick(T)
    w.add(T, *[148.4] * bars)
    w.tick(T + minute * M)
    assert w.row(oid)["status"] == status


def test_bars_already_there_are_all_judged_before_an_overdue_limit_expires(w, monkeypatch):
    monkeypatch.setattr(protection_reader, "BAR_LIMIT", 3)
    oid = w.place_limit(hours=1)
    w.tick(T)
    w.add(T, 148.4, 148.4, 148.4, 148.1)
    w.tick(T + 70 * M)
    assert w.row(oid)["status"] == "pending_fill"
    w.tick(T + 71 * M)
    assert w.row(oid)["status"] == "expired"
    assert "fill bar too old" in w.log()


def test_a_tick_skipped_by_an_unsettled_transaction_ends_the_period_in_which_fills_were_allowed(
        w, monkeypatch):
    oid = w.place_limit()
    w.tick(T)
    with monkeypatch.context() as m:
        m.setattr(w.sched, "settle_residual", lambda now: False)
        w.tick(T + M)
    w.add(T + M, 148.1)
    w.tick(T + 2 * M)
    assert w.row(oid)["status"] == "pending_fill"
    w.add(T + 2 * M, 148.1)
    w.tick(T + 3 * M)
    assert w.row(oid)["status"] == "open"


def test_a_tick_skipped_by_the_clock_ends_the_period_in_which_fills_were_allowed(w):
    oid = w.place_limit()
    w.tick(T + M)
    w.tick(T)                                           # 時計が戻り、tick を見送る
    w.add(T + 2 * M, 148.1)
    w.tick(T + 3 * M)
    assert w.row(oid)["status"] == "pending_fill"
    w.add(T + 3 * M, 148.1)
    w.tick(T + 4 * M)
    assert w.row(oid)["status"] == "open"


def test_a_day_limit_filled_by_the_last_bar_of_the_day_closes_the_same_day(w):
    """日境界 (22:00) で終わる足で約定し、処理が境界の後でも、期限は翌日にならない。"""
    last = D + 4 * M
    w.sched._fills_open_since = last
    oid = orders.insert(
        w.conn, pair="USDJPY", direction="long", entry_type="limit", horizon="day",
        status="pending_fill", now=last, quantity=0.1, requested_price=148.2, stop_loss=147.8,
        take_profit=149.0, expires_at=(last + timedelta(hours=4)).isoformat())
    w.add(last, 148.1)
    w.tick(last + M + timedelta(seconds=30))
    assert w.row(oid)["status"] == "open"
    w.add(last + M, 148.3)
    w.tick(last + 2 * M + timedelta(seconds=30))
    assert closed(w.row(oid)) == ("closed", "day_rollover", pytest.approx(148.3 - HALF))


def test_limits_are_kept_while_the_protection_catches_up_with_an_old_account_record(
        w, monkeypatch):
    w.tick(T)
    pending = w.place_limit()
    w.held(at=T)
    monkeypatch.setattr(protection_reader, "BAR_LIMIT", 3)
    w.add(T, *[148.4] * 60)
    w.tick(T + 60 * M)                                  # 口座の記録は 60 分前のまま
    assert w.executor.account_hold_reason() == "protection_behind"
    assert w.row(pending)["status"] == "pending_fill"


def test_a_fill_whose_protection_failed_stops_the_other_fills_of_the_tick(w, monkeypatch):
    first, second = w.place_limit(), w.place_limit()
    w.tick(T)
    w.add(T, 148.1)
    real = w.sched.protection.held

    def broken(row, now):
        raise RuntimeError("bars unreadable")
    monkeypatch.setattr(w.sched.protection, "held", broken)
    w.tick(T + M)
    assert w.row(first)["status"] == "open" and w.row(second)["status"] == "pending_fill"
    assert real is not broken and w.executor.account_hold_reason() == "protection_behind"


# ---- 裁量の決済 --------------------------------------------------------------

def test_a_discretionary_close_is_refused_when_a_rule_close_is_already_due(w):
    oid = w.held()
    w.tick(T)
    w.add(T, 147.0)
    w.now = T + M
    out = w.llm_close(oid)
    assert out["result"] == "rejected" and "protection_due" in out["reasons"][0]
    assert w.row(oid)["status"] == "open" and w.mark(oid) is None
    w.tick(T + M)
    assert w.row(oid)["close_reason"] == "sl"


@pytest.mark.parametrize("how", ["too_many", "unreadable"])
def test_a_discretionary_close_is_refused_while_the_bars_cannot_be_checked(w, monkeypatch, how):
    oid = w.held()
    w.add(T, *[148.2] * 5)
    w.now = T + 5 * M
    if how == "too_many":
        monkeypatch.setattr(protection_reader, "BAR_LIMIT", 3)
    else:
        w.sched.protection._bars_from = None
    out = w.llm_close(oid)
    assert out["result"] == "rejected" and "protection_unknown" in out["reasons"][0]
    assert w.row(oid)["status"] == "open"


def test_a_discretionary_close_passes_when_nothing_is_due_or_while_waiting_for_the_deadline_bar(w):
    w.executor.quote_fn = lambda p: Quote(p, 148.4, 148.5, D, "t", observed_spread=None)
    oid = w.held(at=D - 2 * M, horizon="day")
    w.add(D - 2 * M, 148.2, 148.2)
    w.now = D + M
    assert w.llm_close(oid)["result"] == "closed"
    assert closed(w.row(oid)) == ("closed", "llm_close", 148.4)


@pytest.mark.parametrize("how", ["snapshot", "direct", "snapshot_without_time"])
def test_discretionary_close_interrupted_in_closing_retries_the_stored_price(w, how):
    from dataclasses import replace
    oid = w.held()
    w.now = T + M
    snapshot = w.executor.gather_close_snapshot(w.row(oid))
    if how == "snapshot_without_time":
        snapshot = replace(snapshot, captured_at=None)
    w.now = T + 2 * M

    class Crash(BaseException):
        pass

    def crash(*_a):
        raise Crash

    real = w.executor.broker.close
    w.executor.broker.close = crash
    with pytest.raises(Crash):
        if how == "direct":
            w.executor.close_order(w.row(oid), 148.49, "kill_switch")
        else:
            w.executor.close_order_from_snapshot(w.row(oid), snapshot, "llm_close")
    mark = w.mark(oid)
    assert mark is not None
    assert (mark["close_price"], mark["close_price_at"], mark["close_basis"]) == (
        148.49, T + M if how == "snapshot" else T + 2 * M, None)
    w.executor.broker.close = real
    w.executor.close_sent.clear()                       # 落ちた process の記憶は残らない
    w.executor.quote_fn = lambda p: Quote(p, 145, 146, T + 3 * M, "t", observed_spread=None)
    w.tick(T + 3 * M)
    assert closed(w.row(oid)) == ("closed", "kill_switch" if how == "direct" else "llm_close", 148.49)
