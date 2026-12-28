"""戦略の版が替わっても、同じ足の採否と発注は 1 回だけ。producer から発注まで。

producer・signals・TradeLoop・Risk Gate・PaperBroker は本物。差し替えるのは
strategy の評価 (sandbox_run)・LLM (FakeRunner)・気配と時刻だけ。切替の後の
再起動は、producer を作り直して新版の解決結果を渡すことで表す (本番の
inventory は起動時にしか読まない)。
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from agentic_fx.core.accounting import record_snapshot
from agentic_fx.core.contracts import FixedClock, Quote
from agentic_fx.plugin.loader import PluginMeta
from agentic_fx.plugin.resolve import ResolvedIndicator, ResolvedIndicatorSet
from agentic_fx.plugin.signal_producer import SignalProducer
from agentic_fx.runners.base import MissionResult
from agentic_fx.store import missions, signals
from tests.loops.test_trade_loop import NOW, SETTINGS, _loop
from tests.plugin._conc_support import Activity, Sandbox
from tests.plugin.deploy_world import World
from tests.plugin.test_signal_producer import H, SOURCE, _open_result, _seed_flat

assert NOW == H

BAR = H - timedelta(hours=1)                    # 11:00 の 1h 足 (12:00 確定)
FIRST = H + timedelta(seconds=31)               # 確定直後の tick
AFTER_SWITCH = FIRST + timedelta(minutes=15)    # 再ロックと再起動の後

ACCEPT = MissionResult("completed", {"decision": "accept", "reject_code": None}, [])
REJECT = MissionResult(
    "completed", {"decision": "reject", "reject_code": "news_shock"}, [])

MARKET = _open_result(stop_loss=147.0, take_profit=151.5)
LIMIT = _open_result(entry_type="limit", limit_price=148.2,
                     stop_loss=147.0, take_profit=151.5)


class Relock:
    """指標 a を版で pin した strategy s。`relock` で両方を次の版へ進める。"""

    def __init__(self, tmp_path, results, *, settings=SETTINGS):
        self.world = World(tmp_path)
        self.conn = self.world.conn
        self.activity = Activity()
        _seed_flat(self.conn, H - timedelta(hours=3), 8 * 60 + 1)
        _, self.loop, _, _ = _loop(tmp_path, results, conn=self.conn)
        self.loop.settings = self.loop.executor.settings = settings
        self.settings = settings
        self.loop._plugins_root = self.world.root
        self.deploy("1", minute=0)

    def deploy(self, tag, *, minute):
        world = self.world
        self.indicator = world.version("a", f"i{tag}")
        self.strategy = world.version(
            "s", f"s{tag}", kind="strategy", indicator="a",
            pin=world.content(self.indicator))
        for name, version in (("a", self.indicator), ("s", self.strategy)):
            world.approve(name, version, minute)
            world.link(name, version)

    def meta(self):
        return PluginMeta(
            name="s", kind="strategy", path=self.strategy, params={},
            timeframe="1h", pairs=("USDJPY",), max_bars=2,
            content_hash=self.world.content(self.strategy),
            artifact_hash=self.strategy.name)

    def resolved(self):
        meta = self.meta()
        item = ResolvedIndicator(
            alias="fast", plugin_name="a",
            plugin_py=self.world.root / "a" / "plugin.py",
            content_hash=self.world.content(self.indicator),
            params={}, max_bars=2, outputs=("value",), pinned=True)
        return {(meta.name, meta.content_hash): ResolvedIndicatorSet(
            inventory_root=self.world.root, items=(item,), all_pinned=True)}

    def start(self):
        """daemon の起動: 配備中の版を読み、評価位置の無い producer を作る。"""
        self.inventory = [self.meta()]
        self.loop._resolved_by_identity = self.resolved()
        self.producer = SignalProducer()

    def produce(self, now, result, sandbox=None):
        return self.producer.evaluate_due_plugins(
            self.conn, plugins=self.inventory, now=now, source=SOURCE,
            sandbox_run=sandbox or Sandbox(result), settings=self.settings,
            resolved_by_identity=self.loop._resolved_by_identity,
            activity=self.activity, plugins_root=self.world.root)

    def decide(self, now):
        clock = FixedClock(now)
        self.loop.clock = self.loop.executor.clock = clock
        self.loop.executor.broker.clock = clock
        self.loop.executor.quote_fn = lambda pair: Quote(
            pair, 148.49, 148.51, now, "test", observed_spread=148.51 - 148.49)
        record_snapshot(self.conn, now=now, balance=1_000_000, equity=1_000_000)
        return self.loop.run_once("signal")

    def rows(self):
        return [(r["bar_ts"], r["status"], r["abandon_reason"]) for r in
                self.conn.execute("SELECT * FROM signals ORDER BY id")]

    def orders(self):
        return [r["status"] for r in
                self.conn.execute("SELECT status FROM orders ORDER BY id")]


def _record(bar=BAR):
    return ("signal_bar_already_decided",
            f"consumer=s pair=USDJPY interval=1h bucket={bar.isoformat()}")


def _decided_then_relock(tmp_path, result, *, results=(ACCEPT,), settings=SETTINGS):
    env = Relock(tmp_path, list(results), settings=settings)
    env.start()
    assert env.produce(FIRST, result) == 1
    first = env.decide(FIRST)
    assert [r[1] for r in env.rows()] == ["consumed"]
    env.deploy("2", minute=10)
    env.start()
    return env, first


@pytest.mark.parametrize(("result", "status"),
                         [(MARKET, "open"), (LIMIT, "pending_fill")])
def test_one_bar_places_one_order_across_relock(tmp_path, result, status):
    env, _ = _decided_then_relock(tmp_path, result)

    assert env.produce(AFTER_SWITCH, result) == 0
    env.decide(AFTER_SWITCH)

    assert env.rows() == [(BAR.isoformat(), "consumed", None)]
    assert env.orders() == [status]
    assert env.activity.events == [_record()]


def test_the_decided_bar_is_recorded_once_and_not_evaluated_again(tmp_path):
    env, _ = _decided_then_relock(tmp_path, MARKET)
    sandbox = Sandbox(MARKET)

    for minute in range(3):
        assert env.produce(
            AFTER_SWITCH + timedelta(minutes=minute), MARKET, sandbox) == 0

    assert len(sandbox.calls) == 1
    assert env.activity.events == [_record()]


@pytest.mark.parametrize("declined_by", ["llm", "risk_gate", "econ_window"])
def test_a_declined_bar_is_not_decided_again(tmp_path, declined_by):
    settings = SETTINGS.model_copy(deep=True)
    if declined_by == "risk_gate":
        settings.risk.rr_min = 100.0
    env = Relock(tmp_path, [REJECT if declined_by == "llm" else ACCEPT],
                 settings=settings)
    env.loop.econ.window_view.return_value.in_window = declined_by == "econ_window"
    env.start()
    assert env.produce(FIRST, MARKET) == 1
    env.decide(FIRST)
    assert [r[1] for r in env.rows()] == ["consumed"]
    assert env.orders() == []
    env.loop.econ.window_view.return_value.in_window = False
    env.deploy("2", minute=10)
    env.start()

    assert env.produce(AFTER_SWITCH, MARKET) == 0

    assert len(env.rows()) == 1
    assert env.activity.events == [_record()]


def test_the_new_version_signals_the_next_bar(tmp_path):
    env, _ = _decided_then_relock(tmp_path, MARKET, results=(ACCEPT, ACCEPT))
    assert env.produce(AFTER_SWITCH, MARKET) == 0
    next_tick = FIRST + timedelta(hours=1)

    assert env.produce(next_tick, MARKET) == 1
    env.decide(next_tick)

    assert [r[:2] for r in env.rows()] == [
        (BAR.isoformat(), "consumed"), (H.isoformat(), "consumed")]
    assert env.orders() == ["open", "open"]
    assert env.activity.events == [_record()]


def test_a_restart_of_the_same_version_leaves_no_record(tmp_path):
    env = Relock(tmp_path, [ACCEPT])
    env.start()
    env.produce(FIRST, MARKET)
    env.decide(FIRST)
    env.start()

    assert env.produce(AFTER_SWITCH, MARKET) == 0

    assert env.activity.events == []


@pytest.mark.parametrize("claimed", [False, True])
def test_an_undecided_old_signal_is_abandoned_at_commit(tmp_path, claimed):
    env = Relock(tmp_path, [ACCEPT, ACCEPT])
    env.start()
    assert env.produce(FIRST, MARKET) == 1
    if claimed:
        mid = missions.start(env.conn, "trade", "local", "m", FIRST)
        assert signals.claim_oldest(
            env.conn, mission_id=mid, now=FIRST, freshness_bars=2) is not None
    env.deploy("2", minute=10)
    # 切替だけでは旧版の行は残る
    assert [r[1] for r in env.rows()] == ["claimed" if claimed else "pending"]
    env.start()
    if claimed:
        # 起動時の回収
        missions.recover_interrupted(env.conn, now=AFTER_SWITCH, max_requeue=2)
    assert env.produce(AFTER_SWITCH, MARKET) == 1

    env.decide(AFTER_SWITCH)
    env.decide(AFTER_SWITCH + timedelta(minutes=11))

    assert [r[1:] for r in env.rows()] == [
        ("abandoned", "source_inactive"), ("consumed", None)]
    assert env.orders() == ["open"]


def test_the_old_version_stops_saving_before_the_restart(tmp_path):
    env = Relock(tmp_path, [])
    env.start()
    env.deploy("2", minute=10)
    sandbox = Sandbox(MARKET)

    assert env.produce(FIRST, MARKET, sandbox) == 0
    # 版が替わった戦略は、評価する前に外れる
    assert sandbox.calls == []
    assert env.rows() == []
