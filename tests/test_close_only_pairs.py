"""建玉のある通貨を `pairs` から外して起動しても、保護は続き、新しい注文は拒む。

価格の取得は `sources` の口だけを差し替え、`Ingest` と停止の判定は本物を通す。"""
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

from agentic_fx.config import load_settings_text
from agentic_fx.core.contracts import (
    NON_TERMINAL_STATUSES, Action, Bar, Origin, Quote, TradeIntent,
)
from agentic_fx.core.executor import (
    EXPOSURE_NOT_TRADABLE_REASON, NOT_TRADABLE_REASON,
)
from agentic_fx.datafeed import sources
from agentic_fx.runners.fake_runner import FakeRunner
from agentic_fx.service import _scheduler_tick_once, build_app, build_splash
from agentic_fx.store import missions, orders
from agentic_fx.store.db import connect
from tests.store.test_rag import FakeEmbedding
from tests.test_e2e_plugin_signal import NOW_TICK, _install_settings

M = timedelta(minutes=1)
PRICE = {"EURUSD": 1.1000, "USDJPY": 148.20}
SPREAD = {"EURUSD": 0.0002, "USDJPY": 0.02}


class Clock:
    def __init__(self):
        self.value = NOW_TICK

    def now(self):
        return self.value


class Market:
    """平らな価格を返す価格源。`touch` の足だけ安値を下げる。"""

    def __init__(self, clock):
        self.clock, self.touch, self.calls = clock, {}, []

    def bars(self, leaf, pair, interval, start, end):
        self.calls.append((leaf, pair, interval))
        width = timedelta(minutes=sources.INTERVAL_MIN[interval])
        price, out = PRICE[pair], []
        at = end.replace(second=0, microsecond=0)
        at -= timedelta(minutes=(at.hour * 60 + at.minute) % sources.INTERVAL_MIN[interval])
        for _ in range(30):
            at -= width
            low = self.touch.get((pair, interval, at), price)
            if start <= at:
                out.append(Bar(pair, interval, at, price, price, low, price, 1.0))
        return out[::-1]

    def install(self, monkeypatch):
        monkeypatch.setattr(
            sources, "mt5_bars_range", lambda url, pair, interval, start, end, timeout=30:
            self.bars("mt5", pair, interval, start, end))
        monkeypatch.setattr(
            sources, "mt5_raw_bars_range",
            lambda url, symbol, interval, start, end, timeout=30:
            self.bars("mt5_raw", symbol.value, interval, start, end))
        monkeypatch.setattr(
            sources, "yf_bars", lambda pair, interval, days, timeout=10:
            self.bars("yfinance", pair, interval,
                      self.clock.now() - timedelta(days=days), self.clock.now()))
        monkeypatch.setattr(sources, "mt5_quote", lambda url, pair: Quote(
            pair, PRICE[pair] - SPREAD[pair] / 2, PRICE[pair] + SPREAD[pair] / 2,
            self.clock.now(), "mt5", observed_spread=SPREAD[pair]))
        monkeypatch.setattr(sources, "yf_quote", lambda pair: Quote(
            pair, PRICE[pair], PRICE[pair], self.clock.now(), "yfinance",
            observed_spread=None))


