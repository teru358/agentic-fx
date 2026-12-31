import json
import math

import pandas as pd
import pytest

from agentic_fx.core.market_hours import is_market_open
from agentic_fx.core.market_map import calculate_market_map, volume_profile


def bars(end='2026-03-11 21:00Z', days=100, rate=0.0001):
    end = pd.Timestamp(end)
    idx = pd.date_range(end - pd.Timedelta(days=days), end - pd.Timedelta(hours=1), freq='h')
    idx = idx[[is_market_open(t.to_pydatetime()) for t in idx]]
    values = [math.exp(rate * i) for i in range(len(idx))]
    return pd.DataFrame({'open': values, 'high': [x * 1.01 for x in values],
                         'low': [x * .99 for x in values], 'close': values,
                         'volume': 10., 'spread': 1.}, index=idx)


def inputs(end='2026-03-11 21:00Z'):
    return {c: bars(end, rate=r) for c, r in zip(
        ['EUR', 'GBP', 'AUD', 'NZD', 'JPY', 'CAD', 'CHF'],
        [.001, .0005, .0002, -.0001, .0004, -.0003, .0001])}


def test_strength_cross_sign_missing_and_json():
    data = inputs()
    result = calculate_market_map(data, pd.Timestamp('2026-03-11 21:00Z'), ['EURJPY', 'GBPAUD'])
    s = result['strength']['4h']
    assert s['strength']['EUR'] - s['strength']['JPY'] == pytest.approx(.0056)
    assert s['strength']['JPY'] < s['strength']['USD']
    assert result['crosses']['4h']['EURJPY']['change'] == pytest.approx(.0056)
    assert result['crosses']['4h']['GBPAUD']['change'] == pytest.approx(.0012)
    for currency in data:
        reduced = calculate_market_map({k: v for k, v in data.items() if k != currency}, pd.Timestamp('2026-03-11 21:00Z'))['strength']['4h']
        remaining = [c for c in s['included'] if c != currency]
        assert reduced['strength'][remaining[0]] - reduced['strength'][remaining[1]] == pytest.approx(s['strength'][remaining[0]] - s['strength'][remaining[1]])
    json.dumps(result, allow_nan=False)


def test_missing_endpoints_and_intermediate():
    data = inputs()
    end = pd.Timestamp('2026-03-11 21:00Z')
    data['EUR'] = data['EUR'].drop(end - pd.Timedelta(hours=1))
    data['GBP'] = data['GBP'].drop(end - pd.Timedelta(hours=5))
    data['AUD'] = data['AUD'].drop(end - pd.Timedelta(hours=2))
    result = calculate_market_map(data, end)['strength']['4h']
    assert result['unknown']['EUR'] == 'missing_end'
    assert result['unknown']['GBP'] == 'missing_start'
    assert result['missing_fraction']['AUD'] == pytest.approx(.25)
    assert calculate_market_map({'EUR': data['EUR']}, end)['strength']['4h']['ranking'] is None


def test_flat_future_and_bad_input():
    end = pd.Timestamp('2026-03-11 21:00Z')
    frame = bars(rate=0)
    result = calculate_market_map({'EUR': frame}, end)
    assert result['trends']['EUR']['1h']['direction'] == 'flat'
    assert result['trends']['EUR']['1h']['flow'] is None
    future = pd.concat([frame, frame.iloc[-1:].set_axis(pd.DatetimeIndex([end]))])
    assert calculate_market_map({'EUR': future}, end) == result
    future.loc[end, 'close'] = float('nan')
    assert calculate_market_map({'EUR': future}, end) == result
    for broken in [pd.concat([frame, frame.iloc[-1:]]), frame.set_axis(frame.index.tz_localize(None)), frame.assign(close=0), frame.assign(high=float('nan'))]:
        result = calculate_market_map(inputs() | {'EUR': broken}, end)
        assert result['strength']['24h']['unknown'] == {'EUR': 'invalid_bars'}
        assert len(result['strength']['24h']['ranking']) == 7 and list(result['invalid']) == ['EUR']
        assert result['trends']['EUR']['alignment'] == 'unknown' and result['trends']['GBP']['1d']['direction'] == 'up'


def test_unused_columns_do_not_matter():
    end = pd.Timestamp('2026-03-11 21:00Z')
    frame = bars()
    assert (calculate_market_map({'EUR': frame.assign(spread=None, volume=float('nan'))}, end)
            == calculate_market_map({'EUR': frame}, end))


@pytest.mark.parametrize('rate,expected', [(.001, 'up'), (-.001, 'down'), (0, 'flat')])
def test_alignment_names_the_common_direction(rate, expected):
    end = pd.Timestamp('2026-03-11 21:00Z')
    assert calculate_market_map({'EUR': bars(rate=rate)}, end)['trends']['EUR']['alignment'] == expected


