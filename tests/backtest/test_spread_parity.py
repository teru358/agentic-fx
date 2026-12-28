"""足の spread を使う決済: 本番の scheduler と再生の一致と、1 取引の損失の上限。"""
from datetime import timedelta

import pytest

from agentic_fx.backtest.dataset import HistoryDataset
from agentic_fx.backtest.replay import BarFeed
from agentic_fx.backtest.runner import run_replay
from agentic_fx.datafeed.price_provider import _SPECS
from agentic_fx.store import ohlcv, orders
from tests.backtest.factories import WED, _conn, _row_at
from tests.core.test_scheduler import SETTINGS
from tests.core.test_scheduler_protection import M, World

SPEC = _SPECS["USDJPY"]
DECIDED = WED + timedelta(hours=1)          # 最初の判断の時刻
END = WED + timedelta(hours=3)


def _history(conn, source, spread, special):
    """148.5 で横ばいの 1 分足。`special` は判断からの分 → (始値, 高値, 安値, 終値)。"""
    rows = []
    for i in range((END - WED) // M):
        o, h, low, c = special.get(i - (DECIDED - WED) // M, (148.5, 148.55, 148.45, 148.5))
        rows.append(_row_at(WED + i * M, o=o, h=h, l=low, c=c, spread=spread))
    ohlcv.import_history_bars(conn, rows, source=source)


def _replay(conn, source, intent):
    given = []

    def once(_bar):
        if given:
            return None
        given.append(1)
        return dict(intent)

    result = run_replay(
        SETTINGS, symbol="USDJPY", dataset=HistoryDataset(source, "1m"), start=WED,
        end=END, intent_source=once, eval_timeframe="1h", history_conn=conn)
    (row,) = result.orders
    return row


def _intent(direction, entry_type):
    long = direction == "long"
    intent = {"action": "open", "pair": "USDJPY", "direction": direction,
              "entry_type": entry_type, "horizon": "day", "reasoning": "bt",
              "stop_loss": 147.8 if long else 149.2,
              "take_profit": 150.5 if long else 146.5}
    if entry_type == "limit":
        intent.update(limit_price=148.2 if long else 148.8, expires_in="6h")
    return intent


TOUCH = {"long": (148.3, 148.35, 148.1, 148.15), "short": (148.7, 148.9, 148.65, 148.85)}
EXIT = {
    ("long", "sl"): (148.0, 148.05, 147.0, 147.1),
    ("long", "tp"): (149.0, 150.7, 148.95, 150.6),
    ("long", "gap"): (147.5, 147.6, 147.4, 147.5),
    ("short", "sl"): (149.0, 150.0, 148.95, 149.9),
    ("short", "tp"): (148.0, 148.05, 146.3, 146.4),
    ("short", "gap"): (149.5, 149.6, 149.4, 149.5),
}


@pytest.mark.parametrize("spread", [None, 0.04])
@pytest.mark.parametrize("source", ["mt5", "dukascopy"])
@pytest.mark.parametrize("exit_kind", ["sl", "tp", "gap"])
@pytest.mark.parametrize("direction", ["long", "short"])
def test_the_scheduler_and_the_replay_settle_the_same_order_alike(
        tmp_path, direction, exit_kind, source, spread):
    conn = _conn(tmp_path)
    _history(conn, source, spread,
             {2: TOUCH[direction], 5: EXIT[direction, exit_kind]})
    replayed = _replay(conn, source, _intent(direction, "limit"))
    assert replayed["close_reason"] == ("tp" if exit_kind == "tp" else "sl")

    (tmp_path / "live").mkdir()
    w = World(tmp_path / "live", base=DECIDED)
    w.sched.bar_source = source
    w.series = BarFeed(conn, "USDJPY", dataset=HistoryDataset(source, "1m"),
                       start=DECIDED, end=END)._ordered
    oid = orders.insert(
        w.conn, pair="USDJPY", direction=direction, entry_type="limit", horizon="day",
        status="pending_fill", now=DECIDED, quantity=replayed["quantity"],
        requested_price=replayed["requested_price"], stop_loss=replayed["stop_loss"],
        take_profit=replayed["take_profit"], expires_at=replayed["expires_at"])
    for minute in range(1, 10):
        w.tick(DECIDED + minute * M)

    live = w.row(oid)
    keys = ("status", "avg_fill_price", "close_price", "close_reason", "realized_pnl")
    assert {k: live[k] for k in keys} == {k: replayed[k] for k in keys}


@pytest.mark.parametrize("spread", [None, 0.004, 0.02, 0.04])
@pytest.mark.parametrize("source", ["mt5", "dukascopy"])
@pytest.mark.parametrize("direction", ["long", "short"])
def test_a_stop_without_a_gap_never_loses_more_than_the_check_estimated(
        tmp_path, direction, source, spread):
    """換算率は 1 (決済通貨が口座通貨)。"""
    conn = _conn(tmp_path)
    _history(conn, source, spread, {5: EXIT[direction, "sl"]})
    row = _replay(conn, source, _intent(direction, "market"))
    assert (row["close_reason"], row["close_price"]) == ("sl", row["stop_loss"])

    risk = SETTINGS.risk
    checked = max(spread or 0.0, risk.pair_rules["USDJPY"].assumed_spread_pips * SPEC.pip_size)
    # 検査の見積もり: 損切りまでの値幅 + spread、と手数料
    estimate = row["quantity"] * (
        (abs(row["avg_fill_price"] - row["stop_loss"]) + checked) * SPEC.contract_size
        + risk.commission_per_lot)
    budget = SETTINGS.backtest.initial_balance * risk.risk_per_trade_pct / 100
    assert 0 < -row["realized_pnl"] <= estimate + 1e-6
    assert -row["realized_pnl"] <= budget + 1e-6