class World:
    def __init__(self, tmp_path, monkeypatch, primary):
        self.root, self.primary, self.clock = Path(tmp_path), primary, Clock()
        self.market = Market(self.clock)
        self.market.install(monkeypatch)
        _install_settings(self.root)
        self.app = None

    def settings(self, *, rule=True, watch=()):
        raw = yaml.safe_load((self.root / "config" / "settings.yaml").read_text("utf-8"))
        raw["pairs"] = ["USDJPY"]
        feed = raw["datafeed"]
        for name in ("mt5", "yfinance"):
            feed[name]["enabled"] = name == self.primary
        feed["primary"], feed["watch_symbols"] = self.primary, list(watch)
        rules = raw["risk"]["pair_rules"]
        rules["EURUSD"] = {"sl_distance_min_pips": 5, "sl_distance_max_pips": 200,
                           "assumed_spread_pips": 1.0}
        if not rule:
            del rules["EURUSD"]
        return load_settings_text(yaml.safe_dump(raw))

    def order(self, status="open", *, pair="EURUSD", entry_type="market", **over):
        """起動の前からある注文。"""
        conn = connect(self.root / "data" / "agentic.db")
        at = self.clock.now() - 10 * M
        price = PRICE[pair]
        values = dict(quantity=0.01, requested_price=price, stop_loss=price * 0.995,
                      take_profit=price * 1.01)
        if status == "open":
            values.update(avg_fill_price=price, filled_quantity=0.01, remaining_quantity=0.0,
                          filled_at=at.isoformat())
        values.update(over)
        try:
            return orders.insert(conn, pair=pair, direction="long", entry_type=entry_type,
                                 horizon="swing", status=status, now=at, **values)
        finally:
            conn.close()

    def start(self, **settings):
        app = self.app = build_app(
            self.root, settings=self.settings(**settings), runner=FakeRunner([]),
            clock=self.clock, embedding_fn=FakeEmbedding())
        s = app.scheduler
        s.on_improve_tick = s.on_news_cycle = s.on_econ_cycle = None
        s.on_signal_maintenance = s.on_cache_maintenance = None
        s._trade_mission_due = lambda now: None
        return app

    def step(self):
        self.clock.value += M
        _scheduler_tick_once(self.app)

    def touch(self, pair, low):
        """次の tick で確定済みになる足に安値を付ける。"""
        self.market.touch[(pair, "1m", self.clock.now() - M)] = low

    def row(self, oid):
        return orders.get(self.app.conn_core, oid)

    def open_intent(self, pair):
        price = PRICE[pair]
        intent = TradeIntent.from_llm_dict(
            {"action": "open", "pair": pair, "direction": "long", "entry_type": "market",
             "horizon": "swing", "limit_price": None, "expires_in": None,
             "stop_loss": price * 0.997, "take_profit": price * 1.01, "reasoning": "t"},
            origin=Origin.SCHEDULER, ref_price=price)
        assert intent.action is Action.OPEN
        mid = missions.start(self.app.conn_core, "trade", "local", "m", self.clock.now())
        with self.app.core_lock:
            return self.app.executor.handle_intent(intent, mid)

    def log(self):
        return "".join(p.read_text("utf-8") for p in (self.root / "logs").glob("activity*"))


@pytest.fixture(params=["mt5", "yfinance"])
def world(tmp_path, monkeypatch, request):
    w = World(tmp_path, monkeypatch, request.param)
    yield w
    if w.app is not None:
        w.app.close()


@pytest.fixture
def mt5(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, "mt5")
    yield w
    if w.app is not None:
        w.app.close()


@pytest.mark.parametrize("rule", [True, False])
def test_a_position_outside_pairs_is_fetched_and_closed_at_its_stop(world, rule):
    oid = world.order()
    app = world.start(rule=rule)

    assert ("EURUSD", "1m") in app.ingest.keys
    assert ("EURUSD", "1m") in app.outage.hard_keys
    assert ("EURUSD", "1h") not in app.ingest.keys    # 判断足は求めない
    world.step()
    assert (world.primary, "EURUSD", "1m") in world.market.calls
    assert world.row(oid)["status"] == "open"
    # 時価評価も建玉を含めて成り立つ
    assert app.conn_core.execute("SELECT COUNT(*) FROM account_snapshots").fetchone()[0] > 0

    world.touch("EURUSD", 1.0900)
    world.step()
    row = world.row(oid)
    assert (row["status"], row["close_reason"]) == ("closed", "sl")
    # 終わっても、次の起動までは外さない
    assert ("EURUSD", "1m") in app.ingest.keys


