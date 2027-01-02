"""compute_metrics のテスト (プラン 6 Task 8)。

上書き節 A (task-8-brief.md, コントローラ照合 2026-08-01) の入力契約:
- BacktestResult.orders は orders テーブルの生行 dict (status/realized_pnl/
  stop_loss/avg_fill_price/quantity/pair)。closed 判定は status=="closed"。
- fail closed: closed 行で realized_pnl/stop_loss/avg_fill_price/quantity
  が欠損、あるいはリスク額 0 (avg_fill_price==stop_loss) は ValueError。
- avg_r のリスク額 = abs(avg_fill_price - stop_loss) * quantity *
  contract_size (USDJPY は 100_000)。
"""
from __future__ import annotations

import pytest

from agentic_fx.backtest.metrics import (
    METRIC_KEYS, PUBLIC_METRIC_KEYS, compute_metrics, sample_floor)

# 新しい結果が返す key (旧規則の kill_switch_latches は読むだけ)
_NEW_KEYS = PUBLIC_METRIC_KEYS - {"kill_switch_latches"}
from agentic_fx.backtest.runner import BacktestResult

from tests.backtest.factories import H


def _closed_row(pnl: float, *, avg_fill_price=148.0, stop_loss=147.8,
                quantity=0.1, pair="USDJPY", id_=1) -> dict:
    return {
        "id": id_,
        "status": "closed",
        "realized_pnl": pnl,
        "avg_fill_price": avg_fill_price,
        "stop_loss": stop_loss,
        "quantity": quantity,
        "pair": pair,
    }


def _result_with_closed(pnls: list[float], *, equity_curve=None,
                        fallback_spread_used=False,
                        dd_trips=0) -> BacktestResult:
    orders = [_closed_row(p, id_=i) for i, p in enumerate(pnls)]
    curve = equity_curve if equity_curve is not None else [
        (H.isoformat(), 1_000_000.0)]
    result = BacktestResult(
        orders=orders, equity_curve=curve, start=H, end=H,
        source="dukascopy", fallback_spread_used=fallback_spread_used, account_currency="JPY")
    result.dd_trips = dd_trips
    return result


def test_metrics_basic_and_evaluable_threshold():
    res = _result_with_closed(pnls=[+100.0] * 20 + [-50.0] * 10)
    m = compute_metrics(res)
    assert m["trades"] == 30 and m["evaluable"] is True
    assert abs(m["pf"] - (2000.0 / 500.0)) < 1e-9

    m2 = compute_metrics(_result_with_closed(pnls=[+100.0] * 29))
    assert m2["evaluable"] is False


def test_zero_trades_returns_none_metrics_but_not_evaluable():
    res = BacktestResult(
        orders=[], equity_curve=[(H.isoformat(), 1_000_000.0)], start=H,
        end=H, source="dukascopy", fallback_spread_used=True, account_currency="JPY")
    m = compute_metrics(res)
    assert m == {
        "trades": 0, "pf": None, "win_rate": None, "avg_r": None,
        "total_pnl": 0.0, "max_drawdown": 0.0, "evaluable": False,
        "fallback_spread_used": True, "dd_trips": 0, "replay_rules": 7,
        "eval_bars": 0,
        # 最初の判断の時刻が無いので、期間と偏りは分からない
        "eval_days": None, "month_blocks": None, "month_blocks_active": None,
        "month_blocks_peak": None,
        "spread_fallback_bars": 0, "spread_configured_bars": 0, "spread_observed_bars": 0,
        "spread_fallback_runs": 0, "spread_fallback_first_at": None,
        "spread_fallback_last_at": None, "spread_configured_pips": None,
    }


def test_dd_trips_and_replay_rules_are_exposed_for_nonzero_trades():
    m = compute_metrics(_result_with_closed([100.0], dd_trips=2))
    assert m["dd_trips"] == 2 and m["replay_rules"] == 7
    assert "kill_switch_latches" not in m


def test_metric_keys_allow_old_and_new_keys():
    assert {"kill_switch_latches", "dd_trips", "replay_rules"} <= METRIC_KEYS


