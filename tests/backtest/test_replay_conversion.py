"""決済通貨が口座通貨と違う銘柄の再生は、その時点の換算用の足で損益・数量を出す。"""
import math
from datetime import timedelta

import pytest

import agentic_fx.backtest.runner as runner_module
from agentic_fx.backtest.dataset import HistoryDataset, NoHistoryError
from agentic_fx.backtest.runner import run_replay
from agentic_fx.store import ohlcv
from tests.backtest.factories import SETTINGS, WED, _conn

MARKET = {"action": "open", "pair": "EURUSD", "direction": "long",
          "entry_type": "market", "horizon": "day",
          "stop_loss": 1.0970, "take_profit": 1.1050, "reasoning": "t"}
LIMIT = {**MARKET, "entry_type": "limit", "limit_price": 1.0990,
         "expires_in": "6h", "stop_loss": 1.0960}
BALANCE = SETTINGS.backtest.initial_balance
_MINUTES = {"1m": 1, "5m": 5, "15m": 15}


def _bars(conn, symbol, interval, count, price, *, start=WED, skip=()):
    """`price(i)` は i 本目の (open, high, low, close)。`skip` の本数目は置かない。"""
    width = timedelta(minutes=_MINUTES[interval])
    ohlcv.import_history_bars(conn, [
        (symbol, interval, (start + width * i).isoformat(), *price(i), 10.0, 0.0001)
        for i in range(count) if i not in skip], source="dukascopy")


def _flat(value):
    return lambda i: (value, value, value, value)


def _once(proposal):
    fired = []

    def source(bar):
        if fired:
            return None
        fired.append(bar.ts)
        return dict(proposal)

    return source


@pytest.fixture
def journal(monkeypatch):
    lines = []
    real = runner_module._RecordingActivity.write

    def capture(self, category, event, summary, ref_id=None):
        lines.append((event, summary))
        real(self, category, event, summary, ref_id)

    monkeypatch.setattr(runner_module._RecordingActivity, "write", capture)
    return lines


def _replay(conn, proposal, *, interval="1m", end=WED + timedelta(hours=3),
            account="JPY", eval_timeframe="1h"):
    return run_replay(
        SETTINGS.model_copy(update={"account_currency": account, "pairs": ["EURUSD"]}),
        symbol="EURUSD",
        dataset=HistoryDataset("dukascopy", interval), start=WED, end=end,
        intent_source=_once(proposal), eval_timeframe=eval_timeframe,
        history_conn=conn)


def _eur(i, *, tp_from):
    if i >= tp_from:
        return (1.1000, 1.1060, 1.1000, 1.1055)
    return (1.1000, 1.1000, 1.1000, 1.1000)


def _jpy(i, *, change_at):
    value = 150.0 if i < change_at else 160.0
    return (value, value, value, value)


def _expected_quantity(entry, stop, rate):
    risk_amount = BALANCE * SETTINGS.risk.risk_per_trade_pct / 100
    spread = SETTINGS.risk.pair_rules["EURUSD"].assumed_spread_pips * 0.0001
    loss_per_lot = (abs(entry - stop) + spread) * 100_000 * rate
    return math.floor(risk_amount / loss_per_lot / 0.01 + 1e-9) * 0.01


def test_yen_quantity_and_pnl_use_the_rate_of_their_own_moment(tmp_path):
    conn = _conn(tmp_path)
    # 13:00 の判断で発注し、14:00 台の足で利確に届く。USDJPY はその間に 150 → 160
    _bars(conn, "EURUSD", "1m", 180, lambda i: _eur(i, tp_from=130))
    _bars(conn, "USDJPY", "1m", 180, lambda i: _jpy(i, change_at=90))
    result = _replay(conn, MARKET)
    (order,) = result.orders
    assert (order["status"], order["close_reason"]) == ("closed", "tp")
    entry = order["avg_fill_price"]
    assert entry == pytest.approx(1.1000, abs=0.0002)
    assert order["entry_quote_rate"] == 150.0
    assert order["quantity"] == pytest.approx(_expected_quantity(entry, 1.0970, 150.0))
    assert order["realized_pnl"] == pytest.approx(
        (order["close_price"] - entry) * order["quantity"] * 100_000 * 160.0
        - SETTINGS.risk.commission_per_lot * order["quantity"])
    assert order["realized_pnl"] > 0


