"""Configured market-symbol membership shared by read and reference paths."""
from __future__ import annotations


def priced_pairs(settings, close_only=()) -> tuple[str, ...]:
    """価格の取得と保護の対象。新しい注文の対象は `settings.pairs` だけで、これは使わない。"""
    return tuple(dict.fromkeys([*settings.pairs, *close_only]))


def readable_symbols(settings) -> list[str]:
    """Return trading pairs followed by watch symbols, preserving settings order."""
    return [*settings.pairs, *settings.datafeed.watch_symbols]
