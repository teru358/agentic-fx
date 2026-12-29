"""戦略どうしの重なり。同じ通貨で、近い時刻に同じ向きの提案がある割合を両側から数える。

時刻は建てる足の時刻 (判断した足が閉じた時刻) の秒。比べるのは両方が評価できた区間の提案
だけで、区間は呼び出し側が渡す (提案の無い期間も区間に含める)。合否には使わない。
"""
from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from typing import Mapping, Sequence

# 前後の幅は、2 つの判断足の長いほうのこの本数分
WINDOW_BARS = 4
# どちらかの提案がこれ未満なら割合を出さない (件数は共通の区間の中で数える)
MIN_COUNT = 20


@dataclass(frozen=True)
class Series:
    """1 本の戦略の提案。`periods` は通貨ごとの評価できた区間 (両端を含む秒)、
    `proposals` は (通貨, 秒, 買い +1 | 売り -1)。"""
    bar_seconds: int
    periods: Mapping[str, Sequence[tuple[float, float]]]
    proposals: Sequence[tuple[str, int, int]]


@dataclass(frozen=True)
class Side:
    count: int
    hits: int
    long: int
    short: int


@dataclass(frozen=True)
class Overlap:
    window_seconds: int
    pairs: tuple[str, ...]
    periods: tuple[tuple[float, float], ...]     # 通貨ごとの共通区間を合わせたもの
    a: Side
    b: Side

    def rate(self, side: Side) -> float | None:
        if self.a.count < MIN_COUNT or self.b.count < MIN_COUNT:
            return None
        return side.hits / side.count

    @property
    def rank(self) -> tuple:
        """重なりの高い順に並べる鍵 (大きいほど上)。割合を出せない組は下。"""
        rates = [r for r in (self.rate(self.a), self.rate(self.b)) if r is not None]
        return (bool(rates), max(rates, default=0.0), self.a.hits + self.b.hits)


def _merge(spans) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for start, end in sorted(spans):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def _common(a, b) -> list[tuple[float, float]]:
    return _merge((max(s1, s2), min(e1, e2)) for s1, e1 in a for s2, e2 in b
                  if max(s1, s2) < min(e1, e2))


def _side(mine: list, other: Mapping, window: int) -> Side:
    hits = long = 0
    for pair, at, side in mine:
        long += side > 0
        times = other.get((pair, side), ())
        index = bisect_left(times, at - window)
        hits += index < len(times) and times[index] <= at + window
    return Side(len(mine), hits, long, len(mine) - long)


def overlap(a: Series, b: Series) -> Overlap | None:
    """共通の区間が無ければ None。"""
    spans = {}
    for pair in sorted(set(a.periods) & set(b.periods)):
        common = _common(a.periods[pair], b.periods[pair])
        if common:
            spans[pair] = common
    if not spans:
        return None
    window = WINDOW_BARS * max(a.bar_seconds, b.bar_seconds)

    def inside(series: Series) -> list:
        return [item for item in series.proposals
                if any(start <= item[1] <= end for start, end in spans.get(item[0], ()))]

    def index(items: list) -> dict:
        out: dict = {}
        for pair, at, side in items:
            out.setdefault((pair, side), []).append(at)
        for times in out.values():
            times.sort()
        return out

    mine, theirs = inside(a), inside(b)
    return Overlap(window, tuple(spans),
                   tuple(_merge(span for common in spans.values() for span in common)),
                   _side(mine, index(theirs), window), _side(theirs, index(mine), window))