def test_the_account_currency_pair_still_needs_no_conversion_bars(tmp_path):
    conn = _conn(tmp_path)
    _bars(conn, "EURUSD", "1m", 180, lambda i: _eur(i, tp_from=130))
    (order,) = _replay(conn, MARKET, account="USD").orders
    assert order["entry_quote_rate"] == 1.0
    assert order["realized_pnl"] == pytest.approx(
        (order["close_price"] - order["avg_fill_price"]) * order["quantity"] * 100_000)


def test_an_inverse_route_divides_by_the_close(tmp_path):
    conn = _conn(tmp_path)
    _bars(conn, "USDJPY", "1m", 120, _flat(150.0))
    proposal = {**MARKET, "pair": "USDJPY", "stop_loss": 149.70, "take_profit": 150.50}
    (order,) = run_replay(
        SETTINGS.model_copy(update={"account_currency": "USD"}), symbol="USDJPY",
        dataset=HistoryDataset("dukascopy", "1m"), start=WED,
        end=WED + timedelta(hours=2), intent_source=_once(proposal),
        eval_timeframe="1h", history_conn=conn).orders
    assert order["entry_quote_rate"] == pytest.approx(1 / 150.0)


@pytest.mark.parametrize("interval", ["1m", "5m", "15m"])
@pytest.mark.parametrize("proposal", [MARKET, LIMIT], ids=["market", "limit"])
def test_orders_fill_on_every_base_interval(tmp_path, interval, proposal):
    conn = _conn(tmp_path)
    per_hour = 60 // _MINUTES[interval]

    def eur(i):
        if i == 2 * per_hour:       # 14:00 の足で指値 1.0990 に届く
            return (1.1000, 1.1000, 1.0985, 1.1000)
        return (1.1000, 1.1000, 1.1000, 1.1000)

    _bars(conn, "EURUSD", interval, 4 * per_hour, eur)
    _bars(conn, "USDJPY", interval, 4 * per_hour, _flat(150.0))
    (order,) = _replay(conn, proposal, interval=interval,
                       end=WED + timedelta(hours=4)).orders
    assert order["filled_at"] is not None
    assert order["entry_quote_rate"] == 150.0




def test_a_missing_conversion_bar_refuses_the_new_order_without_reaching_back(
        tmp_path, journal):
    # 13:01 の執行が使う換算の足は 13:00 の 60 本目
    conn = _conn(tmp_path)
    _bars(conn, "EURUSD", "1m", 180, _flat(1.1000))
    _bars(conn, "USDJPY", "1m", 180, _flat(150.0), skip={60})
    assert _replay(conn, MARKET).orders == []
    assert any(event == "gate_rejected" and "bar of USDJPY" in text
               for event, text in journal)


def test_a_gap_while_holding_skips_the_valuation_and_still_closes(tmp_path):
    conn = _conn(tmp_path)
    _bars(conn, "EURUSD", "1m", 180, lambda i: _eur(i, tp_from=130))
    # 利確を判定する tick の換算の足と、その前の数本が無い
    _bars(conn, "USDJPY", "1m", 180, _flat(150.0), skip=set(range(100, 180)))
    result = _replay(conn, MARKET)
    (order,) = result.orders
    assert (order["status"], order["close_reason"]) == ("closed", "tp")
    assert result.stale_skips > 0
    assert order["realized_pnl"] == pytest.approx(
        (order["close_price"] - order["avg_fill_price"]) * order["quantity"]
        * 100_000 * 150.0)


