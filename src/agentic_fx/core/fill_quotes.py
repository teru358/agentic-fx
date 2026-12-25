"""指値の約定前の検査に使う気配の供給元。

Scheduler には「先取りした気配」か「設定値を使う」のどちらかを必ず渡す。再生は
気配が要らないので後者、本番は前者。前者で取れなかった pair は「気配なし」であり、
設定値には落とさない。"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from typing import Callable, Collection

from agentic_fx._safe_error import safe_error_text
from agentic_fx.core import market_hours
from agentic_fx.core.contracts import Clock, OrderStatus, Quote
from agentic_fx.store import orders

_log = logging.getLogger("agentic_fx.fill_quotes")

DeadlineCheck = Callable[[str], None]


class ConfiguredSpreadOnly:
    """気配を使わず、設定値の spread で検査する (再生)。"""


CONFIGURED_SPREAD_ONLY = ConfiguredSpreadOnly()


class PrefetchedQuotes:
    """tick の始めに core_lock の外で取った気配を、lock の中の検査へ渡す。"""

    def __init__(self, *, read_conn: sqlite3.Connection,
                 fetch: Callable[[str, DeadlineCheck], Quote],
                 deadline_factory: Callable[[], DeadlineCheck],
                 clock: Clock, monotonic_fn: Callable[[], float]) -> None:
        self._read_conn = read_conn
        self._fetch = fetch
        self._deadline_factory = deadline_factory
        self._clock = clock
        self._monotonic_fn = monotonic_fn
        self._quotes: dict[str, tuple[Quote, datetime, float]] = {}

    def prefetch(self, *, skip_pairs: Collection[str] = (),
                 skip_all: bool = False) -> None:
        """約定待ちの指値がある pair だけ、1 回ずつ取る。**core_lock の外で呼ぶ。**

        `skip_pairs` は同じ tick の足の取得に失敗した pair。例外は外へ出さない
        (保護の処理を止めない)。前の tick の気配は残さない。"""
        self._quotes = {}
        if skip_all:
            return
        try:
            pairs = sorted({row["pair"] for row in orders.list_by_status(
                self._read_conn, OrderStatus.PENDING_FILL)})
        except Exception as e:  # noqa: BLE001
            _log.warning("pending list unreadable for quote prefetch: %s",
                         safe_error_text(e))
            return
        # 閉場中は約定の判定が無く、気配も古いので取らない。待つ指値が無ければ
        # 時計も読まない (tick の時刻は 1 回だけ読む)
        if not pairs or not market_hours.is_market_open(self._clock.now()):
            return
        check = self._deadline_factory()
        quotes: dict[str, tuple[Quote, datetime, float]] = {}
        for pair in pairs:
            if pair in skip_pairs:
                continue
            try:
                check(f"quote:{pair}")
                captured_at = self._clock.now()
                captured_mono = self._monotonic_fn()
                quotes[pair] = (self._fetch(pair, check), captured_at, captured_mono)
            except Exception as e:  # noqa: BLE001 — 取れなければ約定を見送る
                _log.warning("quote prefetch failed for %s: %s", pair,
                             safe_error_text(e))
        self._quotes = quotes

    def get(self, pair: str) -> tuple[Quote, datetime, float] | None:
        """(気配, 取得を始めた時刻, そのときの単調時計)。無ければ None。"""
        return self._quotes.get(pair)
