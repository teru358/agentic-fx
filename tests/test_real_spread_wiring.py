"""本番の組み立て (`build_app`) で、指値の約定前の検査が実測を使う。"""
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from agentic_fx.config import load_settings
from agentic_fx.core.contracts import Bar, InstrumentSpec, Quote
from agentic_fx.core.fill_quotes import PrefetchedQuotes
from agentic_fx.datafeed.outage import EMPTY_REPORT, IngestTickReport
from agentic_fx.runners.fake_runner import FakeRunner
from agentic_fx.service import _scheduler_tick_once, build_app
from agentic_fx.store import intents, missions, orders
from agentic_fx.store.ohlcv import upsert_cache_bars
from tests.core_conn_guard import watch_core_conn
from tests.store.test_rag import FakeEmbedding
from tests.test_e2e_plugin_signal import NOW_TICK, _install_settings

M = timedelta(minutes=1)


class Clock:
    def __init__(self):
        self.value = NOW_TICK

    def now(self):
        return self.value


class Market:
    def __init__(self, clock):
        self.clock, self.down, self.observed = clock, False, 0.02
        self.calls: list[tuple[str, bool]] = []
        self.app = None

    def quote(self, pair):
        self.calls.append((pair, self.app.core_lock._is_owned()))
        if self.down:
            raise RuntimeError("bridge down")
        return Quote(pair, 148.19, 148.21, self.clock.now(), "mt5",
                     observed_spread=self.observed)


def build(tmp_path, clock, **kw):
    _install_settings(tmp_path)
    return build_app(
        tmp_path, settings=load_settings(Path(tmp_path) / "config" / "settings.yaml"),
        runner=FakeRunner([]), clock=clock, embedding_fn=FakeEmbedding(), **kw)


@pytest.fixture
def world(tmp_path):
    clock = Clock()
    market = Market(clock)
    app = build(tmp_path, clock, quote_fn=market.quote, bars_fn=lambda p: None,
                spec_fn=lambda p: InstrumentSpec(
                    p, 0.01, 0.01, 50.0, 0.01, 100_000, "USD", "JPY"))
    market.app = app
    app.outage.observe(clock.now(), EMPTY_REPORT)
    app.outage = None
    app.scheduler.on_improve_tick = None
    app.scheduler.on_news_cycle = lambda: None
    app.scheduler.on_econ_cycle = lambda: None
    app.scheduler.on_signal_maintenance = None
    app.scheduler.on_cache_maintenance = None
    # 稼働中の scheduler を表す
    app.scheduler._fills_open_since = clock.now() - 3 * M
    app.scheduler.state_fn = lambda: "ready"
    app.scheduler._trade_mission_due = lambda now: None
    app.ingest = Feed(app)
    yield app, market, clock
    app.close()


class Feed:
    """価格の取り込みの代わり。`bars` を cache へ書き、`failed` を報告する。"""

    def __init__(self, app):
        self.app, self.bars, self.failed = app, [], False
        self.failed_interval = None                    # 1 分足のほかに失敗させる足

    def prepare(self, now):
        key = ("USDJPY", "1m")
        report = IngestTickReport(
            attempted=frozenset({key}),
            succeeded=frozenset() if self.failed else frozenset({key}),
            failed=frozenset({(key, "down")}) if self.failed else frozenset(),
            deferred=frozenset(), empty=frozenset())
        if self.failed_interval:
            other = ("USDJPY", self.failed_interval)
            report = replace(report, attempted=report.attempted | {other},
                             failed=report.failed | {(other, "down")})
        return 0, report

    def commit(self, conn):
        upsert_cache_bars(conn, self.bars, source=self.app.scheduler._storage_source())
        self.bars = []


def bar(at, open_, low):
    return Bar("USDJPY", "1m", at, open_, open_, low, open_, 1.0)


def reserve(app, clock, quantity=0.01):
    """裁量の指値を予約する (判断の記録を持つ)。"""
    mid = missions.start(app.conn_core, "trade", "local", "m", clock.now() - 3 * M,
                         trigger="cron")
    iid = intents.insert(app.conn_core, mid, {}, clock.now() - 3 * M, action="open")
    return orders.insert(
        app.conn_core, intent_id=iid, pair="USDJPY", direction="long", entry_type="limit",
        horizon="day", status="pending_fill", now=clock.now() - 3 * M, quantity=quantity,
        requested_price=148.2, stop_loss=147.8, take_profit=149.0,
        expires_at=(clock.now() + timedelta(hours=4)).isoformat())


