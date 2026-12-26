"""配備されていない戦略の未約定の指値は tick が取り消し、確かめられない間は約定させない。"""
import contextlib
import json
import threading
from datetime import timedelta
from functools import partial

import pytest

from agentic_fx.core.contracts import Bar, Origin, TradeIntent
from agentic_fx.core.paper_broker import PaperBroker
from agentic_fx.core.paper_dd import DDPolicy
from agentic_fx.core.scheduler import Scheduler
from agentic_fx.core.fill_quotes import CONFIGURED_SPREAD_ONLY
from agentic_fx.core.supervisor import SubmitResult
from agentic_fx.plugin import deploy_disable, deploy_retire, switch
from agentic_fx.plugin.source_state import deployment_standing, indicator_names
from agentic_fx.runners.base import MissionResult
from agentic_fx.store import missions, order_protection, order_sources, orders, plugin_deploy_ops
from agentic_fx.store import approvals as approvals_store
from agentic_fx.store import signals as signals_store
from agentic_fx.store.state import StateStore
from agentic_fx.tools.plugin_loader import approved_plugins

from tests.core.test_scheduler_protection import M, T, World
from tests.loops.test_trade_loop import NOW, SETTINGS, _loop
from tests.plugin.conftest import SETTINGS as PLUGIN_SETTINGS
from tests.plugin.deploy_world import World as Plugins, at
from tests.plugin.test_reevaluation_decision import NAME, Case

ACCEPT = {"decision": "accept", "reject_code": None}
LIMIT_PAYLOAD = {"action": "open", "pair": "USDJPY", "direction": "long", "entry_type": "limit",
                 "horizon": "day", "limit_price": 148.20, "expires_in": "6h",
                 "stop_loss": 147.80, "take_profit": 149.00}
OTHER = "other"


def _room(*owners):
    """指値を 3 件まで並べられる枠にする。"""
    for owner in owners:
        owner.settings = owner.settings.model_copy(update={
            "risk": owner.settings.risk.model_copy(update={"max_positions": 5})})


class Real:
    """実際の signal の判断で指値を置き、実際の tick で保守する。配備は実物のディレクトリ。"""

    def __init__(self, tmp_path, plugins):
        self.world = plugins
        self.root, self.conn = plugins.root, plugins.conn
        deploy = plugins.deploy

        def deploy_with_deps(*args, **kwargs):
            # 本番の承認は、使う指標が無くても依存の欄を持つ
            done = deploy(*args, **kwargs)
            self.conn.execute(
                "UPDATE approval_requests SET payload_json="
                "json_set(payload_json,'$.indicator_deps',json('{}')) "
                "WHERE kind='plugin' AND json_type(payload_json,'$.indicator_deps') IS NULL")
            self.conn.commit()
            return done

        plugins.deploy = deploy_with_deps
        self.conn_, self.loop, self.runner, _ = _loop(tmp_path, [], conn=self.conn)
        self.loop._plugins_root = self.root
        self.bars = {}
        self.sched = Scheduler(
            dd_policy=DDPolicy.LATCH, conn=self.conn, executor=self.loop.executor,
            settings=SETTINGS, state_store=StateStore(tmp_path / "sched.json"),
            activity=self.loop.activity, bars_fn=lambda pair: self.bars.get(pair),
            on_trade_mission=lambda reason, **_: SubmitResult.rejected(
                "shutdown", checked_at=0.0),
            on_news_cycle=lambda: None, on_econ_cycle=lambda: None,
            fill_quotes=CONFIGURED_SPREAD_ONLY,
            strategy_standing=partial(deployment_standing, self.conn, self.root),
            indicator_deps=partial(indicator_names, self.conn))
        _room(self.sched, self.loop.executor)

    def strategy(self, name, tag="a", minute=2):
        version = self.world.version(name, tag, kind="strategy")
        self.world.deploy(name, version, None, minute)
        return version

    def signal_limit(self, name, content, *, bar_minute=0):
        signals_store.add(
            self.conn, plugin=name, content_hash=content, pair="USDJPY", timeframe="1h",
            bar_ts=(NOW - timedelta(minutes=bar_minute)).isoformat(), kind="strategy",
            payload=LIMIT_PAYLOAD, now=NOW, contract_version="executable_v1")
        self.runner._results = [MissionResult("completed", ACCEPT, [])]
        out = self.loop.run_once("signal")
        assert out["result"] == "pending", out
        return out["order_id"]

    def cron_limit(self):
        intent = TradeIntent.from_llm_dict(
            {**LIMIT_PAYLOAD, "reasoning": "own"}, origin=Origin.SCHEDULER)
        mid = missions.start(self.conn, "trade", "local", "m", NOW, trigger="cron")
        return self.loop.executor.handle_intent(intent, mid)["order_id"]

    def tick(self, minutes=0, *, low=None):
        now = NOW + timedelta(minutes=minutes)
        if low is not None:
            self.bars["USDJPY"] = Bar("USDJPY", "1m", now - M, 148.30, 148.32, low, 148.25, 1)
        self.sched.tick(now)

    def status(self, oid):
        row = orders.get(self.conn, oid)
        return row["status"], row["close_reason"]


