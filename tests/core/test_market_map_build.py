from __future__ import annotations

import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.core import market_map_build as build
from agentic_fx.core.market_map_fetch import FetchResult, MarketQuote
from agentic_fx.core.writer_admission import WriteDeferred
from agentic_fx.datafeed.price_provider import instrument_spec
from agentic_fx.store.db import connect, init_db
from tests.market_map_fixtures import AS_OF, SYMBOLS, seed_bars, seed_history

NOW = AS_OF + timedelta(minutes=2)


class Mono:
    def __init__(self):
        self.now = 1000.0
        self.waits: list[float] = []

    def __call__(self):
        return self.now

    def wait(self, seconds):
        self.waits.append(seconds)
        self.now += seconds
        return False


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    init_db(c)
    yield c
    c.close()


def _run(conn, *, started=NOW, pairs=("USDJPY", "EURUSD"), currencies=SYMBOLS, mono=None,
         quotes=None, deadline=None, write_scope=None, stop_event=None, pip_size_fn=None,
         clock=None):
    mono = mono or Mono()
    result = FetchResult(started, quotes or {}, mono.now + 600 if deadline is None else deadline)
    build.build_market_map(
        conn, result, currencies=dict(currencies), pairs=list(pairs), watch_symbols=[], base_interval="1m",
        pip_size_fn=pip_size_fn or (lambda pair: instrument_spec(pair).pip_size),
        write_scope=write_scope, stop_event=stop_event or threading.Event(),
        clock=clock or (lambda: started), monotonic=mono, wait=mono.wait)