def reaching_bar(clock):
    """次の tick で確定済みになる、指値に届く足 (cache は確定の猶予を置いて読む)。"""
    return bar(clock.now() - M, 148.25, 148.15)


def step(app, clock, *bars):
    clock.value += M
    app.ingest.bars = list(bars)
    _scheduler_tick_once(app)


def status(app, oid):
    return orders.get(app.conn_core, oid)["status"]


def log(app):
    return "".join(p.read_text(encoding="utf-8")
                   for p in (app.root / "logs").glob("activity*"))


def test_the_production_scheduler_measures(world):
    app, market, clock = world
    assert isinstance(app.scheduler.fill_quotes, PrefetchedQuotes)
    assert app.scheduler.fill_quotes is app.fill_quotes
    oid = reserve(app, clock)
    market.observed = 0.10
    step(app, clock, reaching_bar(clock))
    assert status(app, oid) == "pending_fill"
    assert "spread 10.0pips measured" in log(app)
    market.observed = 0.02
    step(app, clock, reaching_bar(clock))
    assert status(app, oid) == "open"
    assert "(spread 2.0pips measured)" in log(app)


def test_the_prefetch_runs_outside_the_core_lock_once_per_pair(world):
    app, market, clock = world
    step(app, clock)
    market.calls.clear()
    with watch_core_conn(app) as outside_lock:
        app.fill_quotes.prefetch()
    assert outside_lock == [] and market.calls == []
    reserve(app, clock)
    reserve(app, clock)
    with watch_core_conn(app) as outside_lock:
        app.fill_quotes.prefetch()
    assert outside_lock == []
    assert market.calls == [("USDJPY", False)]


def test_the_fill_check_adds_no_request_under_the_lock(world):
    app, market, clock = world
    step(app, clock)
    oid = reserve(app, clock)
    market.calls.clear()
    step(app, clock)                                   # 届く足が無い tick
    baseline = [held for _pair, held in market.calls]
    market.calls.clear()
    step(app, clock, reaching_bar(clock))
    assert status(app, oid) == "open"
    assert [held for _pair, held in market.calls] == baseline
    assert baseline.count(False) == 1


def test_a_failure_of_another_interval_does_not_hold_the_fill(world):
    app, market, clock = world
    step(app, clock)
    oid = reserve(app, clock)
    app.ingest.failed_interval = "1h"
    step(app, clock, reaching_bar(clock))
    assert status(app, oid) == "open"


def test_one_tick_without_the_bridge(world):
    app, market, clock = world
    step(app, clock)
    oid = reserve(app, clock)
    held = orders.insert(
        app.conn_core, pair="USDJPY", direction="long", entry_type="market",
        horizon="swing", status="open", now=clock.now() - 3 * M, quantity=0.01,
        remaining_quantity=0.0, avg_fill_price=148.2, filled_quantity=0.01,
        stop_loss=148.0, take_profit=149.5,
        filled_at=(clock.now() - 3 * M).isoformat())
    upsert_cache_bars(app.conn_core, [bar(clock.now() - M, 148.25, 147.9)],
                      source=app.scheduler._storage_source())
    market.down = app.ingest.failed = True
    market.calls.clear()
    step(app, clock)
    assert status(app, held) == "closed"               # 保護は進む
    assert status(app, oid) == "pending_fill"
    assert not [c for c in market.calls if c[1] is False]   # 足の失敗した pair は取らない
    market.down = app.ingest.failed = False
    step(app, clock)                                   # 復旧した tick
    recovered = clock.now()
    step(app, clock)
    assert status(app, oid) == "pending_fill"
    step(app, clock, bar(recovered, 148.25, 148.15))   # 復旧した後に始まった足
    assert status(app, oid) == "open"


def test_the_default_assembly_passes_the_deadline_to_the_provider(tmp_path, monkeypatch):
    clock = Clock()
    app = build(tmp_path, clock)
    try:
        seen = []

        def get_quote(pair, *, deadline_check=None):
            seen.append(deadline_check)
            return Quote(pair, 148.19, 148.21, clock.now(), "mt5", observed_spread=None)

        monkeypatch.setattr(app.provider, "get_quote", get_quote)
        reserve(app, clock)
        app.fill_quotes.prefetch()
        assert len(seen) == 1
        now = [0.0]
        app.executor.monotonic_fn = lambda: now[0]
        app.fill_quotes.prefetch()
        # 期限は先取り全体の始めから測る
        now[0] = 10.5
        with pytest.raises(Exception, match="deadline exceeded"):
            seen[-1]("next source")
    finally:
        app.close()

