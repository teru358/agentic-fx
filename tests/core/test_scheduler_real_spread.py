"""指値の約定前は、tick の始めに取った気配の実 spread で見直す。"""
from dataclasses import replace
from datetime import timedelta

import pytest

from agentic_fx.core import market_hours
from agentic_fx.core.contracts import ConversionRate, Quote
from agentic_fx.core.fill_quotes import CONFIGURED_SPREAD_ONLY, PrefetchedQuotes
from agentic_fx.core.scheduler import Scheduler
from agentic_fx.store import orders
from tests.core.test_scheduler_fill_recheck import pending
from tests.core.test_scheduler_protection import M, T, World


class Live(World):
    """本番の組み立てと同じく、気配を lock の外で先に取る scheduler。"""

    def __init__(self, tmp_path, **kw):
        super().__init__(tmp_path, **kw)
        self.spread = 0.01
        self.broken = None
        self.fetched: list[str] = []
        self.rate_cycles = 0
        self.rate_age = timedelta(0)
        self.delay = timedelta(0)      # 予約の見直しから約定の検査までに進む時間
        self.mono = 0.0                # executor の単調時計
        self.executor.monotonic_fn = lambda: self.mono
        self.sched.fill_quotes = PrefetchedQuotes(
            read_conn=self.conn, fetch=self.fetch,
            deadline_factory=lambda: (lambda leg: None),
            clock=self.executor.clock,
            monotonic_fn=lambda: self.executor.monotonic_fn())
        cycle = self.executor.cycle_rate_fn

        def counted(now, **kw):
            self.rate_cycles += 1
            return cycle(now, **kw)

        self.executor.cycle_rate_fn = counted
        rate_fn = self.executor.rate_fn
        self.executor.rate_fn = lambda ccy, account, now, **kw: replace(
            rate_fn(ccy, account, now), leg_ts=(now - self.rate_age,))
        process = self.sched._process_pending

        def delayed(now):
            self.now += self.delay
            return process(now)

        self.sched._process_pending = delayed

    def quote_now(self):
        return Quote("USDJPY", 148.19, 148.21, self.now, "mt5",
                     observed_spread=self.spread)

    def fetch(self, pair, check):
        self.fetched.append(pair)
        if self.broken == "raise":
            raise RuntimeError("bridge down")
        quote = self.quote_now()
        changes = {
            "stale": {"ts": self.now - timedelta(minutes=21)},
            "future": {"ts": self.now + timedelta(minutes=3)},
            "naive": {"ts": self.now.replace(tzinfo=None)},
            "nan": {"bid": float("nan")},
            "inverted": {"bid": 148.30},
            "symbol": {"symbol": "EURUSD"},
            "observed": {"observed_spread": float("nan")},
        }
        return replace(quote, **changes.get(self.broken, {}))

    def tick(self, now):
        self.now = now
        self.sched.fill_quotes.prefetch()
        with self.lock:
            return self.sched.tick(now)

    def skips(self):
        return [line for line in self.log().splitlines() if "limit_fill_skipped" in line]


def touch(w, at):
    """指値ちょうどで約定する足。"""
    w.add(at, 148.25, low=148.15)


def test_a_wide_spread_skips_the_bar_and_a_narrower_one_fills_the_next(tmp_path):
    w = Live(tmp_path)
    oid = pending(w)
    w.spread = 0.10
    touch(w, T)
    w.tick(T + M)
    assert w.row(oid)["status"] == "pending_fill"
    assert w.mark(oid)["applied_through"] == T
    assert "rr 1.40 < 1.5 (spread 10.0pips measured)" in w.skips()[0]
    w.spread = 0.01
    touch(w, T + M)
    w.tick(T + 2 * M)
    assert w.row(oid)["status"] == "open"
    assert "(spread 1.0pips configured)" in w.log()


def test_the_per_trade_limit_uses_the_wider_spread(tmp_path):
    # 0.12 lot は 1.0 pips で 4,920、2.0 pips で 5,040 (上限 5,000)
    w = Live(tmp_path)
    oid = pending(w, quantity=0.12)
    for i, spread in enumerate((0.02, 0.021, 0.022)):
        w.spread = spread
        touch(w, T + i * M)
        w.tick(T + (i + 1) * M)
    assert w.row(oid)["status"] == "pending_fill"
    assert len(w.skips()) == 1                       # spread が変わっても 1 回
    assert "per trade risk exceeds limit (spread 2.0pips measured)" in w.skips()[0]
    w.spread = 0.01
    touch(w, T + 3 * M)
    w.tick(T + 4 * M)
    assert w.row(oid)["status"] == "open"


