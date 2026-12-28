"""配備中の戦略の版が、動いている producer でどう扱われているかを一覧向けにする。"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping

from agentic_fx.plugin.signal_producer import EvaluationStatus
from agentic_fx.tools import plugin_loader


class StrategyEvaluation:
    """``loaded`` は producer に渡した戦略の版と通貨、``excluded`` は起動時に外した版と
    理由の固定語。どちらも起動後は変わらない。"""

    def __init__(self, status_of: Callable[[str, str, str], EvaluationStatus | None], *,
                 loaded: Mapping[tuple[str, str], tuple[str, ...]],
                 excluded: Mapping[tuple[str, str], str]) -> None:
        self._status_of = status_of
        self._loaded = dict(loaded)
        self._excluded = dict(excluded)

    def describe(self, conn: sqlite3.Connection, name: str, content_hash: str) -> dict:
        key = (name, content_hash)
        pairs = self._loaded.get(key)
        if pairs is not None:
            return {"state": "loaded",
                    "pairs": [self._pair(name, content_hash, pair) for pair in pairs]}
        if key in self._excluded:
            return {"state": "excluded_at_startup", "reason": self._excluded[key]}
        # 承認の無い版は、再起動しても読み込まれない
        if content_hash not in plugin_loader._approved_hashes_by_name(conn).get(name, ()):
            return {"state": "not_approved"}
        return {"state": "awaiting_restart"}

    def _pair(self, name: str, content_hash: str, pair: str) -> dict:
        status = self._status_of(name, content_hash, pair) or EvaluationStatus()

        def time(value):
            return None if value is None else value.isoformat()

        out = {"pair": pair,
               "state": ("blocked" if status.reason is not None else
                         "judged" if status.last_evaluated_at is not None else "not_yet"),
               "last_evaluated_at": time(status.last_evaluated_at),
               "last_bar_time": time(status.last_bar_time)}
        for field in ("reason", "detail", "required_bars", "available_bars"):
            value = getattr(status, field)
            if value is not None:
                out[field] = value
        return out
