"""候補と無条件の建玉を、同じ価格と期限で比較する。"""
from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import math
import random
import statistics
import time

import numpy as np

from agentic_fx.backtest.replay import BarFeed, quote_from_bar
from agentic_fx.backtest.runner import parse_timeframe
from agentic_fx.backtest.timeframes import ceil_to_bucket
from agentic_fx.core import market_hours, sizing
from agentic_fx.core.fx_time import NY
from agentic_fx.core.order_protection import plan_open
from agentic_fx.core.protection_reader import ProtectionReader
from agentic_fx.config import day_close_before, day_close_on_grid
from agentic_fx.core.paper_fills import day_close_deadline, price_offsets
from agentic_fx.datafeed.price_provider import _SPECS

MIN_SCORED = 30
MAX_UNSCORABLE = 0.05
MAX_SECONDS = 60
GROUPS = 5
DRAWS = 2000
MAX_EMPTY_DRAWS = 0.1


@dataclass(frozen=True)
class Proposal:
    pair: str
    decided_at: datetime
    direction: str
    entry_type: str
    stop_loss: float
    take_profit: float | None
    signal_close: float


@dataclass(frozen=True)
class _Result:
    r: float | None
    status: str
    filled: bool = False


def _score_one(p, feed, width, source, rule, spec):
    entry_at = p.decided_at + width
    bar = feed.latest_completed(entry_at)
    if bar is None or not market_hours.is_market_open(entry_at):
        return _Result(None, 'no_bar')
    if p.take_profit is None:
        return _Result(None, 'no_tp')
    spread, _ = sizing.bar_spread(bar, rule, spec)
    quote = quote_from_bar(bar, spread, source=source)
    entry = quote.ask if p.direction == 'long' else quote.bid
    if entry == p.stop_loss:
        return _Result(None, 'unscorable', bar.spread is None)
    if ((p.direction == 'long' and (entry <= p.stop_loss or entry >= p.take_profit)) or
        (p.direction == 'short' and (entry >= p.stop_loss or entry <= p.take_profit))):
        return _Result(None, 'crossed', bar.spread is None)
    order = {'direction': p.direction, 'stop_loss': p.stop_loss, 'take_profit': p.take_profit}
    before = day_close_before(rule)
    reader = ProtectionReader(conn=None, bars_from_fn=None, offsets_fn=None, width=width,
                              before_fn=lambda pair: before,
                              deadline_fn=lambda opened, now, value: day_close_deadline(opened, value))
    _, _, deadline = reader._held_times({'filled_at': entry_at.isoformat(), 'created_at': entry_at.isoformat(),
                                        'entry_type': 'market', 'horizon': 'day'}, {}, entry_at, before)
    bars = feed._ordered
    first = bisect_left(bars, entry_at, key=lambda b: b.ts)
    last = bisect_left(bars, deadline, key=lambda b: b.ts)
    # 期限後の最初の足も、始値での決済に必要。
    last = min(len(bars), last + 1)
    def offsets(b):
        return price_offsets(source, sizing.bar_spread(b, rule, spec)[0])
    action = plan_open(order, bars[first:last], width=width, offsets_fn=offsets,
                       deadline=deadline).action
    if action is None:
        return _Result(None, 'unscorable', bar.spread is None)
    r = (action.price - entry) * (1 if p.direction == 'long' else -1) / abs(entry - p.stop_loss)
    if not math.isfinite(r):
        raise ValueError('non-finite score')
    return _Result(r, 'scored', bar.spread is None)