def exact_cap(w, quantity):
    """予約の合計がちょうど上限になる設定にする。"""
    total = (abs(148.2 - 147.8) + 0.01) * 100_000 * quantity
    risk = w.sched.settings.risk
    pct = total / 1_000_000 * 100
    while 1_000_000 * pct / 100 < total:
        pct += 1e-12
    w.sched.settings = w.sched.settings.model_copy(update={
        "risk": risk.model_copy(update={"max_total_risk_pct": pct})})
    assert 1_000_000 * pct / 100 - total < 1e-6


@pytest.mark.parametrize("spread,filled", [(None, True), (0.005, True), (0.01, True),
                                           (0.02, False)])
def test_a_reservation_at_the_exact_total_cap(tmp_path, spread, filled):
    w = Live(tmp_path)
    exact_cap(w, 0.1)
    oid = pending(w, quantity=0.1)
    w.spread = spread
    touch(w, T)
    w.tick(T + M)
    assert (w.row(oid)["status"] == "open") is filled
    if not filled:
        assert "total risk 4200 > cap 4100 (spread 2.0pips measured)" in w.skips()[0]


def test_a_better_fill_price_offsets_the_wider_spread(tmp_path):
    w = Live(tmp_path)
    exact_cap(w, 0.1)
    oid = pending(w, quantity=0.1)
    w.spread = 0.02
    w.add(T, 148.1)                  # 指値より有利に約定し、損切りまでが縮む
    w.tick(T + M)
    assert w.row(oid)["status"] == "open"
    assert w.row(oid)["avg_fill_price"] < 148.2


@pytest.mark.parametrize("broken", ["raise", "stale", "future", "naive", "nan", "inverted",
                                    "symbol", "observed", "aged", "not_prefetched"])
def test_no_usable_quote_means_no_fill_but_the_order_stays(tmp_path, broken):
    w = Live(tmp_path)
    oid = pending(w)
    w.broken = broken
    if broken == "aged":
        w.delay = timedelta(seconds=10.5)
    prefetch = w.sched.fill_quotes.prefetch
    if broken == "not_prefetched":
        w.sched.fill_quotes.prefetch = lambda **kw: None
    for i in range(3):
        touch(w, T + i * M)
        w.tick(T + (i + 1) * M)
    assert w.row(oid)["status"] == "pending_fill"
    assert w.mark(oid)["applied_through"] == T + 2 * M
    assert len(w.skips()) == 1 and "quote unavailable" in w.skips()[0]
    w.broken, w.delay = None, timedelta(0)
    w.sched.fill_quotes.prefetch = prefetch
    w.tick(T + 3 * M + timedelta(seconds=1))
    assert w.row(oid)["status"] == "pending_fill"    # 過ぎた足では約定しない
    touch(w, T + 4 * M)
    w.tick(T + 5 * M)
    assert w.row(oid)["status"] == "open"


def test_the_previous_tick_quote_is_not_reused(tmp_path):
    w = Live(tmp_path)
    oid = pending(w)
    w.sched.fill_quotes.prefetch()
    w.sched.fill_quotes.prefetch(skip_pairs={"USDJPY"})
    assert w.sched.fill_quotes.get("USDJPY") is None
    w.sched.fill_quotes.prefetch()
    w.sched.fill_quotes.prefetch(skip_all=True)
    assert w.sched.fill_quotes.get("USDJPY") is None
    assert w.row(oid)["status"] == "pending_fill"


def test_no_quote_is_requested_while_the_market_is_closed(tmp_path):
    w = Live(tmp_path)
    pending(w)
    w.now = T + timedelta(days=(5 - T.weekday()) % 7)      # 土曜
    assert not market_hours.is_market_open(w.now)
    w.sched.fill_quotes.prefetch()
    assert w.fetched == []


def test_an_unreadable_pending_list_clears_and_does_not_raise(tmp_path, monkeypatch):
    w = Live(tmp_path)
    pending(w)
    w.sched.fill_quotes.prefetch()

    def broken(*a, **k):
        raise RuntimeError("busy")

    monkeypatch.setattr(orders, "list_by_status", broken)
    w.sched.fill_quotes.prefetch()
    assert w.sched.fill_quotes.get("USDJPY") is None


def test_requests_are_one_per_waiting_pair_and_skip_failed_pairs(tmp_path):
    w = Live(tmp_path)
    w.sched.fill_quotes.prefetch()
    assert w.fetched == []
    pending(w)
    pending(w)
    w.sched.fill_quotes.prefetch()
    assert w.fetched == ["USDJPY"]
    w.sched.fill_quotes.prefetch(skip_pairs={"USDJPY"})
    assert w.fetched == ["USDJPY"]