def test_pf_none_when_no_losses():
    res = _result_with_closed(pnls=[+100.0] * 30)
    m = compute_metrics(res)
    assert m["pf"] is None
    assert m["win_rate"] == 1.0


def test_pf_zero_when_no_profit_but_losses_exist():
    res = _result_with_closed(pnls=[-10.0] * 30)
    m = compute_metrics(res)
    assert m["pf"] == 0.0
    assert m["win_rate"] == 0.0


def test_zero_pnl_trade_not_counted_as_win():
    res = _result_with_closed(pnls=[0.0] * 30)
    m = compute_metrics(res)
    assert m["win_rate"] == 0.0


def test_only_closed_orders_counted():
    orders = [_closed_row(100.0, id_=1),
              {"id": 2, "status": "open", "realized_pnl": None,
               "avg_fill_price": None, "stop_loss": None, "quantity": None,
               "pair": "USDJPY"}]
    res = BacktestResult(
        orders=orders, equity_curve=[(H.isoformat(), 1_000_000.0)], start=H,
        end=H, source="dukascopy", fallback_spread_used=False, account_currency="JPY")
    m = compute_metrics(res)
    assert m["trades"] == 1


def test_avg_r_uses_contract_size():
    # risk_price=0.2, quantity=0.1, contract_size=100_000 -> risk_amount=2000
    row = _closed_row(1000.0, avg_fill_price=148.0, stop_loss=147.8,
                      quantity=0.1)
    res = BacktestResult(
        orders=[row], equity_curve=[(H.isoformat(), 1_000_000.0)], start=H,
        end=H, source="dukascopy", fallback_spread_used=False, account_currency="JPY")
    m = compute_metrics(res)
    assert abs(m["avg_r"] - 0.5) < 1e-9


def test_max_drawdown_from_equity_curve():
    curve = [
        (H.isoformat(), 1000.0),
        (H.isoformat(), 1200.0),   # peak
        (H.isoformat(), 900.0),    # dd = (1200-900)/1200 = 0.25
        (H.isoformat(), 1100.0),
    ]
    res = _result_with_closed(pnls=[], equity_curve=curve)
    m = compute_metrics(res)
    assert abs(m["max_drawdown"] - 0.25) < 1e-9


def test_fallback_spread_used_passthrough():
    res = _result_with_closed(pnls=[100.0] * 30, fallback_spread_used=True)
    m = compute_metrics(res)
    assert m["fallback_spread_used"] is True


@pytest.mark.parametrize("field", ["realized_pnl", "stop_loss",
                                    "avg_fill_price"])
def test_fail_closed_on_missing_field(field):
    row = _closed_row(100.0)
    row[field] = None
    res = BacktestResult(
        orders=[row], equity_curve=[(H.isoformat(), 1_000_000.0)], start=H,
        end=H, source="dukascopy", fallback_spread_used=False, account_currency="JPY")
    with pytest.raises(ValueError):
        compute_metrics(res)


@pytest.mark.parametrize("quantity", [None, 0])
def test_fail_closed_on_invalid_quantity(quantity):
    row = _closed_row(100.0)
    row["quantity"] = quantity
    res = BacktestResult(
        orders=[row], equity_curve=[(H.isoformat(), 1_000_000.0)], start=H,
        end=H, source="dukascopy", fallback_spread_used=False, account_currency="JPY")
    with pytest.raises(ValueError):
        compute_metrics(res)


def test_fail_closed_on_zero_risk_amount():
    row = _closed_row(100.0, avg_fill_price=148.0, stop_loss=148.0)
    res = BacktestResult(
        orders=[row], equity_curve=[(H.isoformat(), 1_000_000.0)], start=H,
        end=H, source="dukascopy", fallback_spread_used=False, account_currency="JPY")
    with pytest.raises(ValueError):
        compute_metrics(res)