@pytest.mark.parametrize("rule", [True, False])
def test_new_orders_stay_limited_to_pairs(world, rule):
    world.order()
    app = world.start(rule=rule)
    world.step()

    assert app.settings.pairs == ["USDJPY"]
    assert world.open_intent("EURUSD")["reasons"] == [NOT_TRADABLE_REASON]
    # 決済だけの通貨に建玉がある間は、ほかの通貨も断る
    assert world.open_intent("USDJPY")["reasons"] == [EXPOSURE_NOT_TRADABLE_REASON]
    # 判断の起動の根拠になる足にも入れない
    assert {p for p, _ in app.scheduler._latest_cron_watermarks(world.clock.now())} <= {"USDJPY"}


@pytest.mark.parametrize("status", NON_TERMINAL_STATUSES)
def test_every_unfinished_order_keeps_its_pair(mt5, status):
    from agentic_fx.core import close_only
    mt5.order(status)
    conn = connect(mt5.root / "data" / "agentic.db")
    try:
        assert close_only.close_only_pairs(conn, mt5.settings()) == ("EURUSD",)
    finally:
        conn.close()


@pytest.mark.parametrize("status", ["closed", "cancelled", "rejected", "expired"])
def test_finished_orders_and_configured_pairs_add_nothing(mt5, status):
    mt5.order(status)
    mt5.order("open", pair="USDJPY")
    app = mt5.start()
    assert {pair for pair, _ in app.ingest.keys} == {"USDJPY"}
    assert "close_only" not in mt5.log() and "決済だけの通貨" not in build_splash(app)


def test_the_pair_is_announced(mt5):
    mt5.order()
    app = mt5.start()
    assert "close_only_pairs_added" in mt5.log()
    assert "決済だけの通貨: EURUSD" in build_splash(app)
    assert "close_only_rule_missing" not in mt5.log()
    assert "close_only_protection_unverified" not in mt5.log()


def test_a_same_named_watch_symbol_does_not_replace_the_protected_price(mt5):
    mt5.order()
    app = mt5.start(watch=("EURUSD",))
    mt5.step()
    assert ("mt5", "EURUSD", "1m") in mt5.market.calls
    assert not [c for c in mt5.market.calls if c[0] == "mt5_raw"]
    app.provider.get_bars("EURUSD", "1m", 1)
    assert not [c for c in mt5.market.calls if c[0] == "mt5_raw"]


def test_a_strategy_reference_to_the_pair_stays_soft_beside_the_protected_bars(mt5):
    from types import SimpleNamespace

    from agentic_fx.datafeed.ingest import Ingest
    from agentic_fx.plugin.loader import IndicatorRef
    strategy = SimpleNamespace(
        name="s", kind="strategy", timeframe="1h", pairs=("USDJPY", "EURUSD"), max_bars=50,
        indicators=(IndicatorRef("e", "ema", {}, None, symbol="EURUSD", timeframe="1h"),))
    ingest = Ingest(mt5.settings(watch=("EURUSD",)), [strategy], close_only_pairs=("EURUSD",))
    assert ingest.registry.hard_keys() >= {("EURUSD", "1m"), ("USDJPY", "1m")}
    assert ("EURUSD", "1h") not in ingest.registry.hard_keys()
    # 決済だけの通貨では戦略を評価しない
    assert {r.reason for r in ingest.registry.requirements_for("EURUSD", "1h")} == {"reference"}


# ---- 未約定の指値 ----------------------------------------------------------

def limits(world, *, other=True):
    keep = {"entry_type": "limit",
            "expires_at": (world.clock.now() + timedelta(hours=4)).isoformat()}
    return (world.order("pending_fill", **keep),
            world.order("pending_fill", pair="USDJPY", requested_price=147.0,
                        stop_loss=146.5, take_profit=149.0, **keep) if other else None)


def test_limits_of_the_pair_are_cancelled_at_startup_and_others_stay(world):
    gone, kept = limits(world)
    world.start()
    assert (world.row(gone)["status"], world.row(gone)["close_reason"]) == (
        "cancelled", "close_only_pair")
    assert world.row(kept)["status"] == "pending_fill"
    assert "close_only_cancel_pending" in world.log()