def _rows(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM market_maps ORDER BY id")]


def _only(conn):
    row, = _rows(conn)
    return row, json.loads(row["result_json"])


def test_one_row_holds_what_was_seen(conn):
    seed_bars(conn)
    quote = MarketQuote("USDJPY", 150.0, 150.02, NOW - timedelta(seconds=3), NOW)
    _run(conn, quotes={"USDJPY": quote})
    row, result = _only(conn)
    assert row["last_bar_at"] == AS_OF.isoformat() == result["as_of"]
    assert row["created_at"] == NOW.isoformat()
    assert row["rules_version"] == 1
    everyone = sorted(["USD", *SYMBOLS])
    assert json.loads(row["currencies_json"]) == {p: everyone for p in ("4h", "24h", "5d")}
    assert json.loads(row["quotes_json"]) == {"USDJPY": {
        "bid": 150.0, "ask": 150.02, "quote_time": (NOW - timedelta(seconds=3)).isoformat(),
        "received_at": NOW.isoformat()}}
    assert set(result["trends"]) == set(SYMBOLS.values())
    assert result["trends"]["USDJPY"]["1d"]["direction"] == "up"
    assert result["trends"]["NZDUSD"]["1d"]["direction"] == "down"
    assert result["strength"]["24h"]["ranking"][-1] in ("JPY", "NZD")
    assert result["crosses"]["24h"]["USDJPY"]["standardized"] is not None


@pytest.mark.parametrize("started,as_of", [
    (datetime(2026, 7, 22, 12, 2), datetime(2026, 7, 22, 12)),
    (datetime(2026, 7, 22, 12, 59), datetime(2026, 7, 22, 12)),
    # 日曜の開場の直後は、金曜の引けまで
    (datetime(2026, 7, 26, 21, 2), datetime(2026, 7, 24, 21)),
    (datetime(2026, 7, 26, 22, 2), datetime(2026, 7, 26, 22)),
])
def test_as_of_is_the_end_of_the_last_confirmed_open_hour(started, as_of):
    assert build.as_of_for(started.replace(tzinfo=timezone.utc)) == as_of.replace(
        tzinfo=timezone.utc)


def test_quotes_are_kept_even_when_the_bars_have_stopped(conn):
    seed_bars(conn)
    for hours, bid in ((0, 150.0), (1, 151.0)):
        now = NOW + timedelta(hours=hours)
        _run(conn, started=now,
             quotes={"USDJPY": MarketQuote("USDJPY", bid, bid + 0.02, now, now)})
    first, second = _rows(conn)
    assert first["last_bar_at"] == second["last_bar_at"]
    assert json.loads(second["quotes_json"])["USDJPY"]["bid"] == 151.0


def test_created_at_is_when_the_row_was_written(conn):
    seed_bars(conn)
    mono, tries = Mono(), []

    @contextmanager
    def scope():
        tries.append(1)
        if len(tries) < 61:
            raise WriteDeferred()
        yield

    _run(conn, mono=mono, write_scope=scope,
         clock=lambda: NOW + timedelta(seconds=mono.now - 1000.0))
    row, _ = _only(conn)
    assert row["created_at"] == (NOW + timedelta(seconds=60)).isoformat()


def test_the_write_never_waits_inside_the_scope(conn):
    seed_bars(conn)
    conn.execute("PRAGMA busy_timeout=250")
    seen = []
    conn.set_trace_callback(seen.append)
    _run(conn)
    conn.set_trace_callback(None)
    begin = seen.index("BEGIN IMMEDIATE")
    assert [s for s in seen[:begin] if s.startswith("PRAGMA busy_timeout=")][-1].endswith("=0")
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 250


def test_only_the_needed_period_is_read(conn, monkeypatch):
    seed_bars(conn, count=100 * 24)
    seen = {}
    real = build.calculate_market_map

    def spy(bars, as_of, symbols=()):
        seen.update(bars)
        seen["in_transaction"] = conn.in_transaction
        return real(bars, as_of, symbols)

    monkeypatch.setattr(build, "calculate_market_map", spy)
    _run(conn)
    assert seen["in_transaction"] is False
    assert seen["JPY"].index.min() >= AS_OF - timedelta(days=110)
    assert seen["JPY"].index.max() == AS_OF - timedelta(hours=1)


def test_a_bar_at_or_after_as_of_is_not_used(conn):
    seed_bars(conn, end=AS_OF + timedelta(hours=3))
    _run(conn)
    row, _ = _only(conn)
    assert row["last_bar_at"] == AS_OF.isoformat()


def test_a_traded_pair_outside_the_seven_has_an_unknown_flow(conn):
    seed_bars(conn)
    _run(conn, pairs=["EURJPY", "XAUUSD"])
    _, result = _only(conn)
    assert result["trends"]["EURJPY"]["alignment"] == "unknown"
    assert "XAUUSD" not in result["crosses"]["24h"]
    strength = result["strength"]["24h"]["strength"]
    assert result["crosses"]["24h"]["EURJPY"]["change"] == pytest.approx(
        strength["EUR"] - strength["JPY"])


def test_a_currency_that_is_not_configured_is_unknown(conn):
    seed_bars(conn)
    _run(conn, currencies={k: v for k, v in SYMBOLS.items() if k != "CHF"})
    row, result = _only(conn)
    assert result["strength"]["24h"]["unknown"] == {"CHF": "missing_end"}
    assert "CHF" not in json.loads(row["currencies_json"])["24h"]
    assert result["trends"]["USDCHF"]["alignment"] == "unknown"


def test_a_broker_name_is_mapped_by_the_setting(conn):
    seed_bars(conn, symbols=[s for s in SYMBOLS.values() if s != "USDJPY"])
    conn.execute("INSERT INTO market_map_bars SELECT 'USDJPY.x', ts, 1, 1, 1, 1, 1, NULL, "
                 "received_at FROM market_map_bars WHERE symbol='EURUSD'")
    conn.commit()
    _run(conn, currencies={**SYMBOLS, "JPY": "USDJPY.x"})
    _, result = _only(conn)
    assert "JPY" in result["strength"]["24h"]["included"]
    assert result["trends"]["USDJPY"]["1h"]["direction"] == "flat"


def test_no_bars_makes_no_row(conn, caplog):
    with caplog.at_level(logging.WARNING):
        _run(conn)
    assert _rows(conn) == []
    assert "market map not built: no_bars" in caplog.text


def test_the_price_zones_come_from_the_history(conn):
    seed_bars(conn)
    seed_history(conn, "USDJPY")
    _run(conn)
    _, result = _only(conn)
    zones = result["profiles"]["USDJPY"]["zones"]
    assert 1 <= len(zones) <= 3
    assert zones[0]["upper"] - zones[0]["lower"] == pytest.approx(0.05)
    assert result["profiles"]["EURUSD"] == {"reason": "no_bars"}


@pytest.mark.parametrize("kwargs,reason", [
    ({"end": AS_OF - timedelta(hours=3)}, "stale_bars"),
    ({"hours": 100}, "insufficient_bars"),
    ({"per_hour": 50}, "insufficient_bars"),
])
def test_price_zones_are_left_out_with_a_reason(conn, kwargs, reason):
    seed_bars(conn)
    seed_history(conn, "USDJPY", **kwargs)
    _run(conn, pairs=["USDJPY"])
    _, result = _only(conn)
    assert result["profiles"]["USDJPY"] == {"reason": reason}


def test_a_history_that_lags_a_little_is_used(conn):
    seed_bars(conn)
    seed_history(conn, "USDJPY", end=AS_OF - timedelta(hours=2))
    _run(conn, pairs=["USDJPY"])
    _, result = _only(conn)
    assert "zones" in result["profiles"]["USDJPY"]


def test_only_the_last_five_days_make_the_price_zones(conn):
    seed_bars(conn)
    seed_history(conn, "USDJPY")
    # 期間より前の足と、まだ確定していない足
    for t in (AS_OF - timedelta(days=30), AS_OF):
        conn.execute("INSERT INTO ohlcv_history (symbol, interval, bar_time, open, high, low, "
                     "close, volume, source) VALUES ('USDJPY','1m',?,10,10,10,10,1e12,'mt5')",
                     (t.isoformat(),))
    conn.commit()
    _run(conn, pairs=["USDJPY"])
    _, result = _only(conn)
    assert all(z["lower"] > 100 for z in result["profiles"]["USDJPY"]["zones"])


def test_a_pair_without_a_spec_has_no_price_zones(conn):
    seed_bars(conn)
    _run(conn, pairs=["GBPUSD"])
    _, result = _only(conn)
    assert result["profiles"]["GBPUSD"] == {"reason": "no_instrument_spec"}


@pytest.mark.parametrize("advance,rows", [(599.0, 1), (600.0, 0)])
def test_a_map_computed_after_the_deadline_is_thrown_away(conn, monkeypatch, caplog,
                                                         advance, rows):
    seed_bars(conn)
    mono = Mono()
    real = build.calculate_market_map

    def slow(*args, **kwargs):
        mono.now += advance
        return real(*args, **kwargs)

    monkeypatch.setattr(build, "calculate_market_map", slow)
    with caplog.at_level(logging.WARNING):
        _run(conn, mono=mono)
    assert len(_rows(conn)) == rows
    assert ("market map not built: deadline" in caplog.text) is (rows == 0)


def _busy(times):
    calls = []

    @contextmanager
    def scope():
        calls.append(1)
        if len(calls) <= times:
            raise WriteDeferred()
        yield

    return scope, calls


def test_a_blocked_write_steps_aside_and_tries_again(conn):
    seed_bars(conn)
    scope, calls = _busy(3)
    mono = Mono()
    _run(conn, write_scope=scope, mono=mono)
    assert len(_rows(conn)) == 1 and len(calls) == 4 and mono.waits == [1.0, 1.0, 1.0]


@pytest.mark.parametrize("budget,limit", [(10_000.0, 300.0), (20.0, 20.0)])
def test_a_write_that_stays_blocked_is_given_up(conn, caplog, budget, limit):
    seed_bars(conn)
    scope, _ = _busy(10**9)
    mono = Mono()
    with caplog.at_level(logging.WARNING):
        _run(conn, write_scope=scope, mono=mono, deadline=mono.now + budget)
    assert _rows(conn) == []
    assert limit - 2 <= sum(mono.waits) <= limit
    assert "market map not built: database_busy" in caplog.text


def test_a_database_lock_is_waited_for(conn, tmp_path):
    seed_bars(conn)
    other = connect(tmp_path / "t.db")
    other.execute("BEGIN IMMEDIATE")
    conn.execute("PRAGMA busy_timeout=0")
    mono = Mono()
    real_wait = mono.wait

    def wait(seconds):
        other.rollback()
        return real_wait(seconds)

    mono.wait = wait
    _run(conn, mono=mono)
    other.close()
    assert len(_rows(conn)) == 1


def test_a_stop_ends_the_wait(conn):
    seed_bars(conn)
    scope, calls = _busy(10**9)
    mono = Mono()
    mono.wait = lambda seconds: True
    _run(conn, write_scope=scope, mono=mono)
    assert _rows(conn) == [] and len(calls) == 1


def test_a_set_stop_event_writes_nothing(conn):
    seed_bars(conn)
    stop = threading.Event()
    stop.set()
    _run(conn, stop_event=stop)
    assert _rows(conn) == []


def test_a_failure_is_logged_with_fixed_words(conn, monkeypatch, caplog):
    seed_bars(conn)

    def boom(*args, **kwargs):
        raise RuntimeError("secret text")

    monkeypatch.setattr(build, "calculate_market_map", boom)
    with caplog.at_level(logging.WARNING):
        _run(conn)
    assert "market map not built: build_failed (RuntimeError)" in caplog.text
    assert "secret text" not in caplog.text
    assert not conn.in_transaction and _rows(conn) == []


@pytest.mark.parametrize("error,reason", [(TimeoutError, "deadline"), (RuntimeError, "read_failed")])
def test_a_failure_of_the_assets_keeps_the_map(conn, monkeypatch, caplog, error, reason):
    seed_bars(conn)

    def fail(*args, **kwargs):
        raise error("private detail")

    monkeypatch.setattr(build.world_moves, "calculate", fail)
    with caplog.at_level(logging.WARNING, logger=build._log.name):
        _run(conn)
    _, result = _only(conn)
    assert result["assets"] == {"version": 1, "reason": reason}
    assert "strength" in result
    assert f"market map assets not built: {reason} ({error.__name__})" in caplog.text
    assert "private detail" not in caplog.text + json.dumps(result)


def test_the_assets_leave_time_to_save_the_map(conn, monkeypatch):
    seed_bars(conn)
    mono = Mono()
    limits = []

    def until_the_deadline(*args, check, **kwargs):
        began = mono.now
        try:
            while True:
                check()
                mono.now += 0.5
        finally:
            limits.append(mono.now - began)

    monkeypatch.setattr(build.world_moves, "calculate", until_the_deadline)
    for budget in (600, build.SAVE_ROOM_SEC + 1, 1):
        _run(conn, mono=mono, deadline=mono.now + budget)
    assert limits == [2.0, 1.0, 0.0]
    assert len(_rows(conn)) == 3


def test_the_assets_past_their_deadline_keep_the_map(conn, monkeypatch):
    seed_bars(conn)
    monkeypatch.setattr(build.world_moves, "LIMIT_SEC", 0)
    _run(conn)
    _, result = _only(conn)
    assert result["assets"] == {"version": 1, "reason": "deadline"}
    assert result["strength"]
