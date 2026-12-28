"""決定論的 position sizing — 設計書 §5。数量は LLM に決めさせない。"""
from __future__ import annotations

import math
from dataclasses import dataclass

from agentic_fx.config import RiskSettings
from agentic_fx.core.contracts import (
    BID_ASK_SOURCES, Bar, ConversionRate, Horizon, InstrumentSpec, Quote,
)

SPREAD_MEASURED = "measured"
SPREAD_ESTIMATED = "estimated"
SPREAD_CONFIGURED = "configured"
# ask - bid の小数の誤差を「超過」と見ないための許容 (1 pip に対する比)
_SPREAD_TOLERANCE_PIPS = 1e-6


class SizingError(Exception):
    """算出不能・制約違反。呼び出し側は fail closed (発注しない)。"""


@dataclass(frozen=True, slots=True)
class SizeResult:
    quantity: float
    risk_amount: float
    loss_per_lot: float


def effective_spread(quote: Quote | None, rule, spec: InstrumentSpec
                     ) -> tuple[float, str]:
    """検査に使う spread (価格単位) と出所。実測と設定値の大きいほう。

    quote が None なら設定値。rule の無い pair は呼び出し先が断る。"""
    if rule is None:
        return 0.0, SPREAD_CONFIGURED
    if quote is None:
        return select_spread(None, rule, spec)
    return select_spread(quote.observed_spread, rule, spec,
                         estimate=quote.spread_estimate)


def select_spread(observed: float | None, rule, spec: InstrumentSpec, *,
                  estimate: float | None = None) -> tuple[float, str]:
    """実測 (無ければ推定値) と設定値の比較を、足と気配で共有する。"""
    configured = rule.assumed_spread_pips * spec.pip_size
    value, source = ((observed, SPREAD_MEASURED) if observed is not None
                     else (estimate, SPREAD_ESTIMATED))
    if value is not None and value - configured > spec.pip_size * _SPREAD_TOLERANCE_PIPS:
        return value, source
    return configured, SPREAD_CONFIGURED


def fill_sides(quote: Quote, rule, spec: InstrumentSpec) -> tuple[float, float]:
    """約定価格に使う (bid, ask)。中間値だけの気配は、設定値の半分ずつを両側に足す。

    rule の無い銘柄と、実際の売値・買値を持つ源の気配 (同値でも) はそのまま。"""
    if (rule is None or quote.observed_spread is not None or quote.bid != quote.ask
            or quote.source in BID_ASK_SOURCES):
        return quote.bid, quote.ask
    half = rule.assumed_spread_pips * spec.pip_size / 2
    return quote.bid - half, quote.ask + half


def exit_price(quote: Quote, direction: str, rule, spec: InstrumentSpec) -> float:
    """建玉を気配で閉じるときの価格。"""
    bid, ask = fill_sides(quote, rule, spec)
    return bid if direction == "long" else ask


def bar_spread(bar: Bar, rule, spec: InstrumentSpec, *, fallback: float = 0.0
               ) -> tuple[float, str]:
    """足に使う値。設定の無い銘柄は足の値を優先し、無ければ従来の代用値。"""
    if rule is not None:
        return select_spread(bar.spread, rule, spec, estimate=bar.spread_estimate)
    if bar.spread is not None:
        return bar.spread, SPREAD_MEASURED
    if bar.spread_estimate is not None:
        return bar.spread_estimate, SPREAD_ESTIMATED
    return fallback, SPREAD_CONFIGURED


def spread_text(spread: float, source: str, spec: InstrumentSpec) -> str:
    return f"spread {spread / spec.pip_size:.1f}pips {source}"


def with_spread(reason: str, spread: float, source: str,
                spec: InstrumentSpec) -> str:
    """実測を使ったときだけ、却下の理由に spread を足す。"""
    if source != SPREAD_MEASURED:
        return reason
    return f"{reason} ({spread_text(spread, source, spec)})"


def risk_amount_for(equity: float, horizon: Horizon, risk: RiskSettings) -> float:
    """1 取引で失ってよい額 (口座通貨)。"""
    pct = risk.risk_per_trade_pct
    if horizon is Horizon.SWING:
        pct *= risk.swing_risk_factor
    return equity * pct / 100.0


def _loss_per_lot(sl_distance: float, spec: InstrumentSpec, rate: float,
                  risk: RiskSettings, spread: float) -> float:
    # 価格由来の項 (SL 距離 + コスト) × contract はクォート通貨建てなので rate を掛ける。
    # commission_per_lot は口座通貨建て (config で明記) なので換算しない (設計書 §5)。
    return (sl_distance + spread) * spec.contract_size * rate \
        + risk.commission_per_lot