@pytest.mark.parametrize("held", [True, False])
def test_a_limit_that_could_not_be_cancelled_never_fills_and_is_retried(
        mt5, monkeypatch, held):
    """建玉もあって足を取り続ける通貨でも、指値だけで足を取らない通貨でも約定しない。"""
    oid, _ = limits(mt5, other=not held)    # 建玉と合わせて件数の上限を超えない
    if held:
        mt5.order()
    from agentic_fx.core.executor import Executor
    real = Executor.cancel_order

    def broken(self, row, reason, **kw):
        raise RuntimeError("disk")
    monkeypatch.setattr(Executor, "cancel_order", broken)
    app = mt5.start()
    app.scheduler.state_fn = lambda: "ready"
    app.scheduler.strategy_standing = None    # 出所の検査ではなく、通貨だけで止まることを見る
    for _ in range(4):
        mt5.touch("EURUSD", 1.0990)
        mt5.step()
    assert app.scheduler._fills_open_since is not None    # 約定そのものは許している
    assert mt5.row(oid)["status"] == "pending_fill"
    assert (("EURUSD", "1m") in app.ingest.keys) is held
    if held:
        assert "close-only pair" in mt5.log()

    monkeypatch.setattr(Executor, "cancel_order", real)
    mt5.step()
    assert mt5.row(oid)["status"] == "cancelled"


@pytest.mark.parametrize("status", NON_TERMINAL_STATUSES)
def test_only_a_pair_with_nothing_but_unfilled_limits_is_not_priced(mt5, status):
    mt5.order(status)
    app = mt5.start()
    priced = status != "pending_fill"
    assert app.scheduler.close_only_pairs == {"EURUSD"}
    assert (("EURUSD", "1m") in app.ingest.keys) is priced
    assert (("EURUSD", "1m") in app.outage.hard_keys) is priced
    assert ("EURUSD" in app.provider._price_pairs) is priced


def test_a_pair_with_both_a_position_and_a_limit_stays_priced(mt5):
    gone, _ = limits(mt5)
    held = mt5.order()
    app = mt5.start()
    assert ("EURUSD", "1m") in app.outage.hard_keys
    assert mt5.row(gone)["status"] == "cancelled"
    mt5.step()
    mt5.touch("EURUSD", 1.0900)
    mt5.step()
    assert mt5.row(held)["close_reason"] == "sl"


@pytest.mark.parametrize("pair", ["EURUSD", "AUDXXX"])
def test_an_unobtainable_pair_with_only_limits_does_not_stop_the_others(
        world, monkeypatch, pair):
    with monkeypatch.context() as mp:
        mp.setitem(PRICE, pair, 9.0)
        gone = world.order("pending_fill", pair=pair, entry_type="limit")
    monkeypatch.delitem(PRICE, pair, raising=False)    # 取得は必ず失敗する
    app = world.start(rule=False)
    for _ in range(4):
        world.step()
    assert world.row(gone)["status"] == "cancelled"
    assert app.outage.state == "ready"
    assert not [call for call in world.market.calls if call[1] == pair]


def test_the_notice_tells_a_priced_pair_from_one_whose_limits_are_only_cancelled(mt5):
    limits(mt5)
    app = mt5.start(rule=False)
    splash = build_splash(app)
    assert "指値を取り消すだけの通貨: EURUSD" in splash
    assert "決済だけの通貨: " not in splash and "保護は未確認" not in splash
    assert "close_only_limits_only" in mt5.log()
    assert "close_only_pairs_added" not in mt5.log()
    assert "close_only_protection_unverified" not in mt5.log()