def content_of(version):
    return Plugins.content(version)


@pytest.fixture
def real(tmp_path):
    made = Real(tmp_path, Plugins(tmp_path))
    made.tick()                     # 約定を許し始める
    return made


def placed(real, name="sma", tag="a"):
    version = real.strategy(name, tag)
    return real.signal_limit(name, content_of(version)), version


PENDING = ("pending_fill", None)
CANCELLED = ("cancelled", "strategy_stopped")


def disable(real, name="sma"):
    done = deploy_disable.disable_plugin(
        real.conn, real.root, name, revoke=False, force=False, now=at(60),
        settings=PLUGIN_SETTINGS)
    assert done.outcome == "disabled"


# ---- 停止の経路 (実物の処理) ---------------------------------------------------

def test_disabling_a_strategy_cancels_its_limit_before_it_can_fill(real):
    oid, _ = placed(real)
    real.tick(1)
    assert real.status(oid) == PENDING
    disable(real)
    real.tick(2, low=148.10)        # 指値に届く足があっても約定しない
    assert real.status(oid) == CANCELLED


def test_rejecting_a_reevaluation_cancels_the_limit(tmp_path):
    case = Case(tmp_path)
    real = Real(tmp_path, case.world)
    real.tick()
    oid = real.signal_limit(NAME, case.content)
    real.tick(1)
    assert real.status(oid) == PENDING
    case.reject()
    real.tick(2, low=148.10)
    assert real.status(oid) == CANCELLED


@pytest.mark.parametrize("has_versions", [True, False])
def test_retiring_a_plain_strategy_cancels_its_limit(real, has_versions):
    version = real.world.version("sma", "plain", kind="strategy")
    real.world.approve("sma", version)
    content = content_of(version)
    version.rename(real.root / "sma")
    oid = real.signal_limit("sma", content)
    if not has_versions:
        (real.root / ".versions").rename(real.root.parent / "versions-gone")
    real.tick(1)
    assert real.status(oid) == PENDING
    done = deploy_retire.retire_plugin(
        real.conn, real.root, "sma", force=False, now=at(60), settings=PLUGIN_SETTINGS)
    assert done.outcome == "done"
    real.tick(2, low=148.10)
    assert real.status(oid) == CANCELLED


def test_a_replaced_version_keeps_the_limit_and_fills_it(real):
    oid, version = placed(real)
    newer = real.world.version("sma", "b", kind="strategy")
    real.world.deploy("sma", newer, version, 30)
    real.tick(1, low=148.10)
    assert real.status(oid)[0] == "open"


def test_other_strategies_and_discretionary_limits_are_left_alone(real):
    stopped, _ = placed(real)
    kept, _ = placed(real, OTHER, "o")
    own = real.cron_limit()
    disable(real)
    real.tick(1)
    assert [real.status(o) for o in (stopped, kept, own)] == [CANCELLED, PENDING, PENDING]
    real.tick(2, low=148.10)
    real.tick(3, low=148.10)
    assert [real.status(o)[0] for o in (kept, own)] == ["open", "open"]


def test_a_discretionary_limit_fills(real):
    own = real.cron_limit()
    real.tick(1, low=148.10)
    assert real.status(own)[0] == "open"


def _second_strategy(real, oid, name):
    """同じ注文の判断に、もう 1 つの戦略の採否を結ぶ。"""
    intent = orders.get(real.conn, oid)["intent_id"]
    mid = missions.start(real.conn, "trade", "local", "m", NOW, trigger=f"signal:{name}")
    sid = real.conn.execute(
        "INSERT INTO signals(plugin,content_hash,pair,timeframe,bar_ts,kind,payload_json,"
        "status,created_at) VALUES (?,'x','USDJPY','1h','t','strategy','{}','consumed',?)",
        (name, NOW.isoformat())).lastrowid
    real.conn.execute(
        "INSERT INTO signal_decisions(mission_id,signal_id,trade_intent_id,decision,actor,"
        "decided_at) VALUES (?,?,?,'accept','llm',?)", (mid, sid, intent, NOW.isoformat()))
    real.conn.commit()


def test_an_order_of_two_strategies_is_cancelled_only_when_both_are_stopped(real):
    oid, _ = placed(real)
    real.strategy(OTHER, "o")
    _second_strategy(real, oid, OTHER)
    disable(real)
    real.tick(1)
    assert real.status(oid) == PENDING
    disable(real, OTHER)
    real.tick(2)
    assert real.status(oid) == CANCELLED