def _over_risk(quantity: float, loss_per_lot: float, risk_amount: float) -> bool:
    return not quantity * loss_per_lot <= risk_amount + 1e-6    # 非有限も超過とみなす


def exceeds_trade_risk(*, quantity: float, equity: float, entry_price: float,
                       stop_loss: float, horizon: Horizon, pair: str, spec: InstrumentSpec,
                       risk: RiskSettings, account_currency: str,
                       quote_to_account: ConversionRate, spread: float) -> bool:
    """決まっている数量の損失額が、今の equity での 1 取引の上限を超えるか。

    値が不正なら SizingError。"""
    rate = quote_to_account.value
    if (quote_to_account.from_ccy != spec.quote_currency
            or quote_to_account.to_ccy != account_currency
            or not math.isfinite(rate) or rate <= 0):
        raise SizingError("invalid quote_to_account")
    if risk.pair_rules.get(pair) is None:
        raise SizingError(f"pair_rules missing for {pair}")
    if not math.isfinite(equity) or equity <= 0 or not quantity or quantity <= 0:
        raise SizingError("equity/quantity must be positive")
    loss = _loss_per_lot(abs(entry_price - stop_loss), spec, rate, risk, spread)
    return _over_risk(quantity, loss, risk_amount_for(equity, horizon, risk))


def compute_size(*, equity: float, entry_price: float, stop_loss: float,
                 horizon: Horizon, pair: str, spec: InstrumentSpec,
                 risk: RiskSettings, account_currency: str,
                 quote_to_account: ConversionRate, spread: float) -> SizeResult:
    # Important b: None check for numeric inputs and spec
    if spec is None:
        raise SizingError("spec is None")

    for name, v in (("equity", equity), ("entry_price", entry_price),
                    ("stop_loss", stop_loss)):
        if v is None:
            raise SizingError(f"{name} is None")
        try:
            if not math.isfinite(v):
                raise SizingError(f"{name} is not finite")
        except TypeError:
            raise SizingError(f"{name} is not a valid number")

    if equity <= 0 or entry_price <= 0:
        raise SizingError("equity/entry_price must be positive")

    # Important a: Check pair and spec.symbol match
    if spec.symbol != pair:
        raise SizingError(
            f"pair '{pair}' does not match spec.symbol '{spec.symbol}'")

    for name, v in (("pip_size", spec.pip_size), ("lot_step", spec.lot_step),
                    ("contract_size", spec.contract_size),
                    ("min_lot", spec.min_lot), ("max_lot", spec.max_lot)):
        if not math.isfinite(v) or v <= 0:
            raise SizingError(f"invalid spec: {name}={v}")
    if risk.pair_rules.get(pair) is None:
        raise SizingError(f"pair_rules missing for {pair}")

    # 口座通貨換算 (設計書 §5): loss_per_lot はクォート通貨建てなので
    # quote_to_account で口座通貨へ換算する。呼び出し側が base/quote を
    # 取り違えて渡していないかを ConversionRate のラベルで構造的に検証する
    # (数値の偶然の一致に頼らない — codex 指摘 D-I2 の対策と同根)。
    if quote_to_account is None:
        raise SizingError("quote_to_account is required")
    if (quote_to_account.from_ccy != spec.quote_currency
            or quote_to_account.to_ccy != account_currency):
        raise SizingError(
            f"quote_to_account currency mismatch: expected "
            f"{spec.quote_currency}->{account_currency}, got "
            f"{quote_to_account.from_ccy}->{quote_to_account.to_ccy}")
    rate = quote_to_account.value
    if not math.isfinite(rate) or rate <= 0:
        raise SizingError(f"invalid quote_to_account rate: {rate}")

    risk_amount = risk_amount_for(equity, horizon, risk)

    sl_distance = abs(entry_price - stop_loss)
    if sl_distance <= 0:
        raise SizingError("stop-loss distance must be positive")
    loss_per_lot = _loss_per_lot(sl_distance, spec, rate, risk, spread)
    if loss_per_lot <= 0:
        raise SizingError("loss_per_lot must be positive")

    raw = risk_amount / loss_per_lot
    quantity = math.floor(raw / spec.lot_step + 1e-9) * spec.lot_step
    quantity = round(min(quantity, spec.max_lot), 8)
    if quantity < spec.min_lot:
        raise SizingError(
            f"computed quantity {quantity} below min_lot {spec.min_lot}")
    if _over_risk(quantity, loss_per_lot, risk_amount):
        raise SizingError("post-rounding risk exceeds limit")  # 防御的最終検証
    return SizeResult(quantity=quantity, risk_amount=risk_amount,
                      loss_per_lot=loss_per_lot)