@pytest.mark.parametrize("forming,field", [
    (61, "quantity"),        # 13:01 の執行のときに形成中の足
    (61, "entry_quote_rate"),
    (131, "realized_pnl"),   # 利確を決済する tick で形成中の足
])
def test_conversion_bars_that_are_not_finished_yet_are_not_read(tmp_path, forming, field):
    outcomes = []
    for n, later in enumerate((150.0, 500.0)):
        (tmp_path / str(n)).mkdir()
        conn = _conn(tmp_path / str(n))
        _bars(conn, "EURUSD", "1m", 180, lambda i: _eur(i, tp_from=130))
        _bars(conn, "USDJPY", "1m", 180,
              lambda i: (150.0,) * 4 if i < forming else (later,) * 4)
        (order,) = _replay(conn, MARKET).orders
        assert order["close_reason"] == "tp"
        outcomes.append(order[field])
    assert outcomes[0] == outcomes[1]


def test_a_reservation_waits_while_the_conversion_bar_is_missing(tmp_path, journal):
    conn = _conn(tmp_path)

    def eur(i):
        if i in (120, 150):     # 指値 1.0990 に届く足は 2 本
            return (1.1000, 1.1000, 1.0985, 1.1000)
        return (1.1000, 1.1000, 1.1000, 1.1000)

    _bars(conn, "EURUSD", "1m", 180, eur)
    _bars(conn, "USDJPY", "1m", 180, _flat(150.0), skip={120})
    (order,) = _replay(conn, LIMIT).orders
    assert order["filled_at"].startswith("2026-07-22T14:31")
    assert any(event == "reservation_rate_unavailable" for event, _ in journal)


@pytest.mark.parametrize("entry_type", ["market", "limit"])
def test_the_account_currency_pair_fills_on_fifteen_minute_bars(tmp_path, entry_type):
    conn = _conn(tmp_path)

    def jpy(i):
        low = 149.85 if i == 8 else 150.0
        return (150.0, 150.0, low, 150.0)

    _bars(conn, "USDJPY", "15m", 16, jpy)
    proposal = {**MARKET, "pair": "USDJPY", "entry_type": entry_type,
                "stop_loss": 149.60, "take_profit": 150.90}
    if entry_type == "limit":
        proposal |= {"limit_price": 149.90, "expires_in": "6h"}
    (order,) = run_replay(
        SETTINGS, symbol="USDJPY", dataset=HistoryDataset("dukascopy", "15m"),
        start=WED, end=WED + timedelta(hours=4), intent_source=_once(proposal),
        eval_timeframe="1h", history_conn=conn).orders
    assert order["filled_at"] is not None


@pytest.mark.parametrize("bad", [0.0, -150.0, float("inf"), None])
def test_an_unusable_conversion_price_is_not_a_rate(tmp_path, journal, bad):
    conn = _conn(tmp_path)
    _bars(conn, "EURUSD", "1m", 180, _flat(1.1000))
    _bars(conn, "USDJPY", "1m", 180, _flat(150.0))
    # 取り込みの検査を通らない値を直接置く
    conn.execute("PRAGMA ignore_check_constraints=ON")
    conn.execute("UPDATE ohlcv_history SET close=? WHERE symbol='USDJPY' AND bar_time=?",
                 (bad if bad is not None else "x",
                  (WED + timedelta(minutes=60)).isoformat()))
    conn.commit()
    assert _replay(conn, MARKET).orders == []
    assert any(event == "gate_rejected" and "invalid price for USDJPY" in text
               for event, text in journal)


def test_no_conversion_bars_at_all_is_refused_by_name(tmp_path):
    conn = _conn(tmp_path)
    _bars(conn, "EURUSD", "1m", 180, _flat(1.1000))
    with pytest.raises(NoHistoryError, match="USDJPY"):
        _replay(conn, MARKET)
