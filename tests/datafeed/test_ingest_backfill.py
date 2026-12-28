from datetime import timedelta

import httpx
import pytest

from agentic_fx.core.contracts import Bar
from agentic_fx.datafeed.ingest import Ingest
from agentic_fx.store.db import connect, init_db
from agentic_fx.store.ohlcv import upsert_cache_bars, load_cache_bars
from tests.datafeed.test_ingest import NOW, _settings
from tests.datafeed.test_ingest_reference import _settings as ref_settings, _strategy, _ref


def seed(conn, symbol='USDJPY', interval='1h', source='yfinance'):
    upsert_cache_bars(conn, [Bar(symbol, interval, NOW - timedelta(hours=1), 1, 1, 1, 1, 1)], source=source)


def db(tmp_path):
    conn = connect(tmp_path / 'bars.db')
    init_db(conn)
    return conn


def test_three_spaced_attempts_and_one_minute_window(tmp_path):
    conn = db(tmp_path)
    seed(conn)
    upsert_cache_bars(conn, [Bar('USDJPY', '1m', NOW - timedelta(minutes=1), 1, 1, 1, 1, 1)], source='yfinance')
    calls = []
    ingest = Ingest(_settings(), fetch=lambda p, i, s, e, **kw: calls.append((i, s, e)) or [], monotonic=lambda: 0)
    for minutes in (0, 1, 60, 120, 180):
        ingest.next_probe_at.clear()
        ingest.prepare(NOW + timedelta(minutes=minutes), conn)
    hours = [(s, e) for i, s, e in calls if i == '1h']
    assert len(hours) == 5
    assert [s < NOW - timedelta(hours=2) for s, _ in hours] == [True, False, True, True, False]
    assert all(s == NOW - timedelta(minutes=11) for i, s, _ in calls if i == '1m')


@pytest.mark.parametrize('symbol,soft', [('USDJPY', False), ('JP225', True)])
def test_timeout_requires_normal_success_before_next_wide(tmp_path, symbol, soft):
    conn = db(tmp_path)
    seed(conn, symbol, source='mt5-live')
    calls = []
    def fetch(p, i, s, e, **kw):
        if (p, i) == (symbol, '1h'):
            calls.append((s, e))
            if len(calls) in (1, 2):
                raise httpx.ReadTimeout('slow')
        return []
    ingest = Ingest(ref_settings(), [_strategy(_ref())], fetch=fetch, monotonic=lambda: 0)
    for h in range(5):
        ingest.prepare(NOW + timedelta(hours=h), conn)
    assert len(calls) == 5
    assert [s < NOW - timedelta(hours=2) for s, _ in calls] == [True, False, False, True, True]


def test_clock_reversal_clears_wide_wait_without_resetting_count(tmp_path):
    conn = db(tmp_path)
    seed(conn)
    calls = []
    ingest = Ingest(_settings(), fetch=lambda p, i, s, e, **kw: calls.append((i, s, e)) or [], monotonic=lambda: 0)
    for minutes in (0, -120, -60, 0):
        ingest.next_probe_at.clear()
        ingest.prepare(NOW + timedelta(minutes=minutes), conn)
    hours = [(s, e) for i, s, e in calls if i == '1h']
    assert [s < e - timedelta(hours=2) for s, e in hours] == [True, True, True, False]


def test_empty_storage_counts_initial_wide_request(tmp_path):
    conn = db(tmp_path)
    calls = []
    def fetch(p, i, s, e, **kw):
        if i == '1h':
            calls.append((s, e))
            return [Bar(p, i, e - timedelta(hours=1), 1, 1, 1, 1, 1)]
        return []
    ingest = Ingest(_settings(), fetch=fetch, monotonic=lambda: 0)
    for h in range(4):
        ingest.prepare(NOW + timedelta(hours=h), conn)
        ingest.commit(conn)
    assert [s < e - timedelta(days=1) for s, e in calls] == [True, True, True, False]


def test_partial_response_is_completed_by_later_wide_request(tmp_path):
    conn = db(tmp_path)
    seed(conn)
    older = NOW - timedelta(days=2)
    calls = []
    def fetch(p, i, s, e, **kw):
        if i != '1h':
            return []
        calls.append(s)
        return [] if len(calls) == 1 else ([Bar(p, i, older, 1, 1, 1, 1, 1)] if s <= older else [])
    ingest = Ingest(_settings(), fetch=fetch, monotonic=lambda: 0)
    for h in (0, 1):
        ingest.prepare(NOW + timedelta(hours=h), conn)
        ingest.commit(conn)
    assert older in [b.ts for b in load_cache_bars(conn, 'USDJPY', '1h', source='yfinance')]


