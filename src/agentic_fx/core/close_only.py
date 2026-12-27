"""決済だけの通貨。終わっていない注文があるのに `settings.pairs` に無い通貨を、起動時に 1 回決める。

新しい注文・判断・戦略は `pairs` だけを使う。決済だけの通貨のうち、建玉があるか、建玉になりうる
注文がある通貨 (`priced`) は、価格の取得・監視・保護の対象に足す。未約定の指値だけの通貨は、指値を
取り消し約定も拒むので価格を求めない。注文が終わっても、次の起動までは外さない。"""
from __future__ import annotations

import logging
import math
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from agentic_fx._safe_error import safe_error_text
from agentic_fx.activity import ActivityLog, Category
from agentic_fx.core.contracts import NON_TERMINAL_STATUSES, OrderStatus, Quote
from agentic_fx.store import ohlcv_slices, orders

_log = logging.getLogger("agentic_fx.close_only")


# 約定は `PENDING_FILL` から `OPEN` まで 1 つの transaction なので、この状態に建玉は無い。
# 発注・取消し・決済の途中と結果不明は、建玉がありうるものとして扱う。
_MAY_HOLD = tuple(s for s in NON_TERMINAL_STATUSES if s != OrderStatus.PENDING_FILL)


def close_only_pairs(conn: sqlite3.Connection, settings,
                     statuses=NON_TERMINAL_STATUSES) -> tuple[str, ...]:
    held = {row["pair"] for row in orders.list_by_status(conn, *statuses)}
    return tuple(sorted(held - set(settings.pairs)))


def any_may_hold(conn: sqlite3.Connection, pairs) -> bool:
    """`pairs` のどれかに、建玉か、建玉になりうる処理中の注文があるか。"""
    return any(row["pair"] in pairs for row in orders.list_by_status(conn, *_MAY_HOLD))


class LastSpreads:
    """`pair_rules` の無い通貨の、実際の spread (価格単位)。起動時は記録の最後の値で、
    稼働中は受け取った気配で更新する。"""

    def __init__(self, known: Mapping[str, float | None]) -> None:
        self._last = dict(known)

    def get(self, pair: str) -> float | None:
        return self._last.get(pair)

    def watch(self, quote_fn: Callable[..., Quote]) -> Callable[..., Quote]:
        """`quote_fn` が返す気配を見て、対象の通貨の実測を覚える。対象が無ければそのまま返す。"""
        if not self._last:
            return quote_fn

        def quote(pair: str, *args, **kwargs) -> Quote:
            got = quote_fn(pair, *args, **kwargs)
            seen = got.observed_spread
            if pair in self._last and seen is not None and math.isfinite(seen) and seen >= 0:
                self._last[pair] = seen
            return got
        return quote


@dataclass(frozen=True, slots=True)
class CloseOnly:
    pairs: tuple[str, ...]
    # `pairs` のうち、価格を取得し監視する通貨
    priced: tuple[str, ...]
    spreads: LastSpreads
    notices: tuple[str, ...]
    # `priced` のうち、spread が分からず保護を確かめられない通貨
    unverified: tuple[str, ...] = ()


def resolve(conn: sqlite3.Connection, settings, activity: ActivityLog,
            pip_size_fn: Callable[[str], float]) -> CloseOnly:
    """決済だけの通貨を決め、activity に知らせる。`notices` は起動画面に出す文。"""
    pairs = close_only_pairs(conn, settings)
    priced = close_only_pairs(conn, settings, _MAY_HOLD) if pairs else ()
    limits_only = [pair for pair in pairs if pair not in priced]
    known: dict[str, float | None] = {}
    notices, unverified = [], []
    if priced:
        notices.append(f"決済だけの通貨: {', '.join(priced)} (pairs に無いが、建玉か処理中の注文がある。"
                       "価格の取得と保護は続け、新しい注文は断る)")
        activity.write(Category.SYSTEM, "close_only_pairs_added", notices[-1])
    if limits_only:
        notices.append(f"指値を取り消すだけの通貨: {', '.join(limits_only)} (pairs に無く、"
                       "未約定の指値だけがある。価格は取得せず、約定も新しい注文も断る)")
        activity.write(Category.SYSTEM, "close_only_limits_only", notices[-1])
    for pair in pairs:
        if pair in settings.risk.pair_rules:
            continue
        spread, cause = None, "実際の spread の記録も無い"
        try:
            pips = ohlcv_slices.latest_quoted_spread_pips(conn, pair)
            if pips is not None:
                spread = pips * pip_size_fn(pair)
        except Exception as e:  # noqa: BLE001 — 1 通貨の補助の値で、全通貨の保護の開始を止めない
            cause = f"実際の spread も復元できない ({type(e).__name__})"
            _log.warning("last spread unavailable for %s: %s", pair, safe_error_text(e))
        known[pair] = spread    # 取り消せずに残った指値のリスクにも使う
        if pair in limits_only:
            continue            # 守る建玉が無い
        if spread is None:
            unverified.append(pair)
            notices.append(f"{pair}: risk.pair_rules に設定の値が無く、{cause}。"
                           "spread 0 で計算する — 保護は未確認")
            activity.write(Category.SYSTEM, "close_only_protection_unverified",
                           notices[-1], ref_id=pair)
        else:
            notices.append(f"{pair}: risk.pair_rules に設定の値が無い。記録に残っている最後の"
                           f"実際の spread ({pips:.1f} pips) を使う")
            activity.write(Category.SYSTEM, "close_only_rule_missing", notices[-1], ref_id=pair)
    return CloseOnly(pairs, priced, LastSpreads(known), tuple(notices),
                     tuple(unverified))
