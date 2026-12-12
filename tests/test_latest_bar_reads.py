"""最新の 1 本だけを読む形にした読取り (`db_latest_1m_bar`・`db_healthcheck`・停止中の足の接触検査) が、
全件を読んで最後を使う従来の形と同じ結果を返すことを、同じ入力で比べる。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentic_fx.config import load_settings as _build_app_settings
from agentic_fx.core.contracts import Bar
from agentic_fx.datafeed import outage_inspect
from agentic_fx.datafeed.health import DataUnhealthy
from agentic_fx.service import build_app
from agentic_fx.store import ohlcv
from tests.datafeed.test_outage_observe_inspect import PAIR, SRC, _at, _bar, _bars, _order, _rig
from tests.test_service_app import _init, _settle_startup

UTC = timezone.utc
NOW = datetime(2026, 9, 22, 10, 59, tzinfo=UTC)
ALLOWED = timedelta(minutes=20 + 120, seconds=30)       # 1h 足の健全とみなす範囲 (例の設定)


class _Clock:
    def __init__(self, t):
        self.t = t

    def now(self):
        return self.t


def _bar_at(ts, interval="1m", price=150.0):
    return Bar("USDJPY", interval, ts, price, price + 0.1, price - 0.1, price + 0.05, 10.0)


def _put(app, bars, source="yfinance"):
    ohlcv.upsert_cache_bars(app.conn_core, bars, source=source)


@pytest.fixture
def app(tmp_path):
    _init(tmp_path)
    built = build_app(tmp_path, settings=_build_app_settings(
        Path(tmp_path) / "config" / "settings.yaml"), clock=_Clock(NOW))
    _settle_startup(built)
    yield built
    built.close()


def _old_latest(conn, source, interval):
    rows = ohlcv.load_cache_bars(conn, "USDJPY", interval, source=source)
    return rows[-1] if rows else None


def _old_healthy(conn, source, now, interval="1h"):
    rows = ohlcv.load_cache_bars(conn, "USDJPY", interval, source=source)
    return bool(rows) and not (now - rows[-1].ts > ALLOWED)


def _healthy(app):
    try:
        app.trade_loop.provider.healthcheck("USDJPY")
    except DataUnhealthy:
        return False
    return True


def test_the_latest_1m_bar_is_none_without_bars_and_the_last_one_otherwise(app):
    assert app.scheduler.bars_fn("USDJPY") is None
    assert _old_latest(app.conn_core, "yfinance", "1m") is None
    _put(app, [_bar_at(NOW - timedelta(minutes=m)) for m in (5, 3, 4)])
    got = app.scheduler.bars_fn("USDJPY")
    assert got == _old_latest(app.conn_core, "yfinance", "1m")
    assert got.ts == NOW - timedelta(minutes=3)


def test_the_latest_1m_bar_ignores_other_sources_and_intervals(app):
    _put(app, [_bar_at(NOW - timedelta(minutes=10))])
    _put(app, [_bar_at(NOW - timedelta(minutes=1))], source="twelvedata")
    _put(app, [_bar_at(NOW - timedelta(minutes=1))], source="mt5-live")
    _put(app, [_bar_at(NOW - timedelta(minutes=2), interval="1h")])
    got = app.scheduler.bars_fn("USDJPY")
    assert got == _old_latest(app.conn_core, "yfinance", "1m")
    assert got.ts == NOW - timedelta(minutes=10)


@pytest.mark.parametrize("lag", [
    ALLOWED - timedelta(seconds=1), ALLOWED, ALLOWED + timedelta(seconds=1)])
def test_healthcheck_matches_the_old_form_around_the_boundary(app, lag):
    _put(app, [_bar_at(NOW - lag, "1h")])
    assert _healthy(app) is _old_healthy(app.conn_core, "yfinance", NOW)
    assert _healthy(app) is (lag <= ALLOWED)


def test_healthcheck_fails_without_any_hourly_bar(app):
    _put(app, [_bar_at(NOW - timedelta(minutes=1))])           # 1m だけある
    assert _healthy(app) is False
    assert not _old_healthy(app.conn_core, "yfinance", NOW)


def test_only_the_hourly_bars_stalling_fails_and_the_1m_reads_stay_fresh(app):
    _put(app, [_bar_at(NOW - timedelta(days=2), "1h")])
    _put(app, [_bar_at(NOW - timedelta(minutes=1))])
    assert _healthy(app) is False is _old_healthy(app.conn_core, "yfinance", NOW)
    assert app.scheduler.bars_fn("USDJPY").ts == NOW - timedelta(minutes=1)


def test_a_stale_1m_with_fresh_hourly_bars_is_healthy_in_both_forms(app):
    _put(app, [_bar_at(NOW - timedelta(minutes=30), "1h")])
    _put(app, [_bar_at(NOW - timedelta(days=3))])
    assert _healthy(app) is True is _old_healthy(app.conn_core, "yfinance", NOW)
    assert app.scheduler.bars_fn("USDJPY").ts == NOW - timedelta(days=3)


def test_hourly_bars_of_another_source_do_not_make_the_primary_healthy(app):
    _put(app, [_bar_at(NOW - timedelta(minutes=30), "1h")], source="twelvedata")
    _put(app, [_bar_at(NOW - timedelta(days=2), "1h")])
    assert _healthy(app) is False is _old_healthy(app.conn_core, "yfinance", NOW)


def test_the_newest_hourly_bar_decides_when_older_ones_are_stale(app):
    _put(app, [_bar_at(NOW - timedelta(days=5), "1h"), _bar_at(NOW - timedelta(hours=2), "1h"),
               _bar_at(NOW - timedelta(days=3), "1h")])
    assert _healthy(app) is True is _old_healthy(app.conn_core, "yfinance", NOW)


# ---- 停止中の足の接触検査 ------------------------------------------------------


def _findings(conn, lower, upper, *, old):
    real = ohlcv.load_cache_bars
    if old:
        def without_floor(c, pair, interval, *, source, since=None, until=None):
            return real(c, pair, interval, source=source, until=until)
        ohlcv.load_cache_bars = without_floor
    try:
        first, latest = outage_inspect.new_bar_findings(
            conn, SRC, {PAIR: (lower, upper)}, lambda _pair: 0.0, _at(10, 30))
    finally:
        ohlcv.load_cache_bars = real
    key = lambda f: (f.order_id, f.bar_time, f.kind)  # noqa: E731
    return sorted(map(key, first)), sorted(map(key, latest))


@pytest.mark.parametrize("touch,lower", [
    (_at(9, 55), _at(9, 50)),       # 水位の後の足
    (_at(9, 50), _at(9, 50)),       # 水位ちょうどの足は除く
    (_at(9, 40), _at(9, 50)),       # 水位より前の足は読まない
    (_at(9, 55), None),             # 水位なし
])
def test_the_contact_inspection_reads_the_same_bars_with_a_floor(tmp_path, touch, lower):
    conn, _machine = _rig(tmp_path)
    _order(conn, status="open", stop_loss=100.0, created=_at(9, 0))
    _bars(conn, _at(9, 30), _at(10, 10), touch=touch)
    ohlcv.upsert_cache_bars(conn, [Bar(PAIR, "1m", touch, 50.0, 60.0, 40.0, 55.0, 1)],
                            source="twelvedata")
    conn.commit()
    new = _findings(conn, lower, _at(10, 10), old=False)
    assert new == _findings(conn, lower, _at(10, 10), old=True)
    if lower is not None and touch <= lower:
        assert new == ([], [])
    else:
        assert new != ([], [])


def test_the_contact_inspection_without_bars_is_empty(tmp_path):
    conn, _machine = _rig(tmp_path)
    assert _findings(conn, _at(9, 50), _at(10, 10), old=False) == ([], [])