class _ArrayFeed:
    """同じ足の価格と気配を一度だけ準備する。"""

    def __init__(self, feed, width, source, rule, spec):
        bars = feed._ordered
        self.width = width
        self.ns_width = int(width.total_seconds() * 1_000_000_000)
        self.ts = np.array([int(b.ts.timestamp() * 1_000_000_000) for b in bars], dtype=np.int64)
        self.close = np.array([b.close for b in bars])
        self.open = np.array([b.open for b in bars])
        self.high = np.array([b.high for b in bars])
        self.low = np.array([b.low for b in bars])
        offsets = [price_offsets(source, sizing.bar_spread(b, rule, spec)[0]) for b in bars]
        self.bid = np.array([o[0] for o in offsets])
        self.ask = np.array([o[1] for o in offsets])
        self.filled = np.array([b.spread is None for b in bars])
        self.calendar = {}
        self.deadlines = {}
        self.before = day_close_before(rule)

    def score(self, proposals, *, check=lambda: None):
        """`check` は走査の間もくり返し呼ばれ、送出すれば打ち切る。"""
        results = []
        for offset in range(0, len(proposals), 2048):
            check()
            results.extend(self._chunk(proposals[offset:offset+2048], check))
        return results

    def _chunk(self, proposals, check=lambda: None):
        n = len(proposals)
        if not n:
            return []
        timestamps = np.array([int(p.decided_at.timestamp() * 1_000_000_000) for p in proposals], dtype=np.int64)
        long = np.array([p.direction == 'long' for p in proposals])
        sl = np.array([p.stop_loss for p in proposals])
        tp = np.array([p.take_profit if p.take_profit is not None else np.nan for p in proposals])
        status = np.full(n, 'no_bar', dtype=object)
        r = np.full(n, np.nan)
        filled = np.zeros(n, dtype=bool)
        idx = np.searchsorted(self.ts, timestamps)
        if not len(self.ts):
            return [_Result(None, 'no_bar') for _ in proposals]
        safe = np.minimum(idx, len(self.ts)-1)
        opened = []
        deadline = []
        for p in proposals:
            at = p.decided_at + self.width
            if at not in self.calendar:
                key = market_hours.trading_date(at)
                if key not in self.deadlines:
                    self.deadlines[key] = day_close_deadline(at, self.before)
                self.calendar[at] = (market_hours.is_market_open(at),
                                     int(max(self.deadlines[key], at).timestamp() * 1_000_000_000))
            is_open, until = self.calendar[at]
            opened.append(is_open)
            deadline.append(until)
        deadline = np.array(deadline, dtype=np.int64)
        exists = (idx < len(self.ts)) & (self.ts[safe] == timestamps) & np.array(opened)
        status[exists & np.isnan(tp)] = 'no_tp'
        active = exists & ~np.isnan(tp)
        entry = self.close[safe] + np.where(long, self.ask[safe], self.bid[safe])
        filled[active] = self.filled[safe[active]]
        zero = active & (entry == sl)
        status[zero] = 'unscorable'
        crossed = active & ~zero & np.where(long, (entry <= sl) | (entry >= tp), (entry >= sl) | (entry <= tp))
        status[crossed] = 'crossed'
        active &= ~(zero | crossed)
        status[active] = 'unscorable'
        current = np.searchsorted(self.ts, timestamps + self.ns_width)
        while np.any(active):
            check()
            ids = np.flatnonzero(active)
            j = current[ids]
            available = j < len(self.ts)
            active[ids[~available]] = False
            ids, j = ids[available], j[available]
            if not len(ids):
                break
            ts = self.ts[j]
            exit_offset = np.where(long[ids], self.bid[j], self.ask[j])
            op = self.open[j] + exit_offset
            after = ts >= deadline[ids]
            eligible = ts + self.ns_width <= deadline[ids]
            slhit = eligible & np.where(long[ids], (self.low[j]+exit_offset <= sl[ids]) | (op <= sl[ids]),
                                         (self.high[j]+exit_offset >= sl[ids]) | (op >= sl[ids]))
            tphit = eligible & np.where(long[ids], self.high[j]+exit_offset >= tp[ids], self.low[j]+exit_offset <= tp[ids])
            done = after | slhit | tphit
            chosen = ids[done]
            prices = np.where(after, op, np.where(slhit, np.where(long[ids], np.minimum(op, sl[ids]), np.maximum(op, sl[ids])), tp[ids]))
            r[chosen] = (prices[done] - entry[chosen]) * np.where(long[chosen], 1, -1) / np.abs(entry[chosen] - sl[chosen])
            if not np.all(np.isfinite(r[chosen])):
                raise ValueError('non-finite score')
            status[chosen] = 'scored'
            active[chosen] = False
            current[ids] += 1
        return [_Result(float(r[i]) if status[i] == 'scored' else None, status[i], bool(filled[i])) for i in range(n)]

