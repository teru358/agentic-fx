"""稼働中の掃除の基準時刻。"""
from datetime import datetime, timedelta, timezone

from agentic_fx.store import ohlcv
from agentic_fx.store.db import connect, init_db

NOW = datetime(2026, 7, 10, 12, 30, tzinfo=timezone.utc)


def _db(tmp_path):
    conn = connect(tmp_path / "prune.db")
    init_db(conn)
    return conn


def _add(conn, at, interval="1m", source="mt5-live"):
    conn.execute("INSERT INTO ohlcv_cache (symbol, interval, bar_time, open, high, low, close, volume, source) VALUES (?,?,?,?,?,?,?,?,?)",
                 ("USDJPY", interval, at.isoformat(), 1, 2, .5, 1.5, 1, source))


def _times(conn, interval="1m", source="mt5-live"):
    return [datetime.fromisoformat(r[0]) for r in conn.execute(
        "SELECT bar_time FROM ohlcv_cache WHERE interval=? AND source=? ORDER BY bar_time",
        (interval, source))]


def _prune(conn, now, *, days=2, intervals=("1m",)):
    plan = ohlcv.build_retention_plan(None, legacy_days=days,
                                      required_intervals=set(intervals), now=now)
    return ohlcv.prune_cache_anchored(conn, plan=plan, now=now)


def _hourly(conn, start, end, **kw):
    at = start
    while at <= end:
        _add(conn, at, **kw)
        at += timedelta(hours=1)


def test_advancing_clock_and_bars_prunes_that_much_more(tmp_path):
    conn = _db(tmp_path)
    start = datetime(2026, 7, 1, tzinfo=timezone.utc)
    _hourly(conn, start, NOW)
    _prune(conn, NOW)
    first = _times(conn)[0]
    later = NOW + timedelta(days=2)
    _hourly(conn, datetime(2026, 7, 10, 13, tzinfo=timezone.utc), later)
    _prune(conn, later)
    assert _times(conn)[0] == first + timedelta(days=2)


def test_clock_far_ahead_keeps_the_retention_span_before_the_newest_bar(tmp_path):
    conn = _db(tmp_path)
    _hourly(conn, datetime(2026, 7, 1, tzinfo=timezone.utc), NOW)
    newest = _times(conn)[-1]
    _prune(conn, NOW + timedelta(days=365))
    kept = _times(conn)
    assert kept[-1] == newest
    assert kept[0] == datetime(2026, 7, 8, 12, tzinfo=timezone.utc)


def test_future_stamped_bar_does_not_move_the_anchor_past_now(tmp_path):
    conn = _db(tmp_path)
    _add(conn, NOW - timedelta(days=5))
    _add(conn, NOW - timedelta(days=1))
    _add(conn, NOW + timedelta(days=30))
    assert _prune(conn, NOW) == 1
    assert _times(conn) == [NOW - timedelta(days=1), NOW + timedelta(days=30)]


def test_boundary_is_floored_to_the_hour(tmp_path):
    conn = _db(tmp_path)
    edge = datetime(2026, 7, 8, 12, tzinfo=timezone.utc)
    _add(conn, edge - timedelta(minutes=1))
    _add(conn, edge)
    _add(conn, edge + timedelta(minutes=1))
    _add(conn, edge, interval="1h")
    _add(conn, NOW)
    _add(conn, NOW, interval="1h")
    _prune(conn, NOW, intervals=("1m", "1h"))
    assert _times(conn)[0] == edge
    assert _times(conn, "1h")[0] == edge


def test_each_source_and_interval_counts_from_its_own_newest_bar(tmp_path):
    conn = _db(tmp_path)
    stopped = NOW - timedelta(days=40)
    _add(conn, stopped - timedelta(days=1), source="yfinance")
    _add(conn, stopped - timedelta(days=3), source="yfinance")
    _add(conn, stopped, source="yfinance")
    _add(conn, NOW - timedelta(days=3))
    _add(conn, NOW)
    assert _prune(conn, NOW) == 2
    assert _times(conn, source="yfinance") == [stopped - timedelta(days=1), stopped]
    assert _times(conn) == [NOW]