@pytest.mark.parametrize('mode', ['deferred', 'full'])
def test_priority_attempt_stays_normal_then_can_backfill(tmp_path, mode):
    conn = db(tmp_path)
    seed(conn)
    calls = []
    ingest = Ingest(_settings(), fetch=lambda p, i, s, e, **kw: calls.append((i, s, e)) or [], monotonic=lambda: 0)
    key = ('USDJPY', '1h')
    if mode == 'deferred':
        ingest._deferred = [key]
    else:
        ingest._failing.add(key)
    ingest.prepare(NOW, conn)
    first = [(s, e) for i, s, e in calls if i == '1h']
    assert first == [(NOW - timedelta(hours=2), NOW)]
    ingest.next_probe_at.clear()
    ingest.prepare(NOW + timedelta(minutes=1), conn)
    second = [(s, e) for i, s, e in calls if i == '1h'][-1]
    assert second[0] < second[1] - timedelta(days=1)


def test_hard_wide_timeout_retries_normal_next_tick(tmp_path):
    conn = db(tmp_path)
    seed(conn)
    starts = []
    def fetch(p, i, s, e, **kw):
        if i == '1h':
            starts.append(s)
            if len(starts) == 1:
                raise httpx.ReadTimeout('slow')
        return []
    ingest = Ingest(_settings(), fetch=fetch, monotonic=lambda: 0)
    _, first = ingest.prepare(NOW, conn)
    _, second = ingest.prepare(NOW + timedelta(minutes=1), conn)
    assert starts[0] < NOW - timedelta(days=1)
    assert starts[1] == NOW - timedelta(hours=2)
    # 補充のための失敗で、取引の停止や故障の扱いにしない
    assert not first.failed and ('USDJPY', '1h') not in first.attempted
    assert ('USDJPY', '1h') in second.succeeded and not ingest._failing


def test_a_source_that_is_really_down_is_reported_on_the_next_tick(tmp_path):
    conn = db(tmp_path)
    seed(conn)
    def fetch(p, i, s, e, **kw):
        if i == '1h':
            raise httpx.ConnectError('refused')
        return []
    ingest = Ingest(_settings(), fetch=fetch, monotonic=lambda: 0)
    ingest.prepare(NOW, conn)
    _, report = ingest.prepare(NOW + timedelta(minutes=1), conn)
    assert dict(report.failed).keys() == {('USDJPY', '1h')}


def test_quick_failures_on_empty_storage_do_not_use_up_the_attempts(tmp_path):
    conn = db(tmp_path)
    starts = []
    def fetch(p, i, s, e, **kw):
        if i != '1h':
            return []
        starts.append((s, e))
        if len(starts) <= 5:
            raise httpx.ConnectError('refused')
        return [Bar(p, i, e - timedelta(hours=1), 1, 1, 1, 1, 1)]
    ingest = Ingest(_settings(), fetch=fetch, monotonic=lambda: 0)
    for minute in range(6):
        ingest.prepare(NOW + timedelta(minutes=minute), conn)
        ingest.commit(conn)
    assert len(starts) == 6
    for hour in (2, 3):
        ingest.next_probe_at.clear()
        ingest.prepare(NOW + timedelta(hours=hour), conn)
        ingest.commit(conn)
    assert starts[-1][0] < starts[-1][1] - timedelta(days=1)


def test_three_failed_wide_requests_are_the_limit(tmp_path):
    conn = db(tmp_path)
    seed(conn)
    starts = []
    def fetch(p, i, s, e, **kw):
        if i == '1h':
            starts.append((s, e))
            if s < NOW - timedelta(hours=2):
                raise httpx.ReadTimeout('slow')
        return []
    ingest = Ingest(_settings(), fetch=fetch, monotonic=lambda: 0)
    for hour in range(7):
        ingest.prepare(NOW + timedelta(hours=hour), conn)
    assert [s < NOW - timedelta(hours=2) for s, _ in starts] == [True, False, True, False, True, False, False]
