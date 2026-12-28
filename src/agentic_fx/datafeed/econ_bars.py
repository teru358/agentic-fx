"""Read-only normalization of retained 1m bars for economic observations."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

from agentic_fx.core.contracts import Bar
from agentic_fx.store import ohlcv, ohlcv_slices

_MARKER_SOURCE = "econ-normalizer"
_TOL = 1e-9


@dataclass(frozen=True, slots=True)
class NormalizedBars:
    rows: tuple[ohlcv_slices.SliceRow, ...]
    expected_rows: int
    has_markers: bool
    conflicting_minutes: tuple[datetime, ...] = ()
    invalid_minutes: tuple[datetime, ...] = ()
    missing_minutes: tuple[datetime, ...] = ()
    unrecoverable: bool = False
    reason: str | None = None
    range_start: datetime | None = None
    range_end: datetime | None = None


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("range datetime must be timezone-aware")
    return value.astimezone(timezone.utc)


def _valid(bar: Bar) -> bool:
    candidate = ohlcv_slices.SliceRow(
        bar.ts, bar.open, bar.high, bar.low, bar.close, bar.volume,
        "normalizer-validation", ohlcv_slices.QUALITY_OBSERVED)
    return ohlcv_slices.slice_row_problem(candidate) is None


def _same(left: Bar, right: Bar) -> bool:
    return all(abs(a - b) <= _TOL for a, b in zip(
        (left.open, left.high, left.low, left.close),
        (right.open, right.high, right.low, right.close)))


def _oldest(conn: sqlite3.Connection, pair: str) -> datetime | None:
    stamps = []
    for table, sources in (("ohlcv_cache", ohlcv.LIVE_SOURCES),
                           ("ohlcv_history", ohlcv.IMPORT_SOURCES)):
        for source in sources:
            row = conn.execute(
                f"SELECT MIN(bar_time) FROM {table} "
                "WHERE symbol=? AND interval='1m' AND source=?",
                (pair, source)).fetchone()
            if row and row[0]:
                stamps.append(datetime.fromisoformat(row[0]).astimezone(timezone.utc))
    return min(stamps) if stamps else None


class MissingMinutes:
    """足の無い分のうち、元から足ができなかったと言える分を見分ける。

    `ohlcv_cache` に残る最も古い 1 分足以後で、どの表にも行が無い分だけを欠けとする。
    cache は古い方から順に消すので、それより前は整理で消えた分かもしれない。履歴は途中に
    穴があり得るので根拠にしない。source が複数あれば、残り方の短い方に合わせる。
    """

    def __init__(self, conn: sqlite3.Connection, pair: str) -> None:
        self._conn, self._pair = conn, pair
        self._since: datetime | None = None
        self._read = False

    def _retained_since(self) -> datetime | None:
        """cache の source ごとの最古のうち、最も新しいもの。最初に尋ねられた時だけ読む。"""
        if not self._read:
            row = self._conn.execute(
                "SELECT MAX(oldest) FROM (SELECT MIN(bar_time) AS oldest FROM ohlcv_cache "
                "WHERE symbol=? AND interval='1m' GROUP BY source)", (self._pair,)).fetchone()
            self._since = None if row[0] is None else _utc(datetime.fromisoformat(row[0]))
            self._read = True
        return self._since

    def __call__(self, minute: datetime) -> bool:
        since = self._retained_since()
        minute = _utc(minute)
        if since is None or minute < since:
            return False
        stamp = minute.isoformat()
        return not any(self._conn.execute(
            f"SELECT 1 FROM {table} WHERE {key}=? AND interval='1m' "
            "AND bar_time=? LIMIT 1", (self._pair, stamp)).fetchone()
            for table, key in (("ohlcv_cache", "symbol"), ("ohlcv_history", "symbol"),
                               ("datafeed_late_bars", "pair")))


def normalize_1m(conn: sqlite3.Connection, pair: str, start: datetime,
                 end: datetime) -> NormalizedBars:
    """Return one observed bar or outage marker per open minute in [start,end)."""
    start, end = _utc(start), _utc(end)
    minutes = ohlcv_slices.open_minutes(start, end)
    minute_set = set(minutes)
    expected = len(minutes)
    oldest = _oldest(conn, pair)
    if oldest is None or start < oldest:
        return NormalizedBars((), expected, False, unrecoverable=True,
                              reason="range starts before retained 1m history",
                              range_start=start, range_end=end)

    by_minute: dict[datetime, list[tuple[int, str, Bar]]] = {}
    invalid: set[datetime] = set()
    for priority, (sources, loader) in enumerate((
            (sorted(ohlcv.LIVE_SOURCES), ohlcv.load_cache_bars),
            (sorted(ohlcv.IMPORT_SOURCES), ohlcv.load_history_bars))):
        for source in sources:
            bars = loader(conn, pair, "1m", source=source, since=start, until=end)
            for bar in bars:
                at = _utc(bar.ts)
                if at not in minute_set:
                    continue
                if not _valid(bar):
                    invalid.add(at)
                    continue
                by_minute.setdefault(at, []).append((priority, source, bar))

    is_missing = MissingMinutes(conn, pair)
    rows = []
    conflicts = []
    invalid_minutes = []
    missing_minutes = []
    for minute in minutes:
        values = by_minute.get(minute, [])
        conflict = (len(values) > 1 and any(
            not _same(values[0][2], value[2]) for value in values[1:]))
        mismatch = (minute in invalid or conflict)
        if not values or mismatch:
            row = ohlcv_slices.SliceRow(
                minute, None, None, None, None, None, _MARKER_SOURCE,
                ohlcv_slices.QUALITY_OUTAGE,
                "conflict" if conflict else "invalid" if minute in invalid else
                "missing" if is_missing(minute) else None)
            if conflict:
                conflicts.append(minute)
            elif minute in invalid:
                invalid_minutes.append(minute)
            elif not values:
                missing_minutes.append(minute)
            rows.append(row)
            continue
        _, source, bar = min(values, key=lambda item: (item[0], item[1]))
        row = ohlcv_slices.SliceRow(
            minute, bar.open, bar.high, bar.low, bar.close, bar.volume,
            source, ohlcv_slices.QUALITY_OBSERVED)
        rows.append(row)
    return NormalizedBars(tuple(rows), expected,
                          any(r.quality == ohlcv_slices.QUALITY_OUTAGE for r in rows),
                          tuple(conflicts), tuple(invalid_minutes),
                          tuple(missing_minutes), range_start=start, range_end=end)