def test_alignment_is_mixed_when_timeframes_disagree():
    end = pd.Timestamp('2026-03-11 21:00Z')
    frame = bars(rate=.001)
    frame.iloc[-21:, :4] = [[p * f for f in (1, 1.01, .99, 1)] for p in
                            [frame['close'].iloc[-22] * math.exp(-.0001 * i) for i in range(21)]]
    result = calculate_market_map({'EUR': frame}, end)['trends']['EUR']
    assert (result['1h']['direction'], result['1d']['direction']) == ('down', 'up')
    assert result['alignment'] == 'mixed'


def test_position_is_where_the_last_close_sits_in_the_last_20_bars():
    end = pd.Timestamp('2026-03-11 21:00Z')
    frame = bars(rate=0)
    frame[['open', 'high', 'low', 'close']] = [1., 1.02, .98, 1.01]
    frame.iloc[-21, 1] = 5.     # the 21st bar is outside the range
    position = calculate_market_map({'EUR': frame}, end)['trends']['EUR']['1h']['position']
    assert position == pytest.approx(75)


@pytest.mark.parametrize('end', ['2026-03-09 22:00Z', '2026-03-06 22:00Z', '2026-12-28 23:00Z', '2027-01-04 23:00Z'])
def test_calendar_complete_across_closures(end):
    frame = bars(end, days=60)
    result = calculate_market_map({'EUR': frame}, pd.Timestamp(end))
    for timeframe in ('1h', '4h', '1d'):
        assert result['trends']['EUR'][timeframe]['direction'] == 'up'


def test_profile_boundary_ties_and_neighbours():
    frame = pd.DataFrame({'low': [1.0, 1.001, 1.002], 'high': [1.0, 1.001, 1.002], 'volume': [10., 10., 10.]})
    profile = volume_profile(frame, .0001, 1.001, 3)
    assert profile[0]['lower'] == pytest.approx(1.001)
    assert profile[0]['volume'] == pytest.approx(10)
    assert all(abs(a['lower'] - b['lower']) >= .001 - 1e-12 for a, b in zip(profile, profile[1:]))


def test_holidays_and_weekend_do_not_count_as_missing():
    for end in ('2026-03-09 22:00Z', '2026-12-28 23:00Z', '2027-01-04 23:00Z'):
        frame = bars(end)
        result = calculate_market_map({'EUR': frame}, pd.Timestamp(end))
        assert result['strength']['4h']['missing_fraction']['EUR'] == 0
        assert result['strength']['4h']['strength']['EUR'] - result['strength']['4h']['strength']['USD'] == pytest.approx(.0004)


def test_trend_missing_and_unfinished_buckets():
    end = pd.Timestamp('2026-03-11 21:00Z')
    frame = bars()
    missing = frame.drop(end - pd.Timedelta(hours=3))
    result = calculate_market_map({'EUR': missing}, end)['trends']['EUR']
    assert all(result[t]['direction'] == 'unknown' for t in ('1h', '4h', '1d'))
    assert result['alignment'] == 'unknown'
    extra = frame.copy()
    extra.loc[end] = [5, 5, 5, 5, 10, 1]
    assert calculate_market_map({'EUR': frame}, end) == calculate_market_map({'EUR': extra}, end)


def test_closed_end_and_tied_ranking():
    end = pd.Timestamp('2026-03-07 00:00Z')
    result = calculate_market_map({'EUR': bars(end)}, end)['strength']['4h']
    assert result['unknown']['EUR'] == 'missing_end'
    end = pd.Timestamp('2026-03-11 21:00Z')
    frame = bars(rate=0)
    result = calculate_market_map({c: frame for c in ('EUR', 'GBP', 'AUD', 'NZD')}, end)['strength']['4h']
    assert result['ranking'] == ['AUD', 'EUR', 'GBP', 'NZD', 'USD']


def test_standardization_independent_samples():
    end = pd.Timestamp('2026-03-11 21:00Z')
    frame = bars()
    indices = range(len(frame))
    close = [math.exp(.0001 * i + .0002 * math.sin(i / 7)) for i in indices]
    frame['close'] = close
    result = calculate_market_map({'EUR': frame}, end, ['EURUSD'])['crosses']
    for label, width in [('4h', 4), ('24h', 24)]:
        samples = [math.log(close[-1-i]) - math.log(close[-1-i-width]) for i in range(width, 1440 + width, width)]
        now = math.log(close[-1]) - math.log(close[-1-width])
        mean = sum(samples) / len(samples)
        std = math.sqrt(sum((x - mean) ** 2 for x in samples) / len(samples))
        assert result[label]['EURUSD']['standardized'] == pytest.approx(now / std)
    assert result['5d']['EURUSD']['standardized'] is None


def test_flat_range_and_profile_volume_distribution():
    end = pd.Timestamp('2026-03-11 21:00Z')
    frame = bars(rate=0)
    frame[['open', 'high', 'low', 'close']] = 1.
    trend = calculate_market_map({'EUR': frame}, end)['trends']['EUR']
    assert trend['1h']['position'] is None
    assert trend['alignment'] == 'flat'
    profile = volume_profile(pd.DataFrame({'low': [1.0], 'high': [1.001], 'volume': [30.]}), .0001, 1., 1)
    assert profile[0]['volume'] == pytest.approx(10.)
    assert len(profile) == 2