def test_unknown_pair_raises_keyerror():
    row = _closed_row(100.0, pair="GBPUSD")
    res = BacktestResult(
        orders=[row], equity_curve=[(H.isoformat(), 1_000_000.0)], start=H,
        end=H, source="dukascopy", fallback_spread_used=False, account_currency="JPY")
    with pytest.raises(KeyError):
        compute_metrics(res)


# --- fix round 1 (sonnet+codex 統合裁定 2026-08-01) --------------------------


def test_metric_keys_constant_matches_returned_dict_keys():
    """METRIC_KEYS (公開ホワイトリスト定数) が実際の返却キーと一致すること。
    trades==0 分岐・trades>0 分岐の両方で確認する (F1 の白リストが漏れなく
    保護対象を覆っているかのピン留め)。"""
    zero = compute_metrics(BacktestResult(
        orders=[], equity_curve=[(H.isoformat(), 1_000_000.0)], start=H,
        end=H, source="dukascopy", fallback_spread_used=False, account_currency="JPY"))
    assert set(zero.keys()) == _NEW_KEYS

    nonzero = compute_metrics(_result_with_closed(pnls=[100.0] * 30))
    assert set(nonzero.keys()) == _NEW_KEYS


def test_avg_r_multi_trade_average_is_not_sum():
    """F3 (sonnet I-1 killer): 3 取引の avg_r を手計算で pin する。
    sum(r_multiples) への変異 (/len 削除) を検出する。"""
    rows = [
        _closed_row(1000.0, avg_fill_price=148.0, stop_loss=147.8,
                   quantity=0.1, id_=1),   # risk=2000, r=0.5
        _closed_row(-2000.0, avg_fill_price=150.0, stop_loss=149.5,
                   quantity=0.2, id_=2),   # risk=10000, r=-0.2
        _closed_row(2500.0, avg_fill_price=145.0, stop_loss=144.0,
                   quantity=0.05, id_=3),  # risk=5000, r=0.5
    ]
    res = BacktestResult(
        orders=rows, equity_curve=[(H.isoformat(), 1_000_000.0)], start=H,
        end=H, source="dukascopy", fallback_spread_used=False, account_currency="JPY")
    m = compute_metrics(res)
    expected_avg_r = (0.5 + -0.2 + 0.5) / 3
    assert abs(m["avg_r"] - expected_avg_r) < 1e-9
    # sum() への変異なら 0.8 になるはずなので、平均値との違いで確実に区別できる
    assert abs(m["avg_r"] - 0.8) > 1e-9


def test_max_drawdown_wired_through_nonzero_trades_branch():
    """F4 (sonnet I-2 killer): trades>0 の返却 dict に実際の max_drawdown
    が配線されていることを非フラットカーブで検証する (フラットカーブだと
    0.0 に固定した配線ミスと区別できない)。"""
    curve = [
        (H.isoformat(), 1000.0),
        (H.isoformat(), 1200.0),   # peak
        (H.isoformat(), 900.0),    # dd = (1200-900)/1200 = 0.25
        (H.isoformat(), 1100.0),
    ]
    res = _result_with_closed(pnls=[100.0] * 30, equity_curve=curve)
    m = compute_metrics(res)
    assert m["trades"] == 30
    assert abs(m["max_drawdown"] - 0.25) < 1e-9


def test_avg_r_short_side_uses_abs_risk_price():
    """F5 (sonnet I-3 killer): stop_loss > avg_fill_price (ショート側) でも
    リスク額は abs() で正になるため、勝ちトレードの avg_r は正の値になる
    (abs() が無いと risk_amount が負になり符号が反転する)。"""
    row = _closed_row(500.0, avg_fill_price=148.0, stop_loss=148.5,
                      quantity=0.1)  # risk=abs(148.0-148.5)*0.1*100000=5000
    res = BacktestResult(
        orders=[row], equity_curve=[(H.isoformat(), 1_000_000.0)], start=H,
        end=H, source="dukascopy", fallback_spread_used=False, account_currency="JPY")
    m = compute_metrics(res)
    assert abs(m["avg_r"] - 0.1) < 1e-9
    assert m["avg_r"] > 0