def test_one_stopped_and_one_unconfirmed_strategy_neither_cancels_nor_fills(real):
    oid, _ = placed(real)
    real.strategy(OTHER, "o")
    _second_strategy(real, oid, OTHER)
    disable(real)
    (real.root / OTHER).unlink()
    (real.root / OTHER).symlink_to("nowhere")
    real.tick(1, low=148.10)
    assert real.status(oid) == PENDING


def test_a_position_is_not_closed_when_its_strategy_stops(real):
    oid, _ = placed(real)
    real.tick(1, low=148.10)
    assert real.status(oid)[0] == "open"
    disable(real)
    real.tick(2, low=148.10)
    assert real.status(oid)[0] == "open"
    real.tick(3, low=147.70)
    assert real.status(oid) == ("closed", "sl")


# ---- 出所が分からない ----------------------------------------------------------

def _sql(real, statement, *args):
    real.conn.execute("PRAGMA foreign_keys=OFF")
    real.conn.execute(statement, args)
    real.conn.commit()


def _break_intent_link(real, oid):
    _sql(real, "UPDATE orders SET intent_id=NULL WHERE id=?", oid)


def _break_intent_row(real, oid):
    _sql(real, "DELETE FROM trade_intents")


def _break_decision(real, oid):
    _sql(real, "DELETE FROM signal_decisions")
    _sql(real, "UPDATE trade_intents SET payload_json='{}'")


def _break_decision_cron_mission(real, oid):
    """判断の起点が分からなくても、理由の出所が戦略なら裁量とみなさない。"""
    _sql(real, "DELETE FROM signal_decisions")
    _sql(real, "UPDATE missions SET trigger='cron'")


def _break_signal(real, oid):
    _sql(real, "DELETE FROM signals")


def _break_payload(real, oid):
    _sql(real, "DELETE FROM signal_decisions")
    _sql(real, "UPDATE missions SET trigger='cron'")
    _sql(real, "UPDATE trade_intents SET payload_json='['")


def _break_payload_shape(real, oid):
    _sql(real, "DELETE FROM signal_decisions")
    _sql(real, "UPDATE missions SET trigger='cron'")
    _sql(real, "UPDATE trade_intents SET payload_json='[]'")


def _break_mission(real, oid):
    _sql(real, "DELETE FROM signal_decisions")
    _sql(real, "UPDATE trade_intents SET payload_json='{}'")
    _sql(real, "DELETE FROM missions")


@pytest.mark.parametrize("damage", [
    _break_intent_link, _break_intent_row, _break_decision, _break_decision_cron_mission,
    _break_signal, _break_payload, _break_payload_shape, _break_mission])
def test_a_limit_of_unknown_origin_is_neither_cancelled_nor_filled(real, damage):
    oid, _ = placed(real)
    damage(real, oid)
    real.tick(1, low=148.10)
    assert real.status(oid) == PENDING
    assert order_protection.get(real.conn, oid) is None
    cause = order_sources.order_source(real.conn, orders.get(real.conn, oid)["intent_id"]).unknown
    assert f"strategy deployment unconfirmed ({cause})" in (
        real.root.parent / "a.log").read_text(encoding="utf-8")


# ---- 配備を確かめられない ------------------------------------------------------

def _dangling(real, version):
    (real.root / "sma").unlink()
    (real.root / "sma").symlink_to("nowhere")


def _regular_file(real, version):
    (real.root / "sma").unlink()
    (real.root / "sma").write_text("x")


def _no_plugins_root(real, version):
    real.root.rename(real.root.with_name("gone"))


def _switch_left_open(real, version):
    (real.root / "sma").unlink()
    op = real.world.journal("sma", "approve", None, version, 30)
    real.conn.execute("UPDATE plugin_switch_journal SET phase='preparing' WHERE op_id=?", (op,))
    real.conn.commit()


def _deploy_left_open(real, version):
    (real.root / "sma").unlink()
    real.world.intent("sma", to_ver=version)


def _broken_plain(real, version):
    (real.root / "sma").unlink()
    (real.root / "sma").mkdir()


def _empty_plugins_root(real, version):
    real.root.rename(real.root.with_name("gone"))
    real.root.mkdir()


def _missing_version(real, version):
    (real.root / ".versions").rename(real.root / ".versions-gone")


def _outside_the_store(real, version):
    (real.root / "sma").unlink()
    (real.root / "elsewhere").mkdir()
    (real.root / "sma").symlink_to("elsewhere")


def _removal_left_open(real, version):
    real.world.intent("sma", op_kind="disable_symlink", from_ver=version)


@pytest.mark.parametrize("damage", [
    _dangling, _regular_file, _no_plugins_root, _switch_left_open, _deploy_left_open,
    _broken_plain, _empty_plugins_root, _missing_version, _outside_the_store,
    _removal_left_open])
