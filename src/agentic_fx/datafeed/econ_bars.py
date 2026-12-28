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

    1 分足の系列 (表と source) のどれか 1 つの最古から最新までの間にあり、どの表にも行が
    無い分だけを欠けとする。系列の間の穴は、整理で消えた分かもしれないので欠けにしない。
    範囲は最初に尋ねられた時に 1 回だけ読む。
    """

    def __init__(self, conn: sqlite3.Connection, pair: str) -> None:
        self._conn, self._pair = conn, pair
        self._spans: list[tuple[datetime, datetime]] | None = None

    def _read_spans(self) -> list[tuple[datetime, datetime]]:
        spans = []
        for table, sources in (("ohlcv_cache", ohlcv.LIVE_SOURCES),
                               ("ohlcv_history", ohlcv.IMPORT_SOURCES)):
            for source in sorted(sources):
                # 端は索引の並び順に探す (MIN と MAX を 1 文に書くと全部を読む)
                ends = [self._conn.execute(
                    f"SELECT bar_time FROM {table} WHERE symbol=? AND interval='1m' "
                    f"AND source=? ORDER BY bar_time {order} LIMIT 1",
                    (self._pair, source)).fetchone() for order in ("ASC", "DESC")]
                if ends[0] is not None:
                    spans.append(tuple(_utc(datetime.fromisoformat(r[0])) for r in ends))
        return spans

    def __call__(self, minute: datetime) -> bool:
        minute = _utc(minute)
        if self._spans is None:
            self._spans = self._read_spans()
        if not any(first <= minute <= last for first, last in self._spans):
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
