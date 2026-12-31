"""相場の見取り図の価格の取得: 開始の条件・要求の順と間隔・入れる足・追いつきと過去の分・失敗と停止。"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlparse

import httpx
import pytest

from agentic_fx.backtest import mt5_import
from agentic_fx.core import market_map_fetch as mm
from agentic_fx.core.market_hours import is_market_open
from agentic_fx.core.writer_admission import WriterAdmission
from agentic_fx.datafeed import bridge_observe
from agentic_fx.store.db import connect, init_db
from agentic_fx.store.history_fetch_lock import history_fetch_lock
from agentic_fx.store.market_map_bars import load_progress

UTC = timezone.utc
HOUR = timedelta(hours=1)
NOW = datetime(2026, 12, 9, 12, 2, 0, tzinfo=UTC)          # 水曜、開場中
SYMS = ["EURUSD", "USDJPY", "GBPUSD", "AUDUSD", "NZDUSD", "USDCAD", "USDCHF"]
BASE = "http://bridge.invalid"


def open_hours(start, end):
    """[start, end] の開場している足の始まり (bridge の to は端を含む)。"""
    t = start.replace(minute=0, second=0, microsecond=0)
    if t < start:
        t += HOUR
    while t <= end:
        if is_market_open(t):
            yield t
        t += HOUR


def bar(t, *, close=1.02):
    return {"time": t.isoformat(), "open": 1.0, "high": 1.1, "low": 0.9, "close": close,
            "volume": 10.0, "spread": 0.0001}


class Bridge:
    """`request(url, headers, timeout)` の偽物。今の時刻の形成中の足まで返す。

    `script[(kind, symbol)]` は呼ばれるたびに 1 つ取り出す: 例外なら送出、httpx.Response なら
    そのまま返す、("slow", s) なら s 秒かかる、関数なら通常の本文を渡して返り値を本文にする。"""

    def __init__(self, rig):
        self.rig = rig
        self.calls: list[tuple] = []            # (kind, symbol, start, end, headers, timeout, at)
        self.script: dict[tuple, list] = {}
        self.has = lambda symbol, t: True
        self.during = None

    def __call__(self, url, headers=None, timeout=None):
        parsed = urlparse(url)
        _, kind, symbol = parsed.path.split("/")
        symbol = unquote(symbol)
        start = end = None
        if kind == "ohlcv":
            query = parse_qs(parsed.query)
            start = datetime.fromisoformat(unquote(query["from"][0]))
            end = datetime.fromisoformat(unquote(query["to"][0]))
            assert query["interval"] == ["1h"]
        self.calls.append((kind, symbol, start, end, dict(headers or {}), timeout, self.rig.mono))
        if self.during is not None:
            self.during()
        request = httpx.Request("GET", url)
        steps = self.script.get((kind, symbol))
        step = steps.pop(0) if steps else None
        if isinstance(step, BaseException):
            raise step
        if isinstance(step, httpx.Response):
            step.request = request
            return step
        if isinstance(step, tuple):
            self.rig.mono += step[1]
            step = None
        if kind == "ohlcv":
            last = min(end, self.rig.now.replace(minute=0, second=0, microsecond=0))
            payload = {"symbol": symbol, "interval": "1h", "bars": [
                bar(t) for t in open_hours(start, last) if self.has(symbol, t)]}
        else:
            payload = {"symbol": symbol, "bid": 1.0, "ask": 1.0002, "spread_points": 2,
                       "time": (self.rig.now - timedelta(seconds=1)).isoformat()}
        if callable(step):
            payload = step(payload)
        return httpx.Response(200, json=payload, request=request)

    def of(self, kind):
        return [c for c in self.calls if c[0] == kind]


class Rig:
    def __init__(self, tmp_path, *, symbols=SYMS, now=NOW):
        self.dir = tmp_path
        self.path = tmp_path / "agentic.db"
        self.conn = connect(self.path)
        init_db(self.conn)
        self.now = now
        self.mono = 0.0
        self.waits: list[float] = []
        self.on_wait = lambda seconds: False
        self.bridge = Bridge(self)
        self.stop = threading.Event()
        self.symbols = list(symbols)
        self.state_value = "ready"
        self.admission = WriterAdmission()
        self.results: list = []

    def wait(self, seconds):
        self.waits.append(seconds)
        self.mono += seconds
        return self.on_wait(seconds)

    def tick(self, **kw):
        kw.setdefault("after_fetch", lambda conn, result: self.results.append(result))
        return mm.MarketMapFetchTick(
            open_conn=lambda: connect(self.path), symbols=self.symbols, base_url=BASE,
            state_fn=lambda conn: self.state_value, grace=timedelta(seconds=30),
            fetch_lock_dir=self.dir, write_scope=self.admission.deferred_write,
            stop_event=self.stop, clock=lambda: self.now, monotonic=lambda: self.mono,
            wait=self.wait, request=self.bridge, **kw)

    def run(self, at=None, tick=None):
        if at is not None:
            self.now = at
        self.bridge.calls.clear()
        return (tick or self.tick()).run_once()

    def times(self, symbol):
        return [datetime.fromisoformat(r[0]) for r in self.conn.execute(
            "SELECT ts FROM market_map_bars WHERE symbol=? ORDER BY ts", (symbol,))]

    def progress(self, symbol):
        return load_progress(self.conn, symbol)

    def holes(self, symbol):
        have = set(self.times(symbol))
        return [t for t in open_hours(min(have), max(have)) if t not in have]


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


@pytest.fixture
def one(tmp_path):
    return Rig(tmp_path, symbols=["GBPUSD"])


# ---- 1 回の形 ---------------------------------------------------------------------


def test_a_round_takes_the_bars_then_the_quotes_then_one_older_month_per_symbol(rig):
    assert rig.run() is True
    kinds = [c[0] for c in rig.bridge.calls]
    assert kinds == ["ohlcv"] * 7 + ["quote"] * 7 + ["ohlcv"] * 7
    assert sorted(c[1] for c in rig.bridge.calls[:7]) == sorted(SYMS)
    assert sorted(c[1] for c in rig.bridge.calls[7:14]) == sorted(SYMS)
    assert sorted(c[1] for c in rig.bridge.calls[14:]) == sorted(SYMS)
    starts = [c[6] for c in rig.bridge.calls]
    assert all(b - a >= 5.0 for a, b in zip(starts, starts[1:]))
    assert all(c[5] == 5.0 for c in rig.bridge.calls)
    assert all("X-Bridge-History-Request-Id" in c[4] for c in rig.bridge.of("ohlcv"))
    assert not any("X-Bridge-History-Request-Id" in c[4] for c in rig.bridge.of("quote"))
    end = NOW.replace(minute=0)
    assert all(c[3] == end for c in rig.bridge.calls[:7])


def test_the_round_stores_48_confirmed_bars_and_hands_over_the_quotes(one):
    one.symbols = ["GBPUSD"]
    seen = []
    tick = one.tick(after_fetch=lambda conn, result: seen.append(result))
    tick._request = one.bridge
    one.bridge.script[("ohlcv", "GBPUSD")] = [None, lambda p: {**p, "bars": []}]
    assert one.run(tick=tick)
    times = one.times("GBPUSD")
    assert len(times) == 48 and times[-1] == NOW.replace(hour=11, minute=0)  # 形成中は入れない
    progress = one.progress("GBPUSD")
    assert (progress.oldest_ts, progress.newest_ts) == (times[0].isoformat(),
                                                        times[-1].isoformat())
    row = one.conn.execute("SELECT open, high, low, close, volume, spread, received_at "
                           "FROM market_map_bars LIMIT 1").fetchone()
    assert tuple(row) == (1.0, 1.1, 0.9, 1.02, 10.0, 0.0001, NOW.isoformat())
    [result] = seen
    quote = result.quotes["GBPUSD"]
    assert (quote.bid, quote.ask) == (1.0, 1.0002)
    assert quote.quote_time == NOW - timedelta(seconds=1) and quote.received_at == NOW
    assert result.started_at == NOW and result.deadline == 600.0


def test_the_round_is_marked_as_history_for_the_bridge_observation(one):
    labels = []
    one.bridge.during = lambda: labels.append(bridge_observe._caller_var.get())
    one.run()
    assert labels and set(labels) == {"history"}


def test_requests_use_the_raw_name_as_one_path_segment(tmp_path):
    rig = Rig(tmp_path, symbols=["GBPUSD.a/b"])
    rig.run()
    assert {c[1] for c in rig.bridge.calls} == {"GBPUSD.a/b"}
    assert rig.times("GBPUSD.a/b")
    assert set(rig.results[0].quotes) == {"GBPUSD.a/b"}


# ---- 開始の条件と予定 -----------------------------------------------------------------


@pytest.mark.parametrize("why", ["closed", "not_ready", "state_error", "stopped", "no_symbols"])
def test_no_request_is_made_when_the_round_cannot_start(rig, why):
    tick = None
    if why == "closed":
        rig.now = datetime(2026, 12, 12, 12, 2, tzinfo=UTC)      # 土曜
    elif why == "not_ready":
        rig.state_value = "degraded"
    elif why == "state_error":
        tick = rig.tick()
        tick._state_fn = lambda conn: 1 / 0
    elif why == "stopped":
        rig.stop.set()
    else:
        rig.symbols = []
    assert rig.run(tick=tick) is True
    assert rig.bridge.calls == [] and rig.results == []


def test_the_run_is_due_two_minutes_after_each_hour(one):
    one.now = NOW.replace(minute=30)
    tick = one.tick()
    for at, runs in [(NOW.replace(hour=13, minute=1, second=59), False),
                     (NOW.replace(hour=13, minute=2), True),
                     (NOW.replace(hour=13, minute=59), False),
                     (NOW.replace(hour=14, minute=2), True)]:
        one.now = at
        one.bridge.calls.clear()
        tick.poll(at)
        assert tick.join(30)
        assert bool(one.bridge.calls) is runs, at


def test_a_held_fetch_lock_means_no_request_and_a_retry_in_ten_minutes(one):
    tick = one.tick()
    with history_fetch_lock(one.dir):
        tick._next_due = None
        tick.poll(NOW)
        assert tick.join(30)
        assert one.bridge.calls == [] and one.results == []
    assert tick._next_due == NOW + timedelta(minutes=10)
    one.now = NOW + timedelta(minutes=10)
    tick.poll(one.now)
    assert tick.join(30) and one.bridge.calls
    assert tick._next_due == NOW.replace(hour=13, minute=2)


def test_the_fetch_lock_is_held_for_the_requests_and_released_before_the_hand_over(one):
    held = []

    def probe():
        try:
            with history_fetch_lock(one.dir):
                held.append(False)
        except Exception:  # noqa: BLE001
            held.append(True)

    one.bridge.during = probe
    tick = one.tick(after_fetch=lambda conn, result: (probe(), held.append("after")))
    one.run(tick=tick)
    assert held[-2:] == [False, "after"] and all(held[:-2])


def test_a_failing_hand_over_is_not_fetched_again_before_the_next_hour(one):
    def fail(conn, result):
        raise RuntimeError("no map")

    tick = one.tick(after_fetch=fail)
    tick._next_due = None
    tick.poll(NOW)
    assert tick.join(30) and one.bridge.calls
    assert tick._next_due == NOW.replace(hour=13, minute=2)


def test_a_failure_before_the_older_months_keeps_the_round(one, monkeypatch):
    def fail(self, conn, ctx):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(mm.MarketMapFetchTick, "_backfill", fail)
    assert one.run() is True
    assert set(one.results[0].quotes) == {"GBPUSD"}


# ---- 入れる足 ----------------------------------------------------------------------


def test_the_last_bar_without_a_newer_one_is_not_stored(one):
    """形成中の足がまだ無い応答の最後の足は、途中の値かもしれない。次の回で拾う。"""
    one.bridge.script[("ohlcv", "GBPUSD")] = [
        lambda p: {**p, "bars": p["bars"][:-1]}, lambda p: {**p, "bars": []}]
    one.run()
    assert one.times("GBPUSD")[-1] == NOW.replace(hour=10, minute=0)
    one.run(NOW + HOUR)
    assert NOW.replace(hour=11, minute=0) in one.times("GBPUSD") and one.holes("GBPUSD") == []


def _old_history(payload):
    """MT5 が手元の古い履歴で答えた形: 直近の 2 本 (確定した 1 本と形成中) がまだ無い。"""
    return {**payload, "bars": payload["bars"][:-2]}


@pytest.mark.parametrize("first", [_old_history, lambda p: {**p, "bars": []},
                                   lambda p: {**p, "bars": p["bars"][:-1]}])
def test_a_symbol_without_the_latest_bar_is_asked_once_more_after_the_quotes(rig, first):
    rig.bridge.script[("ohlcv", "NZDUSD")] = [first]
    newest = []
    rig.run(tick=rig.tick(after_fetch=lambda conn, result: newest.append(
        load_progress(conn, "NZDUSD").newest_ts)))
    calls = rig.bridge.calls
    assert [c[0] for c in calls[:15]] == ["ohlcv"] * 7 + ["quote"] * 7 + ["ohlcv"]
    again = calls[14]
    before = next(c for c in calls if c[:2] == ("ohlcv", "NZDUSD"))
    assert again[1] == "NZDUSD" and again[2:4] == before[2:4]
    assert again[6] - calls[13][6] >= 5.0 and "X-Bridge-History-Request-Id" in again[4]
    assert newest == [(NOW.replace(minute=0) - HOUR).isoformat()]
    assert len(calls) == 7 + 7 + 1 + 7


def test_the_latest_bar_is_asked_again_only_once_in_a_round(one):
    one.bridge.script[("ohlcv", "GBPUSD")] = [_old_history] * 3
    one.run()
    recent = [c for c in one.bridge.of("ohlcv") if c[3] == NOW.replace(minute=0)]
    assert len(recent) == 2 and len(one.results) == 1


def test_a_failure_while_asking_again_still_hands_over_the_round(one):
    one.bridge.script[("ohlcv", "GBPUSD")] = [_old_history, httpx.Response(503, json={})]
    one.run()
    [result] = one.results
    assert "GBPUSD" in result.quotes


def test_the_older_months_are_not_asked_again_as_a_late_bar(one):
    """長い停止の後の追いつきは 1 か月ずつで、同じ回に 2 か月は進めない。"""
    one.run()
    one.run(NOW + timedelta(days=75))
    assert [c[0] for c in one.bridge.calls] == ["ohlcv", "quote", "ohlcv"]


def test_a_hole_while_catching_up_is_counted_once_in_a_round(one):
    """追いつきの窓に穴が残り、直近の足も遅れている回。頼み直すと、穴を飛ばすまでの回数が早く減る。"""
    one.run(datetime(2026, 12, 1, 13, 2, tzinfo=UTC))
    hole = datetime(2026, 12, 4, 12, tzinfo=UTC)
    one.bridge.has = lambda symbol, t: t != hole
    one.bridge.script[("ohlcv", "GBPUSD")] = [_old_history]
    one.run(NOW)
    assert one.progress("GBPUSD").forward_empty == 1
    one.run(NOW + HOUR)
    assert one.progress("GBPUSD").forward_empty == 2
    one.bridge.has = lambda symbol, t: True
    one.run(NOW + 2 * HOUR)
    assert hole in one.times("GBPUSD")


def test_a_bar_that_is_not_closed_yet_is_not_stored(one):
    one.now = NOW.replace(minute=0, second=10)          # 猶予 30 秒の前
    one.run()
    assert one.times("GBPUSD")[-1] == NOW.replace(hour=10, minute=0)


def _broken(field, value):
    def edit(payload):
        payload["bars"][5][field] = value
        return payload
    return edit


@pytest.mark.parametrize("edit", [
    _broken("open", 0), _broken("low", -1), _broken("high", 0.5), _broken("low", 1.05),
    _broken("close", "1.0"), _broken("volume", -1),
    _broken("time", "2026-12-08T00:00:00"), _broken("time", "2026-12-08T00:30:00+00:00"),
    lambda p: {**p, "symbol": "EURUSD"}, lambda p: {**p, "interval": "5m"},
    lambda p: {"detail": "x"},
], ids=["zero", "negative", "high_below_open", "low_above_open", "not_a_number", "volume",
        "naive_time", "off_grid", "other_symbol", "other_interval", "no_bars"])
def test_a_broken_response_stores_nothing_and_the_other_symbols_go_on(tmp_path, edit):
    rig = Rig(tmp_path, symbols=["GBPUSD", "AUDUSD"])
    rig.bridge.script[("ohlcv", "GBPUSD")] = [edit, edit]
    rig.run()
    assert rig.times("GBPUSD") == [] and len(rig.times("AUDUSD")) > 48
    assert set(rig.results[0].quotes) == {"GBPUSD", "AUDUSD"}


@pytest.mark.parametrize("edit", [
    lambda p: {**p, "ask": 0.9}, lambda p: {**p, "bid": 0}, lambda p: {**p, "symbol": "X"},
    lambda p: {**p, "time": "2026-12-09T12:00:00"}, lambda p: {"detail": "x"},
], ids=["crossed", "zero", "other_symbol", "naive_time", "empty"])
def test_a_broken_quote_is_not_handed_over(tmp_path, edit):
    rig = Rig(tmp_path, symbols=["GBPUSD", "AUDUSD"])
    rig.bridge.script[("quote", "GBPUSD")] = [edit]
    rig.run()
    assert set(rig.results[0].quotes) == {"AUDUSD"}


def test_a_different_value_is_counted_and_does_not_replace_the_stored_bar(one):
    one.run()
    target = NOW.replace(hour=10, minute=0)

    def edit(payload):
        for b in payload["bars"]:
            if b["time"] == target.isoformat():
                b["close"] = 1.05
        return payload

    one.bridge.script[("ohlcv", "GBPUSD")] = [edit]
    one.run(NOW + HOUR)
    assert one.progress("GBPUSD").mismatch_count == 1
    assert one.conn.execute("SELECT close FROM market_map_bars WHERE ts=?",
                            (target.isoformat(),)).fetchone()[0] == 1.02


def test_the_last_bar_of_friday_is_stored_when_the_market_reopens(one):
    """2026-12-11 (金) の閉場は 22:00Z。21:00 の足は閉場と同時に確定し、週明けに取る。"""
    one.run(datetime(2026, 12, 11, 21, 2, tzinfo=UTC))
    assert one.times("GBPUSD")[-1] == datetime(2026, 12, 11, 20, tzinfo=UTC)
    one.run(datetime(2026, 12, 13, 22, 2, tzinfo=UTC))
    assert one.times("GBPUSD")[-1] == datetime(2026, 12, 11, 21, tzinfo=UTC)
    assert one.holes("GBPUSD") == []


# ---- 追いつきと過去の分 --------------------------------------------------------------


def test_after_a_stop_the_bars_continue_from_the_newest_one_a_month_at_a_time(one):
    one.run()
    newest = one.times("GBPUSD")[-1]
    later = NOW + timedelta(days=75)
    one.run(later)
    first = one.bridge.of("ohlcv")[0]
    # 終わりは、右端の足がある開場の時刻まで進める
    edge = next(t for t in (newest + timedelta(days=31) + i * HOUR for i in range(100))
                if is_market_open(t))
    assert (first[2], first[3]) == (newest, edge)
    assert one.times("GBPUSD")[-1] == max(open_hours(newest, edge - HOUR))
    one.run(later + HOUR)
    one.run(later + 2 * HOUR)
    assert one.times("GBPUSD")[-1] == (later + 2 * HOUR).replace(minute=0) - HOUR
    assert one.holes("GBPUSD") == []


def _cut(keep):
    """応答の足を `keep(時刻)` で絞る。"""
    return lambda p: {**p, "bars": [b for b in p["bars"]
                                    if keep(datetime.fromisoformat(b["time"]))]}


def test_an_older_window_without_its_right_edge_is_asked_again(one):
    """端末の古い控えは途中で終わり、最後の足は途中の値かもしれない。"""
    half = NOW - timedelta(days=12)

    def stale(payload):
        bars = [b for b in payload["bars"] if datetime.fromisoformat(b["time"]) <= half]
        bars[-1]["close"] = 1.05
        return {**payload, "bars": bars}

    one.bridge.script[("ohlcv", "GBPUSD")] = [None, stale]
    one.run()
    asked = _back_requests(one)[0]
    cut = max(t for t in one.times("GBPUSD") if t <= half)
    assert cut < half.replace(minute=0) and one.progress("GBPUSD").backfill_to == asked[3].isoformat()
    one.run(NOW + HOUR)
    assert _back_requests(one)[0][2:4] == asked[2:4]
    assert one.holes("GBPUSD") == [] and one.progress("GBPUSD").mismatch_count == 0
    assert one.progress("GBPUSD").backfill_to == asked[2].isoformat()


@pytest.mark.parametrize("answers", [1, 3])
def test_an_older_window_with_a_hole_is_passed_only_on_the_third_answer(one, answers):
    low, high = NOW - timedelta(days=15), NOW - timedelta(days=14)
    gap = _cut(lambda t: not low <= t < high)
    one.bridge.script[("ohlcv", "GBPUSD")] = [None, gap]
    one.run()
    asked = _back_requests(one)[0]
    assert one.holes("GBPUSD")            # 取れた足は入れる
    assert one.progress("GBPUSD").backfill_to == asked[3].isoformat()
    for i in range(1, answers):
        one.bridge.script[("ohlcv", "GBPUSD")] = [None, gap]
        one.run(NOW + i * HOUR)
        assert _back_requests(one)[0][2:4] == asked[2:4]
    if answers == 1:
        one.run(NOW + HOUR)
        assert one.holes("GBPUSD") == []
    assert one.progress("GBPUSD").backfill_to == asked[2].isoformat()
    assert one.progress("GBPUSD").backfill_empty == 0
    one.run(NOW + 5 * HOUR)
    assert _back_requests(one)[0][3] < asked[3]


def test_a_partial_answer_while_catching_up_is_asked_again_from_the_same_place(one):
    one.run()
    newest = one.times("GBPUSD")[-1]
    later = NOW + timedelta(days=75)
    one.bridge.script[("ohlcv", "GBPUSD")] = [_cut(lambda t: t <= newest + timedelta(days=10))]
    one.run(later)
    first = one.bridge.of("ohlcv")[0]
    assert one.times("GBPUSD")[-1] > newest
    one.run(later + HOUR)
    assert one.bridge.of("ohlcv")[0][2:4] == first[2:4] == (newest, first[3])
    assert one.progress("GBPUSD").forward_from == first[3].isoformat()
    assert one.holes("GBPUSD") == []


def test_a_hole_while_catching_up_is_passed_on_the_third_answer(one):
    one.run()
    newest = one.times("GBPUSD")[-1]
    later = NOW + timedelta(days=75)
    missing = newest + timedelta(days=7)
    one.bridge.has = lambda s, t: t != missing
    for i in range(3):
        one.run(later + i * HOUR)
        assert one.bridge.of("ohlcv")[0][2] == newest
    one.run(later + 3 * HOUR)
    assert one.bridge.of("ohlcv")[0][2] > newest + timedelta(days=30)


def test_a_range_without_bars_ahead_is_passed_after_three_answers(one):
    one.run()
    newest = one.times("GBPUSD")[-1]
    resume = newest + timedelta(days=40)
    one.bridge.has = lambda s, t: t <= newest or t >= resume
    later = NOW + timedelta(days=90)
    for i in range(3):
        one.run(later + i * HOUR)
        assert one.bridge.of("ohlcv")[0][2] == newest
    edge = one.bridge.of("ohlcv")[0][3]
    assert one.progress("GBPUSD").forward_from == edge.isoformat()
    for i in range(3, 12):
        one.run(later + i * HOUR)
    assert one.times("GBPUSD")[-1] > resume + timedelta(days=30)


def _back_requests(rig):
    return [c for c in rig.bridge.of("ohlcv") if c[3] < rig.now.replace(minute=0)]


def test_the_older_months_resume_after_a_restart_and_stop_at_the_floor(one):
    spans = []
    for i in range(25):
        one.run(NOW + i * HOUR, tick=one.tick())       # 毎回作り直す (再起動)
        spans += [(c[2], c[3]) for c in _back_requests(one)]
        if one.progress("GBPUSD").backfill_done:
            break
    assert one.progress("GBPUSD").backfill_done == 1
    assert spans[-1][0] == datetime(2025, 5, 1, tzinfo=UTC)
    assert all(b - a <= timedelta(days=35) for a, b in spans)
    assert [b for _, b in spans] == sorted({b for _, b in spans}, reverse=True)
    assert one.times("GBPUSD")[0] == datetime(2025, 5, 1, tzinfo=UTC)
    assert one.holes("GBPUSD") == []
    one.run(NOW + 30 * HOUR)
    assert _back_requests(one) == []


def test_one_empty_answer_does_not_skip_the_month(one):
    one.bridge.script[("ohlcv", "GBPUSD")] = [None, lambda p: {**p, "bars": []}]
    one.run()
    asked = _back_requests(one)[0]
    assert one.progress("GBPUSD").backfill_to == asked[3].isoformat()
    one.run(NOW + HOUR)
    assert _back_requests(one)[0][2:4] == asked[2:4]
    assert one.holes("GBPUSD") == [] and one.progress("GBPUSD").backfill_empty == 0


def test_months_without_bars_are_passed_after_three_answers_and_the_backfill_ends(one):
    first = datetime(2026, 11, 2, tzinfo=UTC)
    one.bridge.has = lambda s, t: t >= first
    asked: list = []
    for i in range(80):
        one.run(NOW + i * HOUR)
        asked += [c[2:4] for c in _back_requests(one)]
        if one.progress("GBPUSD").backfill_done:
            break
    assert one.progress("GBPUSD").backfill_done == 1
    assert one.times("GBPUSD")[0] == first
    assert max(asked.count(span) for span in asked) == 3 and len(asked) < 65


def test_no_bar_is_lost_just_before_a_range_without_bars(one):
    """足の無い範囲を越えた後の窓は、終わりに足が無い。過去の足は確定しているので最後も入れる。"""
    resume = datetime(2026, 11, 2, tzinfo=UTC)
    last_old = datetime(2026, 8, 12, 10, tzinfo=UTC)
    one.bridge.has = lambda s, t: t >= resume or t <= last_old
    for i in range(20):
        one.run(NOW + i * HOUR)
        if one.times("GBPUSD")[0] < last_old:
            break
    assert last_old in one.times("GBPUSD")


def test_at_most_seven_older_requests_are_made_and_the_behind_symbols_go_first(tmp_path):
    rig = Rig(tmp_path, symbols=SYMS + ["EURUSD.x", "USDJPY.x"])
    rig.run()
    first = {c[1] for c in rig.bridge.calls[18:]}
    assert len(rig.bridge.calls[18:]) == 7
    rig.run(NOW + HOUR)
    second = [c[1] for c in rig.bridge.calls[18:]]
    assert len(second) == 7 and set(rig.symbols) - first <= set(second[:2])


# ---- 失敗と停止 --------------------------------------------------------------------


def _response(status, detail="x", **headers):
    return httpx.Response(status, json={"detail": detail}, headers=headers)


@pytest.mark.parametrize("step,reason", [
    (httpx.ReadTimeout("t"), "timeout"), (httpx.ConnectError("c"), "bridge_unreachable"),
    (_response(409), "bridge_busy"), (_response(503), "bridge_unavailable"),
    (_response(503, "time_rule_unverified"), "time_rule_unverified"),
    (_response(503, "time_rule_mismatch"), "time_rule_mismatch"),
    (_response(500), "bridge_error"), (_response(401), "bridge_error"),
], ids=["timeout", "unreachable", "409", "503", "unverified", "mismatch", "500", "401"])
def test_a_failure_of_the_bridge_ends_the_round(rig, step, reason, caplog):
    offset = int(NOW.timestamp() // 3600) % 7
    second = (SYMS[offset:] + SYMS[:offset])[1]
    rig.bridge.script[("ohlcv", second)] = [step]
    with caplog.at_level("INFO"):
        assert rig.run() is True
    assert len(rig.bridge.calls) == 2 and rig.results == []
    assert f"ended early: {reason}" in caplog.text


def test_a_slow_response_is_stored_and_ends_the_round(one):
    one.bridge.script[("ohlcv", "GBPUSD")] = [("slow", 2.5)]
    one.run()
    assert len(one.bridge.calls) == 1 and len(one.times("GBPUSD")) == 48
    assert one.results == []


def test_a_slow_last_quote_still_hands_over_and_skips_the_backfill(one):
    one.bridge.script[("quote", "GBPUSD")] = [("slow", 2.5)]
    one.run()
    assert len(one.bridge.calls) == 2 and set(one.results[0].quotes) == {"GBPUSD"}


@pytest.mark.parametrize("response", [
    lambda: _response(404), lambda: httpx.Response(200, content=b"<html>"),
], ids=["404", "not_json"])
def test_a_slow_answer_of_any_kind_ends_the_round(tmp_path, response, caplog):
    rig = Rig(tmp_path, symbols=["GBPUSD", "AUDUSD"])
    name = ["GBPUSD", "AUDUSD"][int(NOW.timestamp() // 3600) % 2]

    def slow(payload=None):
        rig.mono += 3
        return response()

    real = rig.bridge.__call__

    def request(url, headers=None, timeout=None):
        answer = real(url, headers=headers, timeout=timeout)
        if f"/{name}" not in url:
            return answer
        answer = slow()
        answer.request = httpx.Request("GET", url)
        return answer

    tick = rig.tick()
    tick._request = request
    with caplog.at_level("INFO"):
        rig.run(tick=tick)
    assert len(rig.bridge.calls) == 1 and "ended early: slow_response" in caplog.text


def test_the_write_does_not_wait_for_another_writer(one):
    """保護側が DB を持つ間は待たずに退く (待つと、放された直後に背景が先に書く)。"""
    protection = connect(one.path)
    protection.execute("BEGIN IMMEDIATE")
    release = threading.Timer(0.1, protection.rollback)
    seen = []

    def wait(seconds):
        if seconds == mm.WRITE_RETRY_WAIT_SEC:
            seen.append(one.times("GBPUSD"))
            release.join()
        return False

    one.on_wait = wait
    one.bridge.script[("quote", "GBPUSD")] = [None]
    started = []
    one.bridge.during = lambda: started or (started.append(True), release.start())
    one.run()
    assert seen and seen[0] == []
    assert len(one.times("GBPUSD")) > 48


def test_the_busy_timeout_is_restored_after_a_write(one):
    seen = []
    tick = one.tick(after_fetch=lambda conn, result: seen.append(
        conn.execute("PRAGMA busy_timeout").fetchone()[0]))
    one.run(tick=tick)
    assert seen == [mm.STATE_BUSY_TIMEOUT_MS]


def test_a_failure_in_the_backfill_keeps_the_quotes_of_the_round(one):
    one.bridge.script[("ohlcv", "GBPUSD")] = [None, _response(409)]
    one.run()
    assert len(one.results) == 1 and set(one.results[0].quotes) == {"GBPUSD"}


def test_a_name_the_bridge_does_not_have_skips_only_that_symbol(tmp_path):
    rig = Rig(tmp_path, symbols=["GBPUSDx", "AUDUSD"])
    rig.bridge.script[("ohlcv", "GBPUSDx")] = [
        _response(404, **{"X-Bridge-Error-Code": "symbol_unavailable"}) for _ in range(2)]
    rig.bridge.script[("quote", "GBPUSDx")] = [_response(404)]
    rig.run()
    assert rig.times("GBPUSDx") == [] and rig.times("AUDUSD")
    assert set(rig.results[0].quotes) == {"AUDUSD"}
    assert [c[1] for c in rig.bridge.calls[4:]] == ["GBPUSDx", "AUDUSD"]


@pytest.mark.parametrize("why", ["stopped", "closed", "not_ready"])
def test_the_conditions_are_checked_before_every_request(rig, why):
    def change():
        if why == "stopped":
            rig.stop.set()
        elif why == "closed":
            rig.now = datetime(2026, 12, 12, 12, tzinfo=UTC)
        else:
            rig.state_value = "degraded"

    rig.bridge.during = change
    rig.run()
    assert len(rig.bridge.calls) == 1 and rig.results == []


def test_a_round_ends_at_the_time_limit(rig, monkeypatch):
    monkeypatch.setattr(mm, "ROUND_LIMIT_SEC", 12.0)
    rig.run()
    assert len(rig.bridge.calls) == 3 and rig.mono < 12.0


def test_no_request_starts_after_the_time_limit_even_without_a_wait(one):
    """書込みなどで時間が過ぎ、間隔の待ちが要らないときも、期限の後は要求しない。"""
    @contextmanager
    def slow_write():
        yield
        one.mono += 700

    tick = one.tick()
    tick._write_scope = slow_write
    one.run(tick=tick)
    assert len(one.bridge.calls) == 1


def test_a_waiting_run_stops_when_the_stop_signal_arrives(rig):
    rig.on_wait = lambda seconds: True
    rig.run()
    assert len(rig.bridge.calls) == 1 and rig.results == []


# ---- 書込みを譲る ------------------------------------------------------------------


def test_the_write_waits_while_the_scheduler_is_writing_without_a_new_request(one):
    one.admission.request()

    def release(seconds):
        if seconds == mm.WRITE_RETRY_WAIT_SEC:
            assert one.times("GBPUSD") == []
            if one.waits.count(seconds) == 3:
                one.admission.release()
        return False

    one.on_wait = release
    one.run()
    assert one.waits.count(1.0) == 3 and len(one.times("GBPUSD")) > 48
    assert [c[0] for c in one.bridge.calls] == ["ohlcv", "quote", "ohlcv"]


def test_the_write_is_given_up_after_five_minutes(one):
    one.admission.request()
    one.run()
    assert 295 <= one.waits.count(1.0) <= 300
    assert len(one.bridge.calls) == 1 and one.times("GBPUSD") == [] and one.results == []


def test_no_transaction_is_open_while_waiting_for_the_bridge(one):
    seen = []
    other = connect(one.path)

    def probe():
        other.execute("BEGIN IMMEDIATE")
        other.rollback()
        seen.append(True)

    other.execute("PRAGMA busy_timeout=0")
    one.bridge.during = probe
    one.run()
    assert len(seen) == 3


def test_a_locked_database_is_retried(one):
    other = connect(one.path)
    other.execute("BEGIN IMMEDIATE")

    def release(seconds):
        if seconds == mm.WRITE_RETRY_WAIT_SEC and other.in_transaction:
            other.rollback()
        return False

    one.on_wait = release
    one.run()
    assert len(one.times("GBPUSD")) > 48


def test_the_importer_still_refuses_hourly_bars(tmp_path, rig):
    with pytest.raises(ValueError, match="interval"):
        mt5_import.import_mt5(rig.conn, "GBPUSD", NOW.replace(minute=0) - HOUR,
                              NOW.replace(minute=0), base_url=BASE, interval="1h")