def test_a_deployment_that_cannot_be_confirmed_neither_cancels_nor_fills(real, damage):
    oid, version = placed(real)
    damage(real, version)
    real.tick(1, low=148.10)
    assert real.status(oid) == PENDING
    assert order_protection.get(real.conn, oid) is None
    assert "strategy deployment unconfirmed (sma)" in (
        real.root.parent / "a.log").read_text(encoding="utf-8")


def test_a_removal_finished_between_the_two_reads_is_not_deployed(real, monkeypatch):
    oid, version = placed(real)
    op = real.world.intent("sma", op_kind="disable_symlink", from_ver=version)
    read = plugin_deploy_ops.get_open_by_name

    def finished_first(conn, name):
        if (real.root / name).is_symlink():
            (real.root / name).unlink()
            conn.execute("UPDATE plugin_deploy_ops SET phase='done' WHERE op_id=?", (op,))
            conn.commit()
        return read(conn, name)

    monkeypatch.setattr(plugin_deploy_ops, "get_open_by_name", finished_first)
    real.tick(1, low=148.10)
    assert real.status(oid) == CANCELLED


def test_a_replacement_left_open_keeps_the_strategy_deployed(real):
    oid, version = placed(real)
    real.world.intent("sma", from_ver=version, to_ver=version)
    real.tick(1, low=148.10)
    assert real.status(oid)[0] == "open"


def test_the_files_of_a_version_are_not_read_on_a_tick(real, monkeypatch):
    """保守は core_lock の中で毎 tick 走るので、版の中身を読まない。"""
    oid, _ = placed(real)
    monkeypatch.setattr(plugin_deploy_ops, "live_identity",
                        lambda *a: pytest.fail("版の中身を読んだ"))
    real.tick(1)
    assert real.status(oid) == PENDING
    real.tick(2, low=148.10)
    assert real.status(oid)[0] == "open"


def test_a_disable_left_open_after_the_unlink_is_stopped(real):
    oid, version = placed(real)
    (real.root / "sma").unlink()
    real.world.intent("sma", op_kind="disable_symlink", from_ver=version)
    real.tick(1)
    assert real.status(oid) == CANCELLED


def test_the_answer_is_read_again_under_the_name_lock(real, monkeypatch):
    """lock を取るまでの間に配備が戻ったら、取り消さない。"""
    oid, version = placed(real)
    disable(real)
    real_lock = switch._plugin_lock

    @contextlib.contextmanager
    def redeployed_first(root, name, **kwargs):
        with real_lock(root, name, **kwargs):
            real.world.link(name, version)
            yield

    monkeypatch.setattr(switch, "_plugin_lock", redeployed_first)
    real.tick(1)
    assert real.status(oid) == PENDING


def _hold_name_lock(root, then):
    """別 thread が名前の lock を持つ。`then` が終わると放す。"""
    held, result = threading.Event(), []

    def holder():
        with switch._plugin_locks(root, {"sma"}):
            held.set()
            result.append(then())

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert held.wait(5)
    return thread, result


def test_a_busy_name_lock_is_not_waited_for(real):
    oid, _ = placed(real)
    disable(real)
    release = threading.Event()
    other, released = _hold_name_lock(real.root, lambda: release.wait(5))
    real.tick(1, low=148.10)
    release.set()
    other.join(10)
    assert released == [True], "tick が名前の lock を待っていた"
    assert real.status(oid) == PENDING and order_protection.get(real.conn, oid) is None
    real.tick(2)
    assert real.status(oid) == CANCELLED


def test_a_tick_holding_the_core_lock_does_not_deadlock_with_an_order(w):
    """発注は名前の lock を持って core_lock を待つ。tick がその lock を待つと固まる。"""
    w.limit("sma")
    w.sched.strategy_standing = partial(deployment_standing, w.conn, w.plugins.root)
    core_held = threading.Event()

    def order():
        assert core_held.wait(5)
        got = w.lock.acquire(timeout=5)
        if got:
            w.lock.release()
        return got

    other, got_core = _hold_name_lock(w.plugins.root, order)
    with w.lock:
        core_held.set()
        w.now = T + M
        w.sched.tick(T + M)
    other.join(10)
    assert got_core == [True]