@pytest.mark.parametrize("rule", [True, False])
def test_a_limit_left_uncancelled_is_still_counted_without_errors(mt5, monkeypatch, rule):
    """足を取らない通貨の指値が残っても、総リスクと換算は成り立ち、例外で止まらない。"""
    from agentic_fx.core.executor import Executor, open_risk_and_notional
    limits(mt5)
    record_spread(mt5, 3.0, mt5.clock.now() - timedelta(days=1))

    def broken(self, row, reason, **kw):
        raise RuntimeError("disk")
    monkeypatch.setattr(Executor, "cancel_order", broken)
    app = mt5.start(rule=rule)
    app.scheduler.strategy_standing = None
    for _ in range(3):
        mt5.step()
    ex = app.executor
    risk, notional, count = open_risk_and_notional(
        ex.conn, ex.spec_fn, ex.settings.risk, ex.cycle_rate_fn(mt5.clock.now()),
        ex.last_spread_fn)
    assert (count, risk > 0, notional > 0) == (2, True, True)
    assert app.scheduler._reservation.total_risk == pytest.approx(risk)
    log = mt5.log()
    assert "maintain_reservations_error" not in log and "mark_to_market_error" not in log
    assert app.outage.state == "ready"
    assert mt5.open_intent("USDJPY")["reasons"] == [EXPOSURE_NOT_TRADABLE_REASON]


# ---- spread ----------------------------------------------------------------

def record_spread(world, pips, event_at: datetime, source="quote", pair="EURUSD"):
    conn = connect(world.root / "data" / "agentic.db")
    try:
        text = event_at.isoformat()
        eid = conn.execute(
            "INSERT INTO econ_events (ts, country, name) VALUES (?,?,?)",
            (text, "US", "CPI")).lastrowid
        conn.execute(
            "INSERT INTO ohlcv_slice_sets (event_id,pair,range_start,range_end,expected_rows,"
            "state,created_at,rule_version,spread_pips,spread_source) "
            "VALUES (?,?,?,?,1,'awaiting',?,1,?,?)",
            (eid, pair, text, (event_at + M).isoformat(), text, pips, source))
        conn.commit()
    finally:
        conn.close()


def test_the_configured_spread_is_used_while_it_remains(mt5):
    mt5.order()
    record_spread(mt5, 3.0, mt5.clock.now() - timedelta(days=1))
    app = mt5.start()
    assert app.scheduler._spread_for("EURUSD") == pytest.approx(0.0001)


def test_without_a_rule_the_last_received_spread_is_used_and_warned(mt5):
    mt5.order()
    now = mt5.clock.now()
    record_spread(mt5, 9.0, now - timedelta(days=3))
    record_spread(mt5, 3.0, now - timedelta(days=2))
    record_spread(mt5, 7.0, now - timedelta(days=1), source="assumed")
    app = mt5.start(rule=False)

    assert app.scheduler._spread_for("EURUSD") == pytest.approx(0.0003)
    assert "close_only_rule_missing" in mt5.log()
    assert "設定の値が無い" in build_splash(app)
    assert "記録に残っている最後の実際の spread" in build_splash(app)

    # 稼働中に受け取った気配で更新する
    app.executor.quote_fn("EURUSD")
    assert app.scheduler._spread_for("EURUSD") == pytest.approx(0.0002)


def test_the_last_spread_counts_in_the_existing_risk(mt5):
    from agentic_fx.core.contracts import ConversionRate
    from agentic_fx.core.executor import ExecutionSnapshot, open_risk_and_notional
    from agentic_fx.core.executor import open_risk_and_notional_from_snapshot
    mt5.order()
    record_spread(mt5, 3.0, mt5.clock.now() - timedelta(days=1))
    app = mt5.start(rule=False)
    ex, now = app.executor, mt5.clock.now()

    def rate(ccy):
        return ConversionRate(150.0, ccy, "JPY", (now,))
    base = open_risk_and_notional(ex.conn, ex.spec_fn, ex.settings.risk, rate)[0]
    got = open_risk_and_notional(
        ex.conn, ex.spec_fn, ex.settings.risk, rate, ex.last_spread_fn)[0]
    assert got - base == pytest.approx(0.0003 * 100_000 * 0.01 * 150)
    snap = ExecutionSnapshot(
        quote=None, spec=None, specs_by_pair={"EURUSD": ex.spec_fn("EURUSD")},
        rates={"EUR": rate("EUR"), "USD": rate("USD")}, captured_at=now)
    assert open_risk_and_notional_from_snapshot(
        ex.conn, ex.settings.risk, snap, ex.last_spread_fn)[0] == pytest.approx(got)


