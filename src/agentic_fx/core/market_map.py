"""Pure calculations for the market map, using the FX market calendar."""
from __future__ import annotations

import math
from datetime import timedelta
from decimal import Decimal, ROUND_FLOOR

import numpy as np
import pandas as pd

from agentic_fx.core.market_hours import is_market_open, next_rollover, trading_day_start

RULES_VERSION = 1
DOLLAR_POSITION = {'EUR': 'quote', 'GBP': 'quote', 'AUD': 'quote', 'NZD': 'quote',
                   'JPY': 'base', 'CAD': 'base', 'CHF': 'base'}
_PERIODS = {'4h': 4, '24h': 24, '5d': 120}
_HOUR = pd.Timedelta(hours=1)


def _instant(value):
    value = pd.Timestamp(value)
    if pd.isna(value) or value.tzinfo is None or value.utcoffset() != timedelta(0) or value != value.floor('h'):
        raise ValueError('as_of must be an hourly UTC timestamp')
    return value.tz_convert('UTC')


def _frame(frame, end):
    if not isinstance(frame.index, pd.DatetimeIndex) or frame.index.tz is None or str(frame.index.tz) not in ('UTC', 'utc') or frame.index.hasnans:
        raise ValueError('index must contain UTC timestamps')
    frame = frame.loc[frame.index + _HOUR <= end].copy()
    if frame.index.has_duplicates or any(frame.index != frame.index.floor('h')):
        raise ValueError('duplicate or non-hourly timestamps')
    columns = ['open', 'high', 'low', 'close']
    if not set(columns).issubset(frame.columns):
        raise ValueError('missing bar columns')
    try:
        values = frame[columns].to_numpy(dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError('invalid bar values') from exc
    if not np.isfinite(values).all() or (values <= 0).any():
        raise ValueError('invalid bar values')
    if ((values[:, 2] > values[:, 1]) | (values[:, 0] < values[:, 2]) |
            (values[:, 0] > values[:, 1]) | (values[:, 3] < values[:, 2]) |
            (values[:, 3] > values[:, 1])).any():
        raise ValueError('inconsistent bar prices')
    return frame.sort_index()


def _calendar(end):
    idx = pd.date_range(end - pd.Timedelta(days=110), end - _HOUR, freq='h')
    return idx[[is_market_open(t.to_pydatetime()) for t in idx]]


def _buckets(end, hours, calendar):
    if hours == 1:
        return [[t] for t in calendar[-21:]]
    cursor = trading_day_start((end - pd.Timedelta(days=50)).to_pydatetime())
    result = []
    while pd.Timestamp(cursor) < end:
        nxt = next_rollover(cursor)
        start = pd.Timestamp(cursor)
        stop = pd.Timestamp(nxt)
        while start < stop:
            finish = min(start + pd.Timedelta(hours=hours), stop)
            if finish <= end:
                expected = calendar[(calendar >= start) & (calendar < finish)]
                if len(expected) * 2 >= (finish - start) / _HOUR and len(expected):
                    result.append(list(expected))
            start = finish
        cursor = nxt
    return result[-21:]


def _alignment(directions):
    """The common direction, or why there is none. Three flat charts are not a trend."""
    if 'unknown' in directions:
        return 'unknown'
    return directions[0] if len(set(directions)) == 1 else 'mixed'


def _trend(frame, buckets):
    if frame is None or len(buckets) < 21 or any(not frame.index.isin(bucket).sum() == len(bucket) for bucket in buckets):
        return {'flow': None, 'direction': 'unknown', 'position': None}
    closes, highs, lows = [], [], []
    for bucket in buckets:
        part = frame.loc[bucket]
        closes.append(float(part['close'].iloc[-1]))
        highs.append(float(part['high'].max()))
        lows.append(float(part['low'].min()))
    changes = np.diff(closes)
    magnitude = float(np.abs(changes).sum())
    flow = float(changes.sum() / magnitude) if magnitude else None
    direction = 'flat' if flow is None or -.3 < flow < .3 else ('up' if flow >= .3 else 'down')
    high, low = max(highs[-20:]), min(lows[-20:])
    position = (closes[-1] - low) / (high - low) * 100 if high > low else None
    return {'flow': flow, 'direction': direction, 'position': position}


def calculate_market_map(bars, as_of, symbols=()):
    """Calculate strength, synthetic crosses and trends from confirmed hourly bars.

    ``bars`` maps currency codes and optionally pair symbols to dataframes.
    ``symbols`` selects pair symbols for synthetic crosses and trend reporting.
    """
    end = _instant(as_of)
    frames, invalid = {}, {}
    for key, value in bars.items():
        try:
            frames[key] = _frame(value, end)
        except ValueError as exc:       # one broken series must not hide the others
            invalid[key] = str(exc)
    calendar = _calendar(end)
    aligned = {c: frames[c]['close'].reindex(calendar).to_numpy(dtype=float)
               for c in DOLLAR_POSITION if c in frames}
    strength, crosses = {}, {}
    for label, n in _PERIODS.items():
        raw = {'USD': 0.0}
        unknown, missing = {}, {}
        for currency, position in DOLLAR_POSITION.items():
            values = aligned.get(currency)
            if currency in invalid:
                unknown[currency] = 'invalid_bars'
            elif values is None or len(values) <= n or calendar[-1] != end - _HOUR or not np.isfinite(values[-1]):
                unknown[currency] = 'missing_end'
            elif not np.isfinite(values[-n-1]):
                unknown[currency] = 'missing_start'
            else:
                sign = 1 if position == 'quote' else -1
                raw[currency] = float(sign * (math.log(values[-1]) - math.log(values[-n-1])))
                missing[currency] = float(np.isnan(values[-n:]).sum() / n)
        average = sum(raw.values()) / len(raw)
        centered = {c: v - average for c, v in raw.items()}
        ranking = sorted(raw, key=lambda c: (-raw[c], c)) if len(raw) >= 5 else None
        strength[label] = {'strength': centered, 'ranking': ranking, 'included': sorted(raw),
                           'unknown': unknown, 'missing_fraction': missing}
        pairs = set(symbols)
        if ranking:
            pairs.add(ranking[0] + ranking[-1])
        cross = {}
        for pair in sorted(pairs):
            if not isinstance(pair, str) or len(pair) != 6 or pair[:3] not in ('USD', *DOLLAR_POSITION) or pair[3:] not in ('USD', *DOLLAR_POSITION) or pair[:3] == pair[3:]:
                raise ValueError('invalid currency pair')
            base, quote = pair[:3], pair[3:]
            change = raw[base] - raw[quote] if base in raw and quote in raw else None
            standardized = None
            if change is not None and n != 120:
                samples = []        # the 60 trading days before the change being judged
                for offset in range(n, min(1440 + n, len(calendar) - n), n):
                    legs = []
                    for currency in (base, quote):
                        if currency == 'USD':
                            legs.append(0.0)
                        elif currency not in aligned:
                            break
                        else:
                            values = aligned[currency]
                            a, b = values[-1-offset], values[-1-offset-n]
                            if not (np.isfinite(a) and np.isfinite(b)):
                                break
                            legs.append((1 if DOLLAR_POSITION[currency] == 'quote' else -1) * (math.log(a) - math.log(b)))
                    if len(legs) == 2:
                        samples.append(legs[0] - legs[1])
                if len(samples) >= 20:
                    std = float(np.std(samples))
                    if std > 0:
                        candidate = float(change / std)
                        standardized = candidate if math.isfinite(candidate) else None
            cross[pair] = {'change': change, 'standardized': standardized}
        crosses[label] = cross
    buckets = {label: _buckets(end, hours, calendar) for label, hours in [('1h', 1), ('4h', 4), ('1d', 24)]}
    trends = {}
    for key in bars:
        entries = {label: _trend(frames.get(key), bucket) for label, bucket in buckets.items()}
        entries['alignment'] = _alignment([entry['direction'] for entry in entries.values()])
        trends[key] = entries
    return {'rules_version': RULES_VERSION, 'as_of': end.isoformat(), 'strength': strength,
            'crosses': crosses, 'trends': trends, 'invalid': invalid}


def volume_profile(frame, pip_size, current_price, period):
    """Return up to three non-adjacent 5-pip bins from the last ``period`` rows."""
    if not math.isfinite(pip_size) or pip_size <= 0 or not math.isfinite(current_price) or current_price <= 0 or not isinstance(period, int) or period <= 0:
        raise ValueError('invalid profile parameters')
    decimal_width = Decimal(str(pip_size)) * 5
    width = float(decimal_width)
    if not math.isfinite(width) or width == 0:
        raise ValueError('invalid bin width')
    totals = {}
    for low, high, volume in frame.tail(period)[['low', 'high', 'volume']].itertuples(index=False, name=None):
        if not all(math.isfinite(x) for x in (low, high, volume)) or low <= 0 or high < low or volume < 0:
            raise ValueError('invalid profile bar')
        first = int((Decimal(str(low)) / decimal_width).to_integral_value(rounding=ROUND_FLOOR))
        last = int((Decimal(str(high)) / decimal_width).to_integral_value(rounding=ROUND_FLOOR))
        share = volume / (last - first + 1)
        for index in range(first, last + 1):
            totals[index] = totals.get(index, 0.0) + share
            if not math.isfinite(totals[index]):
                raise ValueError('profile volume overflow')
    order = sorted(totals, key=lambda i: (-totals[i], abs((i + .5) * width - current_price), i))
    selected = []
    for index in order:
        if all(abs(index - prior) > 1 for prior in selected):
            selected.append(index)
            if len(selected) == 3:
                break
    return [{'lower': float(i * width), 'upper': float((i + 1) * width), 'volume': float(totals[i])} for i in selected]