class Stale(World):
    """足の範囲を読める scheduler と、実物の配備ディレクトリ。"""

    def __init__(self, tmp_path, **kw):
        super().__init__(tmp_path, **kw)
        (tmp_path / "p").mkdir(exist_ok=True)
        self.plugins = Plugins(tmp_path / "p")
        self.answer: dict[str, str] = {}
        self.sched.strategy_standing = lambda name: self.answer.get(name, "deployed")
        self.sched.indicator_deps = lambda name, content_hash: frozenset()
        _room(self.sched, self.executor)

    def limit(self, name=None, **kw):
        """`name` の戦略の指値 (None は裁量)。"""
        oid = self.place_limit(**kw)
        intent = orders.get(self.conn, oid)["intent_id"]
        if name is not None:
            sid = self.conn.execute(
                "INSERT INTO signals(plugin,content_hash,pair,timeframe,bar_ts,kind,"
                "payload_json,status,created_at) VALUES (?,'x','USDJPY','1h',?,'strategy',"
                "'{}','consumed',?)", (name, str(oid), T.isoformat())).lastrowid
            mid = self.conn.execute(
                "SELECT mission_id FROM trade_intents WHERE id=?", (intent,)).fetchone()[0]
            self.conn.execute(
                "INSERT INTO signal_decisions(mission_id,signal_id,trade_intent_id,decision,"
                "actor,decided_at) VALUES (?,?,?,'accept','llm',?)",
                (mid, sid, intent, T.isoformat()))
            self.conn.commit()
        return oid


@pytest.fixture
def w(tmp_path):
    return Stale(tmp_path)


def test_bars_of_the_unconfirmed_ticks_are_not_skipped(w):
    """確かめられない間の足で約定すべきだった指値は、配備ありと分かった後にその足で約定する。"""
    oid = w.limit("sma")
    w.answer["sma"] = "unknown"
    w.add(T + M, 148.4)
    w.add(T + 2 * M, 148.3, low=148.1)          # 最初に指値へ届く足
    w.add(T + 3 * M, 148.4)
    w.add(T + 4 * M, 148.3, low=148.0)
    for minute in (3, 4, 5):
        w.tick(T + minute * M)
        assert w.row(oid)["status"] == "pending_fill" and w.mark(oid) is None
    w.answer["sma"] = "deployed"
    w.tick(T + 6 * M)
    assert w.row(oid)["status"] == "open"
    assert w.mark(oid)["fill_bar_time"] == T + 2 * M


def test_an_unconfirmed_limit_is_still_cut_off_after_its_expiry(w):
    oid = w.limit("sma", hours=1)
    w.answer["sma"] = "unknown"
    expiry = T + timedelta(hours=1)
    w.tick(expiry + 2 * M)
    assert w.row(oid)["status"] == "pending_fill"
    w.tick(expiry + 4 * M)
    assert w.row(oid)["status"] == "expired"


def test_risk_cancellation_still_applies_to_an_unconfirmed_limit(w):
    oid = w.limit("sma")
    w.answer["sma"] = "unknown"
    w.conn.execute("UPDATE account_snapshots SET equity=-1")
    w.conn.commit()
    w.sched._mark_to_market = lambda now: True
    w.tick(T + M)
    assert (w.row(oid)["status"], w.row(oid)["close_reason"]) == (
        "cancelled", "equity_nonpositive")


def test_a_stopped_limit_is_cancelled_while_the_market_is_closed(w):
    oid = w.limit("sma")
    w.answer["sma"] = "stopped"
    w.tick(T + timedelta(days=3))       # 土曜
    assert (w.row(oid)["status"], w.row(oid)["close_reason"]) == (
        "cancelled", "strategy_stopped")


def test_a_stopped_limit_is_cancelled_while_prices_do_not_arrive(w):
    oid = w.limit("sma")
    w.answer["sma"] = "stopped"
    w.sched.state_fn = lambda: "stopped"
    w.tick(T + 30 * M)          # 足は 1 本も届いていない
    assert (w.row(oid)["status"], w.row(oid)["close_reason"]) == (
        "cancelled", "strategy_stopped")


def test_a_stopped_limit_is_cancelled_when_the_tick_cannot_value_the_account(w):
    oid = w.limit("sma")
    w.answer["sma"] = "stopped"
    w.sched._mark_to_market = lambda now: False
    w.tick(T + M)
    assert w.row(oid)["status"] == "cancelled"


def test_the_reservation_of_a_stopped_limit_does_not_cancel_another(w):
    stopped = w.limit("sma")
    newer = w.limit("other")
    w.answer["sma"] = "stopped"
    w.sched.settings = w.sched.settings.model_copy(update={
        "risk": w.sched.settings.risk.model_copy(update={"max_positions": 1})})
    w.tick(T + M)
    assert w.row(stopped)["close_reason"] == "strategy_stopped"
    assert w.row(newer)["status"] == "pending_fill"


def test_an_unknown_cancel_keeps_the_reservation(w, monkeypatch):
    oid = w.limit("sma")
    w.answer["sma"] = "stopped"

    def broken(row):
        raise RuntimeError("timeout")

    monkeypatch.setattr(w.executor.broker, "cancel", broken)
    w.tick(T + M)
    assert w.row(oid)["status"] == "cancel_unknown"


