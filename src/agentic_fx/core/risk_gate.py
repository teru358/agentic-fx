"""Risk Gate — 全ルールを決定論的に検証 (設計書 §5)。1 つでも違反すれば却下。"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

from agentic_fx.config import RiskSettings
from agentic_fx.core.contracts import (
    Action, ConversionRate, Direction, EntryType, Horizon, InstrumentSpec,
    Quote, TradeIntent,
)
from agentic_fx.core.market_hours import is_friday_after
from agentic_fx.core.sizing import (
    SPREAD_CONFIGURED, SizeResult, SizingError, compute_size, effective_spread,
    fill_sides, with_spread)
from agentic_fx.core.accounting import drawdown_kill_reached, drawdown_pct
from agentic_fx.core.paper_dd import DDPolicy
from agentic_fx.core.timeutil import as_utc


@dataclass(frozen=True, slots=True)
class GateContext:
    quote: Quote
    spec: InstrumentSpec
    equity: float
    hwm: float
    daily_start_equity: float | None
    open_position_count: int      # 未約定指値・送信中・クローズ中を含む
    existing_risk_account: float  # 上記の予約リスクを含む。口座通貨建て
                                  # (ペア毎に換算済みで加算済み — 設計書 §5)
    existing_notional_account: float  # 口座通貨建て (同上)
    kill_switch_latched: bool
    has_unresolved_unknown: bool  # *_unknown が 1 件でもあれば新規 open 不可
    now: datetime
    account_currency: str
    # 設計書 §5「口座通貨と換算」: quote_to_account は spec.quote_currency→
    # account_currency (loss_per_lot・total risk の換算に使う)。
    # base_to_account は spec.base_currency→account_currency (notional の
    # 換算に使う、price は掛けない)。1 回の gate 評価内でスナップショット
    # 固定 (呼び出し側が同一サイクル内で使い回す)。
    quote_to_account: ConversionRate
    base_to_account: ConversionRate
    # None means that this gate invocation is outside the live econ-window
    # decision path (for example backtests and signal accept).
    econ_window_in_window: bool | None = None
    econ_window_event_ids: tuple[int, ...] = ()
    # RECORD_ONLY (paper) は DD・ラッチを拒否理由にしない。既定は止める側。
    dd_policy: DDPolicy = DDPolicy.LATCH


def _validate_context(intent: TradeIntent, ctx: GateContext) -> list[str]:
    """gate 入力自体の健全性 (NaN/Inf/不正 quote は fail closed — 設計書 §5)。"""
    reasons: list[str] = []
    numbers = [ctx.quote.bid, ctx.quote.ask, ctx.equity, ctx.hwm,
               ctx.existing_risk_account, ctx.existing_notional_account]
    if any(not math.isfinite(v) for v in numbers) or ctx.equity <= 0 \
            or ctx.quote.bid <= 0 or ctx.quote.bid > ctx.quote.ask:
        reasons.append("invalid context data (fail closed)")
    observed = ctx.quote.observed_spread
    if observed is not None and not (math.isfinite(observed) and observed >= 0):
        reasons.append("invalid context data (fail closed): observed_spread")
    if intent.pair != ctx.quote.symbol or intent.pair != ctx.spec.symbol:
        reasons.append(f"symbol mismatch: intent={intent.pair} "
                       f"quote={ctx.quote.symbol} spec={ctx.spec.symbol}")
    if ctx.has_unresolved_unknown:
        reasons.append("unresolved unknown orders exist (新規発注停止)")
    if ctx.daily_start_equity is not None and not valid_daily_base(ctx.daily_start_equity):
        reasons.append("invalid context data (fail closed): "
                       "daily_start_equity must be finite and positive")
    if ctx.hwm <= 0:
        reasons.append("invalid context data (fail closed): hwm must be > 0")
    if ctx.existing_risk_account < 0 or ctx.existing_notional_account < 0:
        reasons.append("invalid context data (fail closed): "
                       "existing_risk_account/existing_notional_account must "
                       "be >= 0")
    # 換算レートの構造的検証 (設計書 §5 codex 指摘 D-I2): base/quote の
    # 取り違えを ConversionRate のラベルで検出する (数値の偶然の一致に
    # 頼らない)。鮮度・skew 自体は取得時 (to_account_rate) に検証済み。
    for label, rate, expected_from in (
            ("quote_to_account", ctx.quote_to_account, ctx.spec.quote_currency),
            ("base_to_account", ctx.base_to_account, ctx.spec.base_currency)):
        if (rate is None or rate.from_ccy != expected_from
                or rate.to_ccy != ctx.account_currency
                or not math.isfinite(rate.value) or rate.value <= 0):
            reasons.append(
                f"invalid context data (fail closed): {label} must convert "
                f"{expected_from}->{ctx.account_currency} with a finite "
                f"positive value")
    try:
        as_utc(ctx.now)
    except ValueError:
        reasons.append("invalid context data (fail closed): "
                       "now must be timezone-aware")
    for name, v in (("stop_loss", intent.stop_loss),
                    ("take_profit", intent.take_profit),
                    ("limit_price", intent.limit_price),
                    ("ref_price", intent.ref_price)):
        if v is not None and (not math.isfinite(v) or v <= 0):
            reasons.append(f"invalid context data (fail closed): "
                           f"{name} must be finite and positive")
    # レビュー修正 (codex 7): TradeIntent は公開契約として stop_loss=None を
    # 許容するが、open の評価は SL 必須。ここで検証せず後段の `sl < entry`
    # まで進むと TypeError になる (from_llm_dict 経由なら SL 必須のため実運用
    # では到達しないが、防御的に検証する)。
    if intent.action is Action.OPEN and intent.stop_loss is None:
        reasons.append("invalid context data (fail closed): "
                       "stop_loss is required for open")
    return reasons


@dataclass(frozen=True, slots=True)
class GateResult:
    accepted: bool
    reasons: list[str]
    size: SizeResult | None
    entry_price: float | None
    econ_window_rejected: bool = False
    # 検査に使った spread (価格単位) と出所
    spread: float = 0.0
    spread_source: str = SPREAD_CONFIGURED


def valid_daily_base(base: float) -> bool:
    return math.isfinite(base) and base > 0


def daily_loss_reasons(base: float | None, equity: float, risk: RiskSettings) -> list[str]:
    if base is None:
        return ["daily start equity unknown (fail closed)"]
    if not valid_daily_base(base):
        return ["invalid context data (fail closed): "
                "daily_start_equity must be finite and positive"]
    if not math.isfinite(equity) or equity <= 0:
        return ["invalid context data (fail closed)"]
    loss = (base - equity) / base * 100
    if loss >= risk.daily_loss_limit_pct:
        return [f"daily loss {loss:.2f}% >= {risk.daily_loss_limit_pct}%"]
    return []


def friday_cutoff(horizon: Horizon, at: datetime, risk: RiskSettings) -> bool:
    return horizon is Horizon.SWING and is_friday_after(at, risk.friday_swing_cutoff_ny)


def entry_reasons(*, pair: str, direction: Direction, entry: float, sl: float,
                  tp: float | None, spec: InstrumentSpec, risk: RiskSettings,
                  spread: float) -> list[str]:
    reasons: list[str] = []
    rule = risk.pair_rules.get(pair)
    if tp is None:
        reasons.append("take_profit required (RR rule)")
    if direction is Direction.LONG:
        if not (sl < entry):
            reasons.append("stop-loss side invalid (long requires SL < entry)")
        if tp is not None and not (entry < tp):
            reasons.append("take-profit side invalid (long requires entry < TP)")
    else:
        if not (sl > entry):
            reasons.append("stop-loss side invalid (short requires SL > entry)")
        if tp is not None and not (entry > tp):
            reasons.append("take-profit side invalid (short requires entry > TP)")

    if rule is None:
        reasons.append(f"pair_rules missing for {pair}")
    else:
        dist_pips = abs(entry - sl) / spec.pip_size
        if not (rule.sl_distance_min_pips <= dist_pips
                <= rule.sl_distance_max_pips):
            reasons.append(
                f"sl distance {dist_pips:.1f}pips outside "
                f"[{rule.sl_distance_min_pips}, {rule.sl_distance_max_pips}]")

    # RR (spread 込み)
    if tp is not None and abs(entry - sl) > 0:
        rr = (abs(tp - entry) - spread) / (abs(entry - sl) + spread)
        if rr < risk.rr_min:
            reasons.append(f"rr {rr:.2f} < {risk.rr_min}")

    return reasons


def evaluate(intent: TradeIntent, ctx: GateContext,
             risk: RiskSettings) -> GateResult:
    if intent.action is not Action.OPEN:
        raise ValueError("gate は open のみ対象")
    reasons = _validate_context(intent, ctx)
    if reasons:
        # 入力が信頼できないので以降の評価はしない (fail closed)
        return GateResult(accepted=False, reasons=reasons, size=None,
                          entry_price=None)
    econ_window_rejected = ctx.econ_window_in_window is True
    if econ_window_rejected:
        reason = "economic event avoidance window active"
        if ctx.econ_window_event_ids:
            ids = ",".join(str(event_id)
                            for event_id in ctx.econ_window_event_ids)
            reason += f" (event ids: {ids})"
        reasons.append(reason)
    # entry 価格
    if intent.entry_type is EntryType.MARKET:
        is_long = intent.direction is Direction.LONG
        bid, ask = fill_sides(ctx.quote, risk.pair_rules.get(intent.pair), ctx.spec)
        entry = ask if is_long else bid
        # 同じ気配で判断と約定を行う経路では参照価格を省略する。
        if intent.ref_price is not None:
            # 参照価格は気配そのものなので、足した費用を含めずに比べる
            quoted = ctx.quote.ask if is_long else ctx.quote.bid
            slippage_pct = abs(quoted - intent.ref_price) / intent.ref_price * 100
            if slippage_pct > risk.max_slippage_pct:
                reasons.append(f"slippage {slippage_pct:.3f}% > "
                               f"{risk.max_slippage_pct}%")
    else:
        entry = intent.limit_price
        mid = (ctx.quote.bid + ctx.quote.ask) / 2
        if abs(entry - mid) / mid * 100 > risk.limit_deviation_pct:
            reasons.append(
                f"limit deviation {abs(entry - mid) / mid * 100:.2f}% > "
                f"{risk.limit_deviation_pct}%")
        if intent.expires_in_h is None or intent.expires_in_h <= 0 or \
                intent.expires_in_h > risk.limit_expiry_max_h:
            reasons.append(f"expiry {intent.expires_in_h}h > "
                           f"{risk.limit_expiry_max_h}h")

    sl, tp = intent.stop_loss, intent.take_profit
    # RR・数量・総リスクの新規分に同じ値を使う
    spread, spread_source = effective_spread(
        ctx.quote, risk.pair_rules.get(intent.pair), ctx.spec)

    def noted(reason: str) -> str:
        return with_spread(reason, spread, spread_source, ctx.spec)

    reasons.extend(
        noted(r) if r.startswith("rr ") else r
        for r in entry_reasons(pair=intent.pair, direction=intent.direction,
                               entry=entry, sl=sl, tp=tp, spec=ctx.spec,
                               risk=risk, spread=spread))

    # kill switch (ラッチ・現在 DD は独立に判定し、両方該当時は両方を列挙する)
    latch_policy = ctx.dd_policy is DDPolicy.LATCH
    if latch_policy and ctx.kill_switch_latched:
        reasons.append("kill switch latched")
    if latch_policy and drawdown_kill_reached(
            ctx.equity, ctx.hwm, risk.drawdown_kill_pct):
        reasons.append(
            f"kill switch: drawdown {drawdown_pct(ctx.equity, ctx.hwm):.2f}% "
            f">= {risk.drawdown_kill_pct}%")

    reasons.extend(daily_loss_reasons(ctx.daily_start_equity, ctx.equity, risk))

    # ポジション枠 (未約定指値込み)
    if ctx.open_position_count >= risk.max_positions:
        reasons.append(f"max positions {ctx.open_position_count} >= "
                       f"{risk.max_positions}")

    # 金曜 swing cutoff
    if friday_cutoff(intent.horizon, ctx.now, risk):
        reasons.append("friday swing cutoff")

    # sizing (fail closed) + 総リスク・レバレッジ
    size: SizeResult | None = None
    try:
        size = compute_size(equity=ctx.equity, entry_price=entry,
                            stop_loss=sl, horizon=intent.horizon,
                            pair=intent.pair, spec=ctx.spec, risk=risk,
                            account_currency=ctx.account_currency,
                            quote_to_account=ctx.quote_to_account,
                            spread=spread)
    except SizingError as e:
        reasons.append(noted(f"sizing failed: {e}"))
    if size is not None:
        # total risk は size.loss_per_lot が既に口座通貨建て (compute_size が
        # quote_to_account で換算済み) なので、そのまま加算する。
        total = ctx.existing_risk_account + size.quantity * size.loss_per_lot
        cap = ctx.equity * risk.max_total_risk_pct / 100
        if total > cap:
            reasons.append(noted(f"total risk {total:.0f} > cap {cap:.0f}"))
        # notional (レバレッジ判定の分子) はベース通貨の想定元本
        # (qty × contract_size、price は掛けない) を base_to_account で
        # 口座通貨へ換算する (設計書 §5)。
        notional = ctx.existing_notional_account \
            + size.quantity * ctx.spec.contract_size * ctx.base_to_account.value
        if notional / ctx.equity > risk.max_leverage:
            reasons.append(
                f"leverage {notional / ctx.equity:.1f}x > {risk.max_leverage}x")

    accepted = not reasons
    return GateResult(accepted=accepted, reasons=reasons,
                      size=size if accepted else None, entry_price=entry,
                      econ_window_rejected=econ_window_rejected,
                      spread=spread, spread_source=spread_source)