class MeasureAbandoned(Exception):
    """The caller stopped waiting for the measurement."""


class _TimedOut(Exception):
    pass


def _week(at):
    day = (at.astimezone(NY) - timedelta(hours=17) + timedelta(days=1)).date()
    return day - timedelta(days=day.weekday())


def _width_groups(items):
    ordered = sorted(items, key=lambda x: (x[1], x[2], x[0].decided_at))
    unique = {(x[1], x[2]) for x in ordered}
    groups = []
    if len(unique) <= GROUPS:
        for width in sorted(unique):
            groups.append((width, [x for x in ordered if (x[1], x[2]) == width]))
    else:
        for i in range(GROUPS):
            chunk = ordered[len(ordered)*i//GROUPS:len(ordered)*(i+1)//GROUPS]
            groups.append(((statistics.median(x[1] for x in chunk),
                            statistics.median(x[2] for x in chunk)), chunk))
    return groups



def _finite_result(value):
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError('non-finite result')
    if isinstance(value, dict):
        for item in value.values():
            _finite_result(item)
    elif isinstance(value, list):
        for item in value:
            _finite_result(item)
    return value


def measure_excess(proposals: Sequence[Proposal], *, history_conn, settings, dataset,
                   pairs: Sequence[str], eval_timeframe: str, start: datetime,
                   end: datetime, content_hash: str,
                   baseline_start: datetime | None = None,
                   replay_restarts: Sequence[datetime] = (),
                   pair_starts: Mapping[str, datetime] | None = None,
                   clock: Callable[[], float] = time.monotonic,
                   should_stop: Callable[[], bool] | None = None,
                   max_seconds: float = MAX_SECONDS) -> dict:
    """`replay_restarts` は、候補の再生を始め直した時刻。再生はそこから 1 本目の足を
    評価しないので、基準からも同じ足を外す。`pair_starts` は銘柄ごとの再生の始まり
    (換算の足が揃う時刻が、その銘柄の最初の足より後のことがある)。"""
    began = clock()

    def stop_check():
        if should_stop is not None and should_stop():
            raise MeasureAbandoned

    def check():
        stop_check()
        if clock() - began > max_seconds:
            raise _TimedOut
    limits = {'min_scored': MIN_SCORED, 'max_unscorable_share': MAX_UNSCORABLE,
              'timeout_seconds': max_seconds, 'width_groups': GROUPS,
              'bootstrap_draws': DRAWS, 'max_empty_draw_share': MAX_EMPTY_DRAWS}
    directions = {d: {'proposals': sum(p.direction == d for p in proposals),
                      'scored': 0, 'mean_r': None, 'baseline_r': None, 'value': None}
                  for d in ('long', 'short')}
    out = {'rules': 1, 'value': None, 'interval': None, 'proposals': len(proposals),
           'scored': 0, 'reason': None, 'skipped': {'no_bar': 0, 'no_tp': 0, 'crossed': 0},
           'unscorable_share': 0.0, 'baseline_unscorable_share': 0.0,
           'spread_filled_share': 0.0, 'by_direction': directions, 'limits': limits}
    stop_check()
    for p in proposals:
        if p.direction not in ('long', 'short'):
            raise ValueError('invalid direction')
        if not all(math.isfinite(x) for x in (p.stop_loss, p.signal_close)) or (
                p.take_profit is not None and not math.isfinite(p.take_profit)):
            raise ValueError('proposal prices must be finite')
    if any(p.entry_type != 'market' for p in proposals):
        out['reason'] = 'limit_not_scorable'
        return _finite_result(out)
    tf = parse_timeframe(eval_timeframe)
    if tf < dataset.width or tf % dataset.width:
        raise ValueError('eval_timeframe must be an integer multiple of base_interval')
    if end - start < dataset.width:
        raise ValueError('period must contain a base bar')
    if not all(day_close_on_grid(settings.risk.pair_rules.get(pair), dataset.width)
               for pair in pairs):
        raise ValueError('day_close_before_min must be a multiple of base_interval')
    stop_check()
    feeds = {pair: BarFeed(history_conn, pair, dataset=dataset, start=start, end=end - dataset.width)
             for pair in pairs}
    stop_check()
    if clock() - began > max_seconds:
        out['reason'] = 'timeout'
        return _finite_result(out)
    candidates = defaultdict(list)
    unscorable = filled = entered = 0
    for p in proposals:
        stop_check()
        if clock() - began > max_seconds:
            out['reason'] = 'timeout'
            return _finite_result(out)
        result = _score_one(p, feeds[p.pair], dataset.width, dataset.source,
                            settings.risk.pair_rules.get(p.pair), _SPECS[p.pair])
        stop_check()
        if result.status in out['skipped']:
            out['skipped'][result.status] += 1
        else:
            entered += 1
            filled += result.filled
            if result.r is None:
                unscorable += 1
            else:
                candidates[(p.pair, p.direction)].append((p, abs(p.signal_close-p.stop_loss),
                                                           abs(p.signal_close-p.take_profit), result.r))
                out['scored'] += 1
                directions[p.direction]['scored'] += 1
    stop_check()
    if clock() - began > max_seconds:
        out['reason'] = 'timeout'
        return _finite_result(out)
    out['unscorable_share'] = unscorable / entered if entered else 0.0
    out['spread_filled_share'] = filled / entered if entered else 0.0
    if out['scored'] < MIN_SCORED:
        out['reason'] = 'too_few_scored'
        return _finite_result(out)
    if out['unscorable_share'] > MAX_UNSCORABLE:
        out['reason'] = 'too_many_unscorable'
        return _finite_result(out)
    # 基準の母集団の下限。`start` は足を読む下限で、候補の signal のために窓より前へ広げられる
    since = start if baseline_start is None else baseline_start
    weeks = []
    week = _week(since)
    if baseline_start is not None:
        week = min([week] + [_week(p.decided_at + dataset.width) for p in proposals])
    last_week = max([_week(end - timedelta(microseconds=1))] +
                    [_week(p.decided_at + dataset.width) for p in proposals])
    while week <= last_week:
        weeks.append(week)
        week += timedelta(days=7)
    week_index = {w: i for i, w in enumerate(weeks)}
    all_groups = []
    arrays = {pair: _ArrayFeed(feed, dataset.width, dataset.source,
                               settings.risk.pair_rules.get(pair), _SPECS[pair])
              for pair, feed in feeds.items()}
    gaps = [(at, ceil_to_bucket(at, eval_timeframe) + tf) for at in replay_restarts]
    evaluations = {}
    for pair, feed in feeds.items():
        bars = feed._ordered
        times = []
        # 再生は通貨ごとに最初の足から始まる。週次の窓は再生ではないので、窓の始まりから数える
        first = (max(since, bars[0].ts, (pair_starts or {}).get(pair, since))
                 if bars and baseline_start is None else since)
        t = ceil_to_bucket(first, eval_timeframe) + tf
        while t + dataset.width < end:
            stop_check()
            if clock() - began > max_seconds:
                out['reason'] = 'timeout'
                return _finite_result(out)
            a = bisect_left(bars, t-tf, key=lambda b: b.ts)
            b = bisect_left(bars, t, key=lambda b: b.ts)
            if (a < b and market_hours.is_market_open(t)
                    and not any(low <= t < high for low, high in gaps)):
                times.append((t, bars[b-1].close, week_index[_week(t + dataset.width)]))
            t += tf
        evaluations[pair] = times
    base_bad = base_total = 0
    for (pair, direction), items in candidates.items():
        feed = feeds[pair]
        bars = feed._ordered
        for (sl_dist, tp_dist), members in _width_groups(items):
            cs = [0.0] * len(weeks); cn = [0] * len(weeks)
            bs = [0.0] * len(weeks); bn = [0] * len(weeks)
            for p, _, _, r in members:
                i = week_index[_week(p.decided_at + dataset.width)]
                cs[i] += r; cn[i] += 1
            sign = 1 if direction == 'long' else -1
            times = evaluations[pair]
            baseline = [Proposal(pair, t, direction, 'market', close-sign*sl_dist,
                                 close+sign*tp_dist, close) for t, close, _ in times]
            try:
                results = arrays[pair].score(baseline, check=check)
            except _TimedOut:
                out['reason'] = 'timeout'
                return _finite_result(out)
            for (_, _, i), result in zip(times, results):
                if result.status in ('scored', 'unscorable'):
                    base_total += 1
                    if result.r is None:
                        base_bad += 1
                    else:
                        bs[i] += result.r
                        bn[i] += 1
            all_groups.append((direction, cs, cn, bs, bn))
    stop_check()
    if clock() - began > max_seconds:
        out['reason'] = 'timeout'
        return _finite_result(out)
    out['baseline_unscorable_share'] = base_bad / base_total if base_total else 0.0
    if out['baseline_unscorable_share'] > MAX_UNSCORABLE or any(not sum(g[4]) for g in all_groups):
        out['reason'] = 'too_many_unscorable'
        return _finite_result(out)
    for direction in directions:
        groups = [g for g in all_groups if g[0] == direction]
        n = sum(sum(g[2]) for g in groups)
        if n:
            mean = sum(sum(g[1]) for g in groups) / n
            baseline = sum(sum(g[2]) * sum(g[3]) / sum(g[4]) for g in groups) / n
            directions[direction] |= {"scored": n, "mean_r": mean, "baseline_r": baseline,
                                      "value": mean - baseline}
    out['value'] = sum(d['value'] * d['scored'] for d in directions.values() if d['scored']) / out['scored']
    rng = random.Random(int.from_bytes(hashlib.sha256(content_hash.encode()).digest(), 'big'))
    indexes = np.array([rng.choices(range(len(weeks)), k=len(weeks)) for _ in range(DRAWS)])
    numerator = np.zeros(DRAWS)
    count = np.zeros(DRAWS, dtype=np.int64)
    valid = np.ones(DRAWS, dtype=bool)
    for _, cs, cn, bs, bn in all_groups:
        csum = np.asarray(cs)[indexes].sum(axis=1)
        n = np.asarray(cn)[indexes].sum(axis=1)
        bsum = np.asarray(bs)[indexes].sum(axis=1)
        bcount = np.asarray(bn)[indexes].sum(axis=1)
        present = n > 0
        valid &= ~present | (bcount > 0)
        numerator += csum - np.divide(n * bsum, bcount, out=np.zeros(DRAWS), where=bcount > 0)
        count += n
    draws = (numerator[valid & (count > 0)] / count[valid & (count > 0)]).tolist()
    stop_check()
    if clock() - began > max_seconds:
        out['value'] = None
        out['reason'] = 'timeout'
        return _finite_result(out)
    if DRAWS - len(draws) <= DRAWS * MAX_EMPTY_DRAWS:
        draws.sort()
        out['interval'] = [draws[int((len(draws)-1)*0.05)], draws[int((len(draws)-1)*0.95)]]
    return _finite_result(out)