def test_without_any_spread_the_protection_is_reported_as_unverified(world):
    world.order()
    app = world.start(rule=False)
    assert app.scheduler._spread_for("EURUSD") == 0.0
    assert "close_only_protection_unverified" in world.log()
    assert "保護は未確認" in build_splash(app)
    assert app.protection_unverified == ("EURUSD",), "設定の反映の結果に使う"


def test_an_unreadable_spread_record_is_treated_as_no_record(world, monkeypatch):
    from agentic_fx.store import ohlcv_slices

    def broken(conn, pair):
        raise RuntimeError("bad row")
    monkeypatch.setattr(ohlcv_slices, "latest_quoted_spread_pips", broken)
    oid = world.order()
    app = world.start(rule=False)

    assert app.scheduler._spread_for("EURUSD") == 0.0
    assert "保護は未確認" in build_splash(app) and "RuntimeError" in build_splash(app)
    assert "close_only_protection_unverified" in world.log()
    world.step()
    world.touch("EURUSD", 1.0900)
    world.step()
    assert world.row(oid)["status"] == "closed"


def test_unreadable_orders_still_stop_the_start(mt5, monkeypatch):
    from agentic_fx.core import close_only

    def broken(conn, settings):
        raise RuntimeError("orders unreadable")
    monkeypatch.setattr(close_only, "close_only_pairs", broken)
    with pytest.raises(RuntimeError, match="orders unreadable"):
        mt5.start()


@pytest.mark.parametrize("status", ["open", "pending_fill", "protection_pending", "closing"])
def test_an_order_of_an_unsupported_pair_does_not_stop_the_others(world, status):
    """定義の無い通貨の注文が残っていても起動し、ほかの通貨の SL は効く。"""
    odd_values = dict(requested_price=9.0, stop_loss=8.0, take_profit=12.0)
    if status in ("protection_pending", "closing"):
        odd_values.update(avg_fill_price=9.0, filled_quantity=0.01,
                            filled_at=(world.clock.now() - 10 * M).isoformat())
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(PRICE, "AUDXXX", 9.0)
        odd = world.order(status, pair="AUDXXX", **odd_values,
                          entry_type="limit" if status == "pending_fill" else "market")
    record_spread(world, 3.0, world.clock.now() - timedelta(days=1), pair="AUDXXX")
    # 先に処理される注文が未対応でも、後の注文の保護へ進む
    held = world.order(), world.order(pair="USDJPY")
    app = world.start(rule=False)

    priced = status != "pending_fill"    # 指値だけなら価格は要らない
    assert (("AUDXXX", "1m") in app.ingest.keys) is priced
    assert ("AUDXXX: " in build_splash(app)) is priced
    assert ("DataUnhealthy" in build_splash(app)) is priced
    world.step()
    world.touch("EURUSD", 1.0900)
    world.touch("USDJPY", 147.0)
    world.step()
    assert [world.row(oid)["close_reason"] for oid in held] == ["sl", "sl"]
    assert world.row(odd)["status"] == ("cancelled" if status == "pending_fill" else
                                        "open" if status == "protection_pending" else status)


# ---- 取得の失敗を持ち込まない -----------------------------------------------

def test_a_pair_that_keeps_timing_out_does_not_hold_back_another_stop(mt5, monkeypatch):
    """EURUSD が毎回予算を使い切っても、USDJPY の足は届き SL で決済される。"""
    mt5.order()
    held = mt5.order(pair="USDJPY")
    app = mt5.start()
    elapsed = [0.0]
    app.ingest.monotonic = lambda: elapsed[0]
    real = sources.mt5_bars_range

    def fetch(url, pair, interval, start, end, timeout=30):
        if pair == "EURUSD":
            elapsed[0] += timeout
            raise TimeoutError("slow")
        return real(url, pair, interval, start, end, timeout=timeout)
    monkeypatch.setattr(sources, "mt5_bars_range", fetch)
    mt5.step()                        # 最初の失敗だけは予算を使い切る
    mt5.step()
    mt5.touch("USDJPY", 147.0)
    mt5.step()
    assert mt5.row(held)["close_reason"] == "sl"