def test_fail_closed_on_negative_quantity():
    """F2 (codex Minor): 負の quantity は 0/None と同様に fail closed。"""
    row = _closed_row(100.0)
    row["quantity"] = -0.1
    res = BacktestResult(
        orders=[row], equity_curve=[(H.isoformat(), 1_000_000.0)], start=H,
        end=H, source="dukascopy", fallback_spread_used=False, account_currency="JPY")
    with pytest.raises(ValueError):
        compute_metrics(res)


def test_fail_closed_on_nan_avg_fill_price():
    """F2 (codex Minor): nan は None と同じくデータ破損として fail closed。"""
    row = _closed_row(100.0)
    row["avg_fill_price"] = float("nan")
    res = BacktestResult(
        orders=[row], equity_curve=[(H.isoformat(), 1_000_000.0)], start=H,
        end=H, source="dukascopy", fallback_spread_used=False, account_currency="JPY")
    with pytest.raises(ValueError):
        compute_metrics(res)


def test_fail_closed_on_inf_realized_pnl():
    """F2 (codex Minor): inf は非標準 JSON (json.dumps は Infinity を出力
    してしまう) の metrics 伝播を防ぐため fail closed。"""
    row = _closed_row(float("inf"))
    res = BacktestResult(
        orders=[row], equity_curve=[(H.isoformat(), 1_000_000.0)], start=H,
        end=H, source="dukascopy", fallback_spread_used=False, account_currency="JPY")
    with pytest.raises(ValueError):
        compute_metrics(res)


def test_eval_bars_is_exposed_for_zero_and_nonzero_trades():
    zero = BacktestResult(
        orders=[], equity_curve=[(H.isoformat(), 1_000_000.0)], start=H,
        end=H, source="dukascopy", fallback_spread_used=False, eval_bars=7, account_currency="JPY")
    assert compute_metrics(zero)["eval_bars"] == 7
    res = _result_with_closed([100.0])
    res.eval_bars = 1938
    m = compute_metrics(res)
    assert m["eval_bars"] == 1938 and type(m["eval_bars"]) is int


def test_metric_keys_match_compute_metrics_output_for_both_branches():
    assert set(compute_metrics(_result_with_closed([100.0]))) == _NEW_KEYS
    empty = BacktestResult(
        orders=[], equity_curve=[(H.isoformat(), 1_000_000.0)], start=H,
        end=H, source="dukascopy", fallback_spread_used=False, account_currency="JPY")
    assert set(compute_metrics(empty)) == _NEW_KEYS


@pytest.mark.parametrize("counts, ok, least, short", [
    ({"USDJPY": 40, "EURUSD": 0}, False, 0, (("EURUSD", 0),)),
    ({"USDJPY": 30, "EURUSD": 29}, False, 29, (("EURUSD", 29),)),
    ({"USDJPY": 15, "EURUSD": 15}, False, 15,
     (("USDJPY", 15), ("EURUSD", 15))),
    ({"USDJPY": 30, "EURUSD": 30}, True, 30, ()),
    ({"USDJPY": 29}, False, 29, (("USDJPY", 29),)),
    ({"USDJPY": 30}, True, 30, ()),
])
def test_sample_floor_judges_each_declared_pair(counts, ok, least, short):
    per_pair = {pair: {"trades": n} for pair, n in counts.items()}
    assert sample_floor(per_pair, list(counts)) == (ok, least, short)


def test_sample_floor_fails_without_pairs():
    assert sample_floor({"USDJPY": {"trades": 40}}, []) == (False, 0, ())


@pytest.mark.parametrize("metrics", [None, {}, {"trades": None},
                                     {"trades": True}, {"trades": "40"}])
def test_sample_floor_counts_a_pair_without_a_result_as_zero(metrics):
    per_pair = {"USDJPY": {"trades": 40}}
    if metrics is not None:
        per_pair["EURUSD"] = metrics
    assert sample_floor(per_pair, ["USDJPY", "EURUSD"]) == (
        False, 0, (("EURUSD", 0),))