def test_an_expired_budget_stops_the_remaining_pairs(tmp_path):
    w = Live(tmp_path)
    pending(w)
    orders.insert(w.conn, pair="EURUSD", direction="long", entry_type="limit",
                  horizon="day", status="pending_fill", now=w.now, quantity=0.01,
                  requested_price=1.1, stop_loss=1.09, take_profit=1.13)
    spent = []

    def factory():
        def check(leg):
            if w.fetched:
                spent.append(leg)
                raise RuntimeError("deadline exceeded")
        return check

    w.sched.fill_quotes._deadline_factory = factory
    w.sched.fill_quotes.prefetch()
    assert w.fetched == ["EURUSD"] and spent == ["quote:USDJPY"]


def test_an_order_past_its_expiry_is_cancelled_while_quotes_are_down(tmp_path):
    w = Live(tmp_path)
    risk = w.sched.settings.risk.model_copy(update={"max_positions": 5})
    w.sched.settings = w.sched.settings.model_copy(update={"risk": risk})
    w.broken = "raise"
    short = pending(w)
    w.conn.execute("UPDATE orders SET expires_at=? WHERE id=?",
                   ((T + 2 * M).isoformat(), short))
    other = pending(w)
    held = w.held()
    touch(w, T)
    w.add(T + M, 147.0)                               # 建玉の損切り
    w.tick(T + M)
    w.tick(T + 30 * M)
    assert w.row(short)["status"] == "expired"
    assert w.row(other)["status"] == "pending_fill"
    assert w.row(held)["close_reason"] == "sl"


def test_the_fill_check_asks_for_no_quote_or_rate_of_its_own(tmp_path):
    w = Live(tmp_path)
    oid = pending(w)
    w.spread = 0.02
    asked = []
    w.executor.quote_fn = lambda pair: asked.append(pair)
    touch(w, T)
    w.tick(T + M)
    assert w.row(oid)["status"] == "open"
    assert asked == [] and w.fetched == ["USDJPY"]
    # 時価評価と予約の見直しの 2 回だけで、約定の検査は持ち越した値を使う
    assert w.rate_cycles == 2


@pytest.mark.parametrize("age,delay", [
    (timedelta(minutes=21), timedelta(0)),                       # 脚が古い
    (timedelta(minutes=6), timedelta(0)),                        # 今との時刻差
    (timedelta(minutes=-3), timedelta(0)),                       # 脚が未来
])
def test_stale_carried_rates_skip_the_bar(tmp_path, age, delay):
    w = Live(tmp_path)
    w.rate_age, w.delay = age, delay
    oid = pending(w)
    touch(w, T)
    w.tick(T + M)
    assert w.row(oid)["status"] == "pending_fill"
    assert "reservation rates unavailable or stale" in w.skips()[0]


@pytest.mark.parametrize("seconds,filled", [(10, True), (10.5, False)])
def test_the_carried_totals_age_out(tmp_path, seconds, filled):
    w = Live(tmp_path)
    oid = pending(w)
    touch(w, T)
    # 気配はこの時点で取り直し、予約の見直しの値だけを古くする
    original = w.sched._process_pending

    def later(now):
        w.now += timedelta(seconds=seconds)
        w.sched.fill_quotes.prefetch()
        return original(now)

    w.sched._process_pending = later
    w.tick(T + M)
    assert (w.row(oid)["status"] == "open") is filled


def test_the_configured_mode_neither_asks_for_quotes_nor_measures(tmp_path):
    w = World(tmp_path)
    assert w.sched.fill_quotes is CONFIGURED_SPREAD_ONLY
    oid = pending(w)
    asked = []

    def quote(pair):
        asked.append(pair)
        raise RuntimeError("must not be asked")

    w.executor.quote_fn = quote
    touch(w, T)
    w.tick(T + M)
    assert w.row(oid)["status"] == "open"
    assert asked == []
    assert "spread" not in w.log()


@pytest.mark.parametrize("value", [None, object()])
def test_a_scheduler_cannot_be_built_without_naming_the_quote_source(tmp_path, value):
    w = World(tmp_path)
    kwargs = dict(
        conn=w.conn, executor=w.executor, settings=w.sched.settings,
        state_store=w.state, activity=w.sched.activity, dd_policy=w.sched.dd_policy,
        bars_fn=lambda p: None, on_trade_mission=lambda: None,
        on_news_cycle=None, on_econ_cycle=None)
    with pytest.raises(TypeError, match="fill_quotes"):
        Scheduler(**kwargs)
    with pytest.raises(TypeError, match="fill_quotes"):
        Scheduler(fill_quotes=value, **kwargs)


