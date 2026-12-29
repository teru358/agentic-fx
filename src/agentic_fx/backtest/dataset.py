"""Validated identity of the imported price history used by a backtest."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable
from datetime import datetime, timedelta

from agentic_fx.store.ohlcv import IMPORT_SOURCES


class DatasetError(ValueError):
    """A history dataset cannot be used for replay."""


class HistorySourceUnconfiguredError(DatasetError):
    """No history source has been chosen (``backtest.eval_source`` is ``none``)."""


_WIDTHS = {"1m": timedelta(minutes=1), "5m": timedelta(minutes=5),
           "15m": timedelta(minutes=15)}
UNCONFIGURED_SOURCE = "none"
HISTORY_SOURCE_UNCONFIGURED_REASON = "history_source_unconfigured"
_CONFIGURED_OR_UNCONFIGURED_SOURCES = frozenset((*IMPORT_SOURCES, UNCONFIGURED_SOURCE))


@dataclass(frozen=True, slots=True)
class HistoryDataset:
    source: str
    base_interval: str

    def __post_init__(self) -> None:
        if self.source not in _CONFIGURED_OR_UNCONFIGURED_SOURCES:
            raise DatasetError(
                "source must be one of "
                f"{sorted(_CONFIGURED_OR_UNCONFIGURED_SOURCES)}, got {self.source!r}")
        if self.base_interval not in _WIDTHS:
            raise DatasetError(
                f"base_interval must be one of {sorted(_WIDTHS)}, "
                f"got {self.base_interval!r}")

    @property
    def width(self) -> timedelta:
        return _WIDTHS[self.base_interval]

    @property
    def unconfigured(self) -> bool:
        return self.source == UNCONFIGURED_SOURCE

    def require_configured(self) -> None:
        if self.unconfigured:
            raise HistorySourceUnconfiguredError(HISTORY_SOURCE_UNCONFIGURED_REASON)

    def as_dict(self) -> dict[str, str]:
        return {"source": self.source, "base_interval": self.base_interval}


class NoHistoryError(ValueError):
    """Requested symbol/source has no local 1m history."""


class ConversionHistoryMissingError(NoHistoryError):
    """口座通貨への換算に要る銘柄の足が無いか、評価する期間に足りない。"""

    def __init__(self, symbol: str, dataset: HistoryDataset) -> None:
        super().__init__(f"no usable {dataset.base_interval} history for conversion symbol="
                         f"{symbol!r} source={dataset.source!r}")
        self.symbol = symbol


def has_history(conn, dataset: HistoryDataset, symbol: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM ohlcv_history WHERE symbol=? AND interval=? AND source=? LIMIT 1",
        (symbol, dataset.base_interval, dataset.source)).fetchone() is not None


def require_conversion_history(conn, dataset: HistoryDataset,
                               symbols: Iterable[str]) -> None:
    """換算に要る銘柄の足が 1 本も無ければ、銘柄を名指しして断る。"""
    for symbol in symbols:
        if not has_history(conn, dataset, symbol):
            raise ConversionHistoryMissingError(symbol, dataset)


# 評価する銘柄の足のうち、同じ時刻の換算の足が無くてもよい割合。
MAX_CONVERSION_GAP_SHARE = 0.05


def require_conversion_coverage(conn, dataset: HistoryDataset, symbol: str,
                                conversion: Iterable[str], start: datetime,
                                end: datetime) -> None:
    """``[start, end)`` の `symbol` の足に、換算の足が揃っているかを見る。

    足りないまま再生すると新規がすべて拒否され、取引 0 件の成績と見分けがつかない。"""
    period = (dataset.base_interval, dataset.source, start.isoformat(), end.isoformat())
    for name in conversion:
        total, missing = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(NOT EXISTS (SELECT 1 FROM ohlcv_history c "
            "WHERE c.symbol=? AND c.interval=b.interval AND c.source=b.source "
            "AND c.bar_time=b.bar_time)), 0) FROM ohlcv_history b "
            "WHERE b.symbol=? AND b.interval=? AND b.source=? "
            "AND b.bar_time>=? AND b.bar_time<?", (name, symbol, *period)).fetchone()
        if missing > total * MAX_CONVERSION_GAP_SHARE:
            raise ConversionHistoryMissingError(name, dataset)


def literal_reference_coordinates(resolved) -> list[tuple[str, str]]:
    """Literal-symbol `(symbol, reference_timeframe)` declarations, in alias order."""
    return [(item.literal_symbol, item.timeframe) for item in resolved.items
            if item.symbol_mode == "literal" and item.literal_symbol is not None]


def reference_history_missing_error(symbol: str, timeframe: str, reason: str) -> str:
    return f"reference_history_missing({symbol}, {timeframe}, {reason})"


def missing_reference_history(conn, dataset: HistoryDataset,
                              references: Iterable[tuple[str, str]]) -> tuple[str, str, str] | None:
    """Return the first literal reference with no rows in this replay dataset.

    This deliberately tests existence only.  Gaps, stale bars and indicator
    warm-up remain strategy-level availability outcomes rather than a replay
    admission failure.
    """
    dataset.require_configured()
    for symbol, timeframe in references:
        row = conn.execute(
            "SELECT 1 FROM ohlcv_history WHERE symbol=? AND interval=? AND source=? LIMIT 1",
            (symbol, dataset.base_interval, dataset.source)).fetchone()
        if row is None:
            return symbol, timeframe, "no_rows"
    return None
