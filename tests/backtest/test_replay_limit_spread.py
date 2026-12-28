"""再生の指値も足の spread と設定値の大きいほうを検査し、TP で費用を重ねない。"""
from datetime import timedelta

import pytest

import agentic_fx.backtest.runner as runner_module
from agentic_fx.backtest.metrics import compute_metrics
from agentic_fx.backtest.runner import run_replay
from agentic_fx.store import ohlcv
from tests.backtest.factories import DATASET_1M, SETTINGS, WED, _conn, _row_at

LIMIT = {"action": "open", "pair": "USDJPY", "direction": "long",
         "entry_type": "limit", "horizon": "day", "limit_price": 148.20,
         "expires_in": "6h", "stop_loss": 147.80, "take_profit": 149.00,
         "reasoning": "bt"}


def _history(conn, spread):
    """1 時間ごとに、指値へ届く足と利確する足を 1 回ずつ持つ 3 時間分。"""
    rows = []
    for minute in range(4 * 60):
        hour, m = divmod(minute, 60)
        o, h, low, c = 148.5, 148.6, 148.4, 148.5
        if hour >= 1 and m in (0, 1):
            o, h, low, c = 148.4, 148.45, 148.30, 148.35
        elif hour >= 1 and m == 2:
            o, h, low, c = 148.3, 148.35, 148.10, 148.15
        elif hour >= 1 and m == 3:
            o, h, low, c = 148.9, 149.10, 148.85, 149.05
        rows.append(_row_at(WED + timedelta(minutes=minute), o=o, h=h, l=low, c=c,
                            spread=spread))
    ohlcv.import_history_bars(conn, rows, source="dukascopy")


def _run(tmp_path, monkeypatch, spread):
    calls = []
    real = runner_module.Executor

    class Counting(real):
        def __init__(self, **kwargs):
            inner = kwargs["quote_fn"]

            def quote_fn(pair):
                calls.append(pair)
                return inner(pair)

            super().__init__(**{**kwargs, "quote_fn": quote_fn})

    monkeypatch.setattr(runner_module, "Executor", Counting)
    conn = _conn(tmp_path)
    _history(conn, spread)
    result = run_replay(
        SETTINGS, symbol="USDJPY", dataset=DATASET_1M, start=WED,
        end=WED + timedelta(hours=4), intent_source=lambda bar: dict(LIMIT),
        eval_timeframe="1h", history_conn=conn)
    orders = [(o["status"], o["quantity"], o["requested_price"], o["avg_fill_price"],
               o["close_price"], o["close_reason"], o["realized_pnl"],
               o["filled_at"], o["closed_at"]) for o in result.orders]
    metrics = compute_metrics(result)
    return orders, metrics, result.fallback_spread_used, len(calls)


# 3 件とも同じ中身で、約定した時間だけが違う
EXPECTED_ORDERS = [
    ("closed", 0.12, 148.2, 148.2, 149.0, "tp", 9600.000000000136,
     f"2026-07-22T{hour}:03:00+00:00", f"2026-07-22T{hour}:04:00+00:00")
    for hour in (13, 14, 15)]
EXPECTED_METRICS = {
    "trades": 3, "pf": None, "win_rate": 1.0, "avg_r": 2.000000000000142,
    "max_drawdown": 0.0, "total_pnl": 28800.000000000407, "evaluable": False,
    "dd_trips": 0, "replay_rules": 6, "eval_bars": 3}
# 発注ごとに 1 回。指値の約定前の検査は要求しない
EXPECTED_QUOTE_CALLS = 3


@pytest.mark.parametrize("spread", [0.10, None], ids=["wide", "missing"])
def test_replay_with_limit_fills_is_pinned(tmp_path, monkeypatch, spread):
    orders, metrics, fallback, quote_calls = _run(tmp_path, monkeypatch, spread)
    if spread is None:
        assert orders == EXPECTED_ORDERS
        assert {key: metrics[key] for key in EXPECTED_METRICS} == EXPECTED_METRICS
        assert metrics['spread_fallback_bars'] == 240
    else:
        assert orders == []
        assert {key: metrics[key] for key in EXPECTED_METRICS} == {
            'trades': 0, 'pf': None, 'win_rate': None, 'avg_r': None,
            'max_drawdown': 0., 'total_pnl': 0., 'evaluable': False,
            'dd_trips': 0, 'replay_rules': 6, 'eval_bars': 3}
        assert metrics['spread_observed_bars'] == 240
    assert fallback is (spread is None)
    assert quote_calls == EXPECTED_QUOTE_CALLS


def test_replay_fills_a_limit_at_a_measured_spread_wider_than_configured(tmp_path, monkeypatch):
    orders, metrics, fallback, _ = _run(tmp_path, monkeypatch, 0.04)
    assert [o[:6] for o in orders] == [("closed", 0.11, 148.2, 148.2, 149.0, "tp")] * 3
    assert metrics["spread_observed_bars"] == 240
    assert metrics["spread_configured_bars"] == metrics["spread_fallback_bars"] == 0
    assert fallback is False