def test_history_quotes_carry_no_observation():
    from agentic_fx.backtest.replay import quote_from_bar
    from agentic_fx.core.contracts import Bar
    bar = Bar("USDJPY", "1m", T, 148.5, 148.5, 148.5, 148.5, 1.0)
    assert quote_from_bar(bar, 0.2).observed_spread is None


# (壁時計の進み, 単調時計の進み)。壁時計が戻った場合と、戻って経過が短く見える場合
CLOCK_FAULTS = [(-1.0, 0.0), (5.0, 20.0)]


def shift(w, wall, mono):
    w.now += timedelta(seconds=wall)
    w.mono += mono


@pytest.mark.parametrize("wall,mono", CLOCK_FAULTS)
def test_a_quote_is_not_used_after_the_clock_went_back(tmp_path, wall, mono):
    w = Live(tmp_path)
    oid = pending(w)
    touch(w, T)
    original = w.sched._process_pending

    def later(now):
        shift(w, wall, mono)
        return original(now)

    w.sched._process_pending = later
    w.tick(T + M)
    assert w.row(oid)["status"] == "pending_fill"
    assert "quote unavailable" in w.skips()[0]


@pytest.mark.parametrize("wall,mono", CLOCK_FAULTS)
def test_the_carried_totals_are_not_used_after_the_clock_went_back(tmp_path, wall, mono):
    w = Live(tmp_path)
    oid = pending(w)
    touch(w, T)
    original = w.sched._process_pending

    def later(now):
        shift(w, wall, mono)
        w.sched.fill_quotes.prefetch()           # 気配は取り直し、予約の値だけが古い
        return original(now)

    w.sched._process_pending = later
    w.tick(T + M)
    assert w.row(oid)["status"] == "pending_fill"
    assert "reservation rates unavailable or stale" in w.skips()[0]


@pytest.mark.parametrize("seconds,filled", [(10.0, True), (10.5, False)])
def test_the_monotonic_age_limit_of_a_quote(tmp_path, caplog, seconds, filled):
    w = Live(tmp_path)
    oid = pending(w)
    touch(w, T)
    original = w.sched._process_pending

    def later(now):
        w.mono += seconds
        return original(now)

    w.sched._process_pending = later
    w.tick(T + M)
    assert (w.row(oid)["status"] == "open") is filled
    assert ("past the age limit" in caplog.text) is not filled


def test_replay_fill_replaces_reserved_risk_with_the_bar_spread(tmp_path):
    w = World(tmp_path)
    exact_cap(w, .1)
    oid = pending(w, quantity=.1)
    w.add(T, 148.25, low=148.15)
    w.series[-1] = replace(w.series[-1], spread=.02)
    w.tick(T + M)
    assert w.row(oid)['status'] == 'pending_fill'
    assert 'total risk 4200 > cap 4100' in w.log()
    assert w.mark(oid)['applied_through'] == T
    w.add(T + M, 148.1)
    w.series[-1] = replace(w.series[-1], spread=.02)
    w.tick(T + 2 * M)
    assert w.row(oid)['status'] == 'open'


def test_protection_source_comes_from_primary_and_late_spread(tmp_path):
    w = World(tmp_path)
    settings = w.sched.settings.model_copy(update={
        'datafeed': w.sched.settings.datafeed.model_copy(update={'primary': 'mt5'})})
    w.sched = Scheduler(conn=w.conn, executor=w.executor, settings=settings,
                        state_store=w.state, activity=w.sched.activity,
                        dd_policy=w.executor.dd_policy, paper_dd_health=w.health,
                        bars_fn=w.latest, bars_from_fn=w.bars_from,
                        on_trade_mission=w._trade, on_news_cycle=None, on_econ_cycle=None,
                        fill_quotes=CONFIGURED_SPREAD_ONLY)
    oid = orders.insert(w.conn, pair='USDJPY', direction='short', entry_type='market',
                        horizon='swing', status='open', now=T, quantity=.01,
                        avg_fill_price=148.2, stop_loss=148.3, take_profit=147,
                        filled_at=T.isoformat())
    w.add(T, 148.2, high=148.25)
    w.series[-1] = replace(w.series[-1], spread=.10)
    w.tick(T + M)
    assert w.row(oid)['close_reason'] == 'sl'
    assert w.row(oid)['close_price'] == pytest.approx(148.3)
