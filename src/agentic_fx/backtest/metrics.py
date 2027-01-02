"""バックテスト成績集計 (プラン 6 Task 8)。

Task 7 の ``BacktestResult`` (orders は orders テーブルの生行、equity_curve
は実現損益ベース) から成績指標を集計する。closed 注文のみを対象にする。

fail closed 方針 (上書き節 A + fix round 1 F2): closed 行の
``realized_pnl`` / ``stop_loss`` / ``avg_fill_price`` / ``quantity`` が
欠損・非有限 (nan/inf)、``quantity`` が 0 以下、決済通貨が口座通貨と違うのに
約定時の換算率が無い・0 以下・非有限、あるいは avg_r のリスク額が 0
(``avg_fill_price == stop_loss``) になるのは、実運用の risk gate
契約上あり得ないデータ破損なので黙って skip せず ``ValueError`` にする。
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Iterable, Mapping, NamedTuple

from agentic_fx.backtest.runner import BacktestResult
from agentic_fx.core.paper_broker import fill_rate, r_multiple
from agentic_fx.datafeed.price_provider import _SPECS

# §6: 30 取引未満は足切り／採用いずれの判定にも使わない。
EVALUABLE_MIN_TRADES = 30


class SampleFloor(NamedTuple):
    ok: bool
    min_trades: int
    short: "tuple[tuple[str, int], ...]"  # 足りない通貨と件数 (人向け)


def sample_floor(per_pair: Mapping[str, object],
                 pairs: Iterable[str]) -> SampleFloor:
    """宣言した通貨のそれぞれが標本数を満たすか。成績の無い通貨は 0 件と数え、
    通貨が 1 つも無ければ不合格。"""
    counts = []
    for pair in pairs:
        metrics = per_pair.get(pair)
        trades = metrics.get("trades") if isinstance(metrics, Mapping) else None
        counts.append((pair, trades if type(trades) is int else 0))
    least = min((n for _, n in counts), default=0)
    return SampleFloor(
        least >= EVALUABLE_MIN_TRADES, least,
        tuple((pair, n) for pair, n in counts if n < EVALUABLE_MIN_TRADES))


def format_short_pairs(short: "tuple[tuple[str, int], ...]") -> str:
    """人向けの記録に足す `short_pairs=...`。足りない通貨が無ければ空。"""
    if not short:
        return ""
    return " short_pairs=" + ",".join(f"{pair}:{n}" for pair, n in short)


SPREAD_COUNT_KEYS = frozenset({
    "spread_fallback_bars", "spread_configured_bars", "spread_observed_bars",
    "spread_fallback_runs",
})
SPREAD_TIME_KEYS = frozenset({"spread_fallback_first_at", "spread_fallback_last_at"})
SPREAD_METRIC_KEYS = SPREAD_COUNT_KEYS | SPREAD_TIME_KEYS | {"spread_configured_pips"}
# 評価した期間と取引の偏り。期間の長さが分かるので agent には出さない。
FREQUENCY_METRIC_KEYS = ("eval_days", "month_blocks", "month_blocks_active",
                         "month_blocks_peak")
# 人の面へ渡すときに非負の整数だけを通す key (足の数は古い成績の期間の概算に使う)
FREQUENCY_DISPLAY_KEYS = FREQUENCY_METRIC_KEYS + ("eval_bars",)
# 保存し、人の画面・承認の材料に出す key。代用の時刻は保存だけに留める。
METRIC_KEYS = frozenset({
    "trades", "pf", "win_rate", "avg_r", "max_drawdown", "total_pnl",
    "evaluable", "fallback_spread_used", "kill_switch_latches", "eval_bars",
    "dd_trips", "replay_rules", "spread_configured_pips",
}) | SPREAD_COUNT_KEYS | frozenset(FREQUENCY_METRIC_KEYS)
PUBLIC_METRIC_KEYS = METRIC_KEYS | SPREAD_TIME_KEYS
# 改善と判断の agent に見せてよい key。代用の時刻・件数と足の本数は期間の端と
# 長さが分かるので入れない。新しい key は、ここに足すまで agent には出ない。
AGENT_METRIC_KEYS = frozenset({
    "trades", "pf", "win_rate", "avg_r", "max_drawdown", "total_pnl",
    "evaluable", "fallback_spread_used", "kill_switch_latches", "dd_trips",
    "replay_rules",
})


# 成績の読み出し面 (backtest_runs) は評価した足の数も持つ (agent への応答では落とす)。
AGENT_METRIC_KEYS_WITH_EVAL_BARS = AGENT_METRIC_KEYS | {"eval_bars"}


def agent_metrics(metrics: dict) -> dict:
    return {key: value for key, value in metrics.items() if key in AGENT_METRIC_KEYS}


# 再生の規則の版。key が無い結果は最も古い規則 (DD で止めて翌日解除)。
# 2 = DD は止めずに記録のみ。
# 3 = 加えて、保護を足の時刻順に判定し、日次決済は期限に始まる足の始値で行う。
# 4 = 加えて、指値の約定の直前に資金の制約を見直す。
# 5 = 加えて、参照系列の 4 時間足・日足で、市場の休みの時間を欠けとみなさない。
# 6 = 足の spread と源別の決済側を使い、SL・TP に費用を重ねない。
# 7 = 日次決済の時刻を銘柄ごとの設定にした (既定は区切りの 15 分前)。
REPLAY_RULES = 7


def _max_drawdown(equity_curve: list[tuple[str, float]]) -> float:
    """equity_curve のピーク比ドローダウン (0.0〜1.0 想定) の最大値。

    Task 7 契約で curve は必ず先頭 seed 点を持つ (空にならない)。
    equity <= 0 のような異常値も特別扱いせずそのまま計算する
    (上書き節 A: ガード不要)。
    """
    peak = equity_curve[0][1]
    max_dd = 0.0
    for _, equity in equity_curve:
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak
        if dd > max_dd:
            max_dd = dd
    return max_dd


def _require_finite(value: float | None, field: str, order_id) -> float:
    """fix round 1 F2 (codex Minor): None だけでなく非有限値 (nan/inf) も
    fail closed する。負・0 の quantity は呼び出し側で別途弾く (符号は
    フィールドごとに意味が違うため、ここでは有限性のみを見る)。
    """
    if value is None:
        raise ValueError(
            f"closed order id={order_id!r} has {field}=None "
            "(data corruption)")
    if not math.isfinite(value):
        raise ValueError(
            f"closed order id={order_id!r} has non-finite {field}={value!r} "
            "(data corruption)")
    return value


def _closed_metrics(closed: list[dict], account_currency: str) -> tuple[float, float, float, int, list[float]]:
    """closed 行を 1 回走査して (total_pnl, gross_profit, gross_loss, wins,
    r_multiples) を出す。"""
    total_pnl = 0.0
    gross_profit = 0.0
    gross_loss = 0.0
    wins = 0
    r_multiples: list[float] = []

    for row in closed:
        order_id = row.get("id")
        pnl = _require_finite(row["realized_pnl"], "realized_pnl", order_id)
        stop_loss = _require_finite(row["stop_loss"], "stop_loss", order_id)
        avg_fill_price = _require_finite(
            row["avg_fill_price"], "avg_fill_price", order_id)
        quantity = row["quantity"]
        if quantity is None or not math.isfinite(quantity) or quantity <= 0:
            raise ValueError(
                f"closed order id={order_id!r} has invalid "
                f"quantity={quantity!r} (data corruption — must be a "
                "finite positive number)")
        risk_price = abs(avg_fill_price - stop_loss)
        if risk_price == 0:
            raise ValueError(
                f"closed order id={order_id!r} has zero risk "
                "(avg_fill_price == stop_loss — data corruption)")

        spec = _SPECS[row["pair"]]  # 未知 pair は KeyError で fail closed
        rate = _require_finite(
            fill_rate(row, spec.quote_currency, account_currency),
            "fill_quote_rate", order_id)
        if rate <= 0:
            raise ValueError(
                f"closed order id={order_id!r} has non-positive "
                f"fill_quote_rate={rate!r} (data corruption)")
        r = r_multiple(pnl, avg_fill_price=avg_fill_price, stop_loss=stop_loss,
                       quantity=quantity, contract_size=spec.contract_size,
                       quote_rate=rate)
        if r is None:
            raise ValueError(
                f"closed order id={order_id!r} has unusable risk amount "
                "(data corruption)")
        r_multiples.append(r)

        total_pnl += pnl
        if pnl > 0:
            wins += 1
            gross_profit += pnl
        elif pnl < 0:
            gross_loss += -pnl

    return total_pnl, gross_profit, gross_loss, wins, r_multiples


def _fill_time(row: Mapping[str, object]) -> datetime | None:
    value = row.get("filled_at")
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.utcoffset() is not None else None


def _frequency_metrics(result: BacktestResult, closed: list[dict]) -> dict:
    """評価した期間 ``[first_decision_at, end)`` の日数と、期間を約 1 か月ずつに
    等分した区切りごとの取引数。区切りに入れられない取引が 1 件でもあれば偏りは出さない。"""
    first = result.first_decision_at
    if first is None or result.end <= first:
        return dict.fromkeys(FREQUENCY_METRIC_KEYS)
    length = result.end - first
    day = timedelta(days=1)
    # 四捨五入を整数の計算で行う (1 か月 = 30.44 日)
    month = timedelta(days=3044)
    blocks = max(1, (length * 200 + month) // (month * 2))
    counts = [0] * blocks
    active = peak = None
    for row in closed:
        at = _fill_time(row)
        if at is None or not first <= at < result.end:
            break
        counts[(at - first) * blocks // length] += 1
    else:
        active, peak = sum(1 for n in counts if n), max(counts)
    return {"eval_days": max(1, (length + day / 2) // day), "month_blocks": blocks,
            "month_blocks_active": active, "month_blocks_peak": peak}


def compute_direction_metrics(result: BacktestResult) -> dict:
    """決済済みの取引を向きごとに集計する。"""
    output = {}
    for direction in ("long", "short"):
        closed = [row for row in result.orders
                  if row["status"] == "closed" and row["direction"] == direction]
        trades = len(closed)
        total, profit, loss, wins, multiples = _closed_metrics(closed, result.account_currency)
        output[direction] = {
            "trades": trades, "pf": profit / loss if loss else None,
            "win_rate": wins / trades if trades else None,
            "avg_r": sum(multiples) / trades if trades else None,
            "total_pnl": total, "evaluable": trades >= EVALUABLE_MIN_TRADES,
        }
    return output


def compute_metrics(result: BacktestResult) -> dict:
    """``BacktestResult`` から成績指標 dict を集計する (closed のみ)。"""
    closed = [row for row in result.orders if row["status"] == "closed"]
    trades = len(closed)
    max_drawdown = _max_drawdown(result.equity_curve)

    spread_metrics = {
        **{key: 0 for key in SPREAD_COUNT_KEYS},
        **{key: None for key in SPREAD_TIME_KEYS}, "spread_configured_pips": None,
        **result.spread_metrics,
    }
    frequency = _frequency_metrics(result, closed)
    if trades == 0:
        return {
            **spread_metrics,
            **frequency,
            "trades": 0,
            "pf": None,
            "win_rate": None,
            "avg_r": None,
            "max_drawdown": max_drawdown,
            "total_pnl": 0.0,
            "evaluable": False,
            "fallback_spread_used": result.fallback_spread_used,
            "dd_trips": result.dd_trips,
            "replay_rules": REPLAY_RULES,
            "eval_bars": result.eval_bars,
        }

    total_pnl, gross_profit, gross_loss, wins, r_multiples = _closed_metrics(
        closed, result.account_currency)

    pf = None if gross_loss == 0 else gross_profit / gross_loss
    win_rate = wins / trades
    avg_r = sum(r_multiples) / len(r_multiples)

    return {
        **spread_metrics,
        **frequency,
        "trades": trades,
        "pf": pf,
        "win_rate": win_rate,
        "avg_r": avg_r,
        "max_drawdown": max_drawdown,
        "total_pnl": total_pnl,
        "evaluable": trades >= EVALUABLE_MIN_TRADES,
        "fallback_spread_used": result.fallback_spread_used,
        "dd_trips": result.dd_trips,
        "replay_rules": REPLAY_RULES,
        "eval_bars": result.eval_bars,
    }