def test_a_failing_cancel_stops_neither_other_orders_nor_protection(w, monkeypatch):
    first = w.limit("sma")
    second = w.limit("sma")
    own = w.limit()
    position = w.held(sl=147.8)
    w.answer["sma"] = "stopped"
    real_cancel = w.executor.cancel_order

    def cancel(row, reason):
        if row["id"] == first:
            raise RuntimeError("db busy")
        return real_cancel(row, reason)

    monkeypatch.setattr(w.executor, "cancel_order", cancel)
    w.add(T + M, 148.0, low=147.7)
    w.tick(T + 2 * M)
    assert w.row(position)["close_reason"] == "sl"
    assert w.row(second)["status"] == "cancelled"
    assert w.row(first)["status"] == "pending_fill" and w.mark(first) is None
    assert w.row(own)["status"] != "pending_fill" or w.mark(own) is not None
    assert "stopped_limit_error" in w.log()


def test_a_failing_standing_leaves_that_limit_unfilled(w):
    bad = w.limit("sma")
    own = w.limit()

    def standing(name):
        raise RuntimeError("boom")

    w.sched.strategy_standing = standing
    w.add(T + M, 148.3, low=148.1)
    w.tick(T + 2 * M)
    assert w.row(bad)["status"] == "pending_fill" and w.mark(bad) is None
    assert w.row(own)["status"] == "open"


def test_unreadable_pending_orders_fill_nothing(w, monkeypatch):
    from agentic_fx.store import orders as orders_store
    oid = w.limit()
    real_list = orders_store.list_by_status
    calls = []

    def fail_once(conn, *statuses):
        if [str(s) for s in statuses] == ["pending_fill"] and not calls:
            calls.append(1)
            raise RuntimeError("locked")
        return real_list(conn, *statuses)

    monkeypatch.setattr(orders_store, "list_by_status", fail_once)
    w.sched._fills_allowed_by_state = lambda now: True
    w.sched._daily_fill_hold = lambda now, equity: False
    w.add(T + M, 148.3, low=148.1)
    w.tick(T + 2 * M)
    assert calls and w.row(oid)["status"] == "pending_fill"


def test_a_broker_other_than_paper_is_left_as_before(w):
    class Other(PaperBroker):
        pass

    oid = w.limit("sma")
    w.answer["sma"] = "stopped"
    w.executor.broker = Other(w.conn, w.sched.settings, w.executor.clock)
    w.add(T + M, 148.3, low=148.1)
    w.tick(T + 2 * M)
    assert w.row(oid)["status"] == "open"


# ---- 戦略が使う指標の停止 ------------------------------------------------------

IND = "ind"


def _stamp(real, aid, refs):
    """承認の記録の依存を書き換える。"""
    payload = json.loads(real.conn.execute(
        "SELECT payload_json FROM approval_requests WHERE id=?", (aid,)).fetchone()[0])
    payload["indicator_deps"] = refs
    _sql(real, "UPDATE approval_requests SET payload_json=? WHERE id=?",
         json.dumps(payload), aid)


def _indicator(real, name=IND, tag="i", previous=None, minute=1):
    version = real.world.version(name, tag)
    real.world.deploy(name, version, previous, minute)
    return version


def _using(real, indicator_version, *, name="sma", tag="a", indicator=IND,
           previous=None, minute=2):
    """指標を使う戦略を配備する。承認の記録の依存は実際の解決の形で書く。"""
    version = real.world.version(name, tag, kind="strategy", indicator=indicator,
                                 pin=content_of(indicator_version))
    aid = real.world.deploy(name, version, previous, minute)
    built = approved_plugins(real.conn, real.root, settings=PLUGIN_SETTINGS)
    _stamp(real, aid, built.resolved[(name, content_of(version))].pin_object())
    return version, aid


def placed_using(real, *, name="sma", tag="a", indicator=IND):
    ind = _indicator(real, indicator, tag=f"i-{indicator}")
    version, aid = _using(real, ind, name=name, tag=tag, indicator=indicator)
    return real.signal_limit(name, content_of(version)), version, aid, ind


def _log(real):
    return (real.root.parent / "a.log").read_text(encoding="utf-8")


def _still_deployed(real, name="sma"):
    assert deployment_standing(real.conn, real.root, name) == "deployed"


def _force_disable(real, name=IND):
    done = deploy_disable.disable_plugin(
        real.conn, real.root, name, revoke=False, force=True, now=at(60),
        settings=PLUGIN_SETTINGS)
    assert done.outcome == "disabled"


