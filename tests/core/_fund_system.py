"""決済通貨 (USD) が口座通貨 (JPY) でない銘柄で、落ちて再起動する系を組む。"""
from datetime import datetime, timezone
from pathlib import Path

from agentic_fx.activity import ActivityLog, Category
from agentic_fx.config import load_settings
from agentic_fx.core.accounting import record_snapshot
from agentic_fx.core.contracts import (
    Bar, ConversionRate, InstrumentSpec, Origin, Quote, TradeIntent,
)
from agentic_fx.core.executor import Executor
from agentic_fx.core.notifier import Notifier
from agentic_fx.core.paper_broker import PaperBroker
from agentic_fx.core.paper_dd import DDPolicy
from agentic_fx.core.scheduler import Scheduler
from agentic_fx.core.supervisor import SubmitResult
from agentic_fx.datafeed.health import DataUnhealthy
from agentic_fx.store import missions, orders
from agentic_fx.store.db import GuardedConnection, connect, init_db
from agentic_fx.store.state import StateStore
from agentic_fx.core.fill_quotes import CONFIGURED_SPREAD_ONLY

NOW = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)  # 水曜
SETTINGS = load_settings(
    Path(__file__).resolve().parents[2] / "config" / "settings.yaml.example"
).model_copy(update={"pairs": ["EURUSD"]})
SPEC = InstrumentSpec("EURUSD", 0.0001, 0.01, 50.0, 0.01, 100_000,
                      base_currency="EUR", quote_currency="USD")


class Clock:
    def __init__(self, at: datetime) -> None:
        self.at = at

    def now(self) -> datetime:
        return self.at


class Crash(BaseException):
    """process が落ちたことを表す。`except Exception` は捕まえない。"""


class CrashConnection(GuardedConnection):
    crash: tuple[int, str] | None = None    # (何回目の commit か, "before" | "after")
    commits = 0

    def commit(self):
        self.commits += 1
        hit = self.crash is not None and self.commits == self.crash[0]
        if hit and self.crash[1] == "before":
            raise Crash
        super().commit()
        if hit:
            raise Crash

    def arm(self, nth: int | None = None, side: str = "before") -> None:
        self.commits = 0
        self.crash = None if nth is None else (nth, side)


class CrashBroker(PaperBroker):
    crash: tuple[str, str] | None = None    # (呼出し名, "before" | "after")
    reconcile_pending = 0

    def _call(self, name, fn, *args):
        if self.crash == (name, "before"):
            raise Crash
        result = fn(*args)
        if self.crash == (name, "after"):
            raise Crash
        return result

    def submit(self, order_row, entry_price):
        return self._call("submit", super().submit, order_row, entry_price)

    def cancel(self, order_row):
        return self._call("cancel", super().cancel, order_row)

    def close(self, order_row, price, reason):
        return self._call("close", super().close, order_row, price, reason)

    def reconcile(self, order_row):
        if self.reconcile_pending:
            self.reconcile_pending -= 1
            raise RuntimeError("reconcile unavailable")
        return super().reconcile(order_row)


class Rates:
    """USD→JPY は `usd` (None なら取れない)。"""

    def __init__(self, usd: float | None = 150.0) -> None:
        self.usd = usd

    def __call__(self, ccy, account_ccy, now, *, deadline_check=None):
        if ccy == account_ccy:
            return ConversionRate(1.0, ccy, account_ccy, (now,))
        if ccy == "EUR":
            return ConversionRate(165.0, ccy, account_ccy, (now,))
        if self.usd is None:
            raise DataUnhealthy(f"no rate for {ccy}")
        return ConversionRate(self.usd, ccy, account_ccy, (now,))


class System:
    """同じ DB file に対する 1 回分の process。"""

    def __init__(self, root: Path, *, now: datetime = NOW,
                 usd: float | None = 150.0) -> None:
        self.now, self.root = now, root
        first = not (root / "t.db").exists()
        self.conn = connect(root / "t.db", factory=CrashConnection)
        init_db(self.conn)
        if first:
            record_snapshot(self.conn, now=now, balance=1_000_000, equity=1_000_000)
        self.clock = Clock(now)
        self.rates = Rates(usd)
        self.bars: dict[str, Bar] = {}
        self.broker = CrashBroker(self.conn, SETTINGS, self.clock)
        activity = ActivityLog(root / "a.log")
        state = StateStore(root / "state.json")
        self.executor = Executor(
            dd_policy=DDPolicy.LATCH, conn=self.conn, broker=self.broker,
            settings=SETTINGS, state_store=state, activity=activity,
            notifier=Notifier(enabled=False, webhook_url=None), clock=self.clock,
            quote_fn=lambda p: Quote(p, 1.0999, 1.1001, self.now, "test", observed_spread=None),
            spec_fn=lambda p: SPEC, rate_fn=self.rates)
        self.sched = Scheduler(
            dd_policy=DDPolicy.LATCH, conn=self.conn, executor=self.executor,
            settings=SETTINGS, state_store=state, activity=activity,
            bars_fn=self.bars.get,
            on_trade_mission=lambda reason, **_: SubmitResult.accepted_with(
                None, checked_at=0.0),
            on_news_cycle=lambda: None, fill_quotes=CONFIGURED_SPREAD_ONLY, on_econ_cycle=lambda: None)

    def tick(self, now: datetime) -> None:
        self.now = now
        self.clock.at = now
        self.sched.tick(now)

    def mission(self) -> int:
        return missions.start(self.conn, "trade", "local", "m", self.now)

    def open(self, mid: int, entry_type: str = "market") -> dict:
        data = {"action": "open", "pair": "EURUSD", "direction": "long",
                "entry_type": entry_type, "horizon": "day",
                "stop_loss": 1.0950, "take_profit": 1.1100, "reasoning": "t"}
        if entry_type == "limit":
            data.update(limit_price=1.0990, expires_in="4h")
        return self.executor.handle_intent(
            TradeIntent.from_llm_dict(data, origin=Origin.SCHEDULER), mid)

    def rows(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM orders ORDER BY id")]

    def row(self, order_id: int = 1) -> dict:
        return orders.get(self.conn, order_id)

    def log(self, kind: str) -> list[str]:
        return [line for line in self.executor.activity.tail(n=500, category=Category.TRADE)
                if kind in line]

    def close_process(self) -> None:
        self.conn.close()