def test_a_forced_disable_of_an_indicator_cancels_the_limits_of_its_users(real):
    oid, *_ = placed_using(real)
    other, _ = placed(real, OTHER, "o")
    own = real.cron_limit()
    real.tick(1)
    assert real.status(oid) == PENDING
    _force_disable(real)
    _still_deployed(real)
    real.tick(2)
    assert [real.status(o) for o in (oid, other, own)] == [CANCELLED, PENDING, PENDING]
    assert "(strategy_stopped) indicator: ind" in _log(real)
    real.tick(3, low=148.10)
    real.tick(4, low=148.10)
    assert [real.status(o)[0] for o in (other, own)] == ["open", "open"]


def test_a_forced_retirement_of_a_plain_indicator_cancels_the_limit(real):
    ind = real.world.version(IND, "plain")
    real.world.approve(IND, ind)
    content = content_of(ind)
    ind.rename(real.root / IND)
    version = real.world.version("sma", "a", kind="strategy", indicator=IND, pin=content)
    aid = real.world.deploy("sma", version, None, 2)
    built = approved_plugins(real.conn, real.root, settings=PLUGIN_SETTINGS)
    _stamp(real, aid, built.resolved[("sma", content_of(version))].pin_object())
    oid = real.signal_limit("sma", content_of(version))
    real.tick(1)
    assert real.status(oid) == PENDING
    done = deploy_retire.retire_plugin(
        real.conn, real.root, IND, force=True, now=at(60), settings=PLUGIN_SETTINGS)
    assert done.outcome == "done"
    _still_deployed(real)
    real.tick(2, low=148.10)
    assert real.status(oid) == CANCELLED


def test_a_replaced_indicator_version_keeps_the_limit(real):
    oid, _, _, ind = placed_using(real)
    _indicator(real, tag="newer", previous=ind, minute=30)
    real.tick(1, low=148.10)
    assert real.status(oid)[0] == "open"


@pytest.mark.parametrize("stopped,expected", [(IND, "cancelled"), ("ind2", "open")])
def test_the_indicators_of_the_version_that_placed_the_order_count(real, stopped, expected):
    oid, first, _, _ = placed_using(real)
    ind2 = _indicator(real, "ind2", tag="j", minute=3)
    _using(real, ind2, tag="b", indicator="ind2", previous=first, minute=4)
    _force_disable(real, stopped)
    real.tick(1, low=148.10)
    assert real.status(oid)[0] == expected


def test_orders_of_two_versions_are_judged_separately(real):
    oid, first, _, _ = placed_using(real)
    ind2 = _indicator(real, "ind2", tag="j", minute=3)
    second, _ = _using(real, ind2, tag="b", indicator="ind2", previous=first, minute=4)
    newer = real.signal_limit("sma", content_of(second), bar_minute=1)
    _force_disable(real)
    real.tick(1, low=148.10)
    assert real.status(oid) == CANCELLED
    assert real.status(newer)[0] == "open"


def test_a_position_stays_when_its_indicator_stops(real):
    oid, *_ = placed_using(real)
    real.tick(1, low=148.10)
    _force_disable(real)
    real.tick(2, low=148.10)
    assert real.status(oid)[0] == "open"


def _no_record(real, aid):
    _sql(real, "DELETE FROM approval_requests WHERE id=?", aid)


def _rejected_only(real, aid):
    _sql(real, "UPDATE approval_requests SET status='rejected' WHERE id=?", aid)


def _broken_payload(real, aid):
    _sql(real, "UPDATE approval_requests SET payload_json='[' WHERE id=?", aid)


def _naive_decision_time(real, aid):
    _sql(real, "UPDATE approval_requests SET decided_at='2026-01-01T00:00:00' WHERE id=?",
         aid)


def _refs(refs):
    return lambda real, aid: _stamp(real, aid, refs)


@pytest.mark.parametrize("damage", [
    _no_record, _rejected_only, _broken_payload, _naive_decision_time,
    _refs(None), _refs([]), _refs({"fast": "ind"}), _refs({"fast": {}}),
    _refs({"fast": {"plugin": 1}}), _refs({"fast": {"plugin": "../ind"}}),
    _refs({"fast": {"plugin": "ind"}, "slow": {}})])
def test_unreadable_dependencies_neither_cancel_nor_fill_until_readable(real, damage):
    oid, _, aid, _ = placed_using(real)
    saved = dict(real.conn.execute(
        "SELECT * FROM approval_requests WHERE id=?", (aid,)).fetchone())
    damage(real, aid)
    real.tick(1, low=148.10)
    assert real.status(oid) == PENDING
    assert order_protection.get(real.conn, oid) is None
    assert "strategy deployment unconfirmed (sma)" in _log(real)
    assert "stopped_limit_error" not in _log(real)
    _sql(real, "DELETE FROM approval_requests WHERE id=?", aid)
    _sql(real, f"INSERT INTO approval_requests({','.join(saved)}) "
               f"VALUES ({','.join('?' * len(saved))})", *saved.values())
    _force_disable(real)
    real.tick(2, low=148.10)
    assert real.status(oid) == CANCELLED


def test_a_record_without_the_dependency_key_is_unconfirmed(real):
    oid, _ = placed(real)
    _sql(real, "UPDATE approval_requests SET "
               "payload_json=json_remove(payload_json,'$.indicator_deps')")
    real.tick(1, low=148.10)
    assert real.status(oid) == PENDING


def test_a_revocation_does_not_hide_the_dependencies(real):
    oid, version, _, _ = placed_using(real)
    approvals_store.append_revocation(real.conn, "sma", content_of(version), now=at(50))
    _force_disable(real)
    real.tick(1, low=148.10)
    assert real.status(oid) == CANCELLED


def test_the_latest_approval_of_the_same_content_is_read(real):
    oid, version, aid, _ = placed_using(real)
    _stamp(real, aid, {})
    later = real.world.approve("sma", version, 40)
    _stamp(real, later, {"fast": {"plugin": IND}})
    _force_disable(real)
    real.tick(1, low=148.10)
    assert real.status(oid) == CANCELLED


def _dangle(real, name):
    (real.root / name).unlink()
    (real.root / name).symlink_to("nowhere")


def test_an_unconfirmed_indicator_neither_cancels_nor_fills_and_recovers(real):
    oid, _, _, ind = placed_using(real)
    _dangle(real, IND)
    real.tick(1, low=148.10)
    assert real.status(oid) == PENDING and order_protection.get(real.conn, oid) is None
    real.world.link(IND, ind)
    real.tick(2, low=148.10)
    assert real.status(oid)[0] == "open"


def test_a_busy_indicator_lock_is_not_waited_for(real):
    oid, *_ = placed_using(real)
    _force_disable(real)
    held, release = threading.Event(), threading.Event()

    def hold():
        with switch._plugin_locks(real.root, {IND}):
            held.set()
            release.wait(5)

    other = threading.Thread(target=hold, daemon=True)
    other.start()
    assert held.wait(5)
    real.tick(1, low=148.10)
    release.set()
    other.join(10)
    assert real.status(oid) == PENDING
    real.tick(2)
    assert real.status(oid) == CANCELLED


@pytest.mark.parametrize("own", ["deployed", "unknown"])
@pytest.mark.parametrize("second,expected", [
    ("deployed", "cancelled"), ("unknown", "cancelled")])
def test_one_stopped_indicator_is_enough(w, own, second, expected):
    oid = w.limit("sma")
    w.sched.indicator_deps = lambda name, content_hash: frozenset({"a", "b"})
    w.answer.update(sma=own, a=second, b="stopped")
    w.tick(T + M)
    assert w.row(oid)["status"] == expected


@pytest.mark.parametrize("own,used", [
    ("unknown", "deployed"), ("deployed", "unknown")])
def test_any_unconfirmed_part_holds_the_limit(w, own, used):
    oid = w.limit("sma")
    w.sched.indicator_deps = lambda name, content_hash: frozenset({"a"})
    w.answer.update(sma=own, a=used)
    w.add(T + M, 148.3, low=148.1)
    w.tick(T + 3 * M)
    assert w.row(oid)["status"] == "pending_fill" and w.mark(oid) is None


@pytest.mark.parametrize("second,expected", [
    ("own", "pending_fill"), (IND, "cancelled")])
def test_two_strategies_are_stopped_through_indicators_only_together(
        real, second, expected):
    oid, _, _, ind = placed_using(real)
    if second == IND:
        _using(real, ind, name=OTHER, tag="o", minute=3)
    else:
        real.strategy(OTHER, "o")
    _second_strategy(real, oid, OTHER)
    # 2 つ目の採否の signal は hash が "x" なので、同じ依存の承認の記録を足す
    aid = approvals_store.create(real.conn, "plugin", {
        "name": OTHER, "content_hash": "x",
        "indicator_deps": {"fast": {"plugin": IND}} if second == IND else {}}, at(5))
    approvals_store.apply_decision(real.conn, aid, "approved", decided_by="human",
                                   now=at(5))
    _force_disable(real)
    real.tick(1)
    assert real.status(oid)[0] == expected


def test_each_name_is_looked_at_once_a_tick_and_dependencies_are_remembered(w):
    for name in ("sma", "other", "sma"):
        w.limit(name)
    seen, read = [], []

    def standing(name):
        seen.append(name)
        return "deployed"

    def deps(name, content_hash):
        read.append(name)
        return None if name == "other" else frozenset({"shared", "sma"})

    w.sched.strategy_standing = standing
    w.sched.indicator_deps = deps
    w.tick(T + M)
    assert sorted(seen) == ["other", "shared", "sma"]
    w.tick(T + 2 * M)
    assert read.count("sma") == 1 and read.count("other") == 2
