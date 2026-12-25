"""参照銘柄の履歴の自動取得: 条件・追いつき・失敗の扱い・書込みの再試行・既存の不変・停止。"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from agentic_fx.backtest import history_resolve, history_sync as hs, mt5_import
from agentic_fx.backtest.history_sync_plan import has_open_time
from agentic_fx.core import history_reference as hr
from agentic_fx.core.history_promote import HistoryPromoteTick
from agentic_fx.core.market_hours import is_market_open
from agentic_fx.core.writer_admission import WriteDeferred, WriterAdmission
from agentic_fx.datafeed import bridge_observe
from agentic_fx.store import alert_state, history_lease
from agentic_fx.store.db import connect, init_db
from tests.backtest.history_sync_support import (
    FakeBridge, WIDTH, grid, make_settings, seed, values)

UTC = timezone.utc
NOW = datetime(2026, 12, 9, 12, 0, 7, tzinfo=UTC)       # 水曜、開場中
SYMS = ["JP225", "US500", "DE40", "UK100", "FR40"]
BASE = "http://bridge.invalid"


@pytest.fixture(autouse=True)
def _no_wait_of_the_importer(monkeypatch):
    """要求の間隔は呼び手が空ける。取込側の待ちが呼ばれたら、待てずに失敗する。"""
    monkeypatch.setattr(mt5_import, "REREAD_WAIT_SEC", None)


class VTime:
    """待つ代わりに仮想時間を進める。要求の所要時間もここへ足す。"""

    def __init__(self):
        self.now = 0.0
        self.waits: list[float] = []

    def monotonic(self):
        return self.now

    def wait(self, seconds):
        self.waits.append(seconds)
        self.now += seconds
        return False


class Bridge:
    """`request(url, headers, timeout)` の偽物。応答は `FakeBridge` の 15m 足。

    `script[symbol]` は呼ばれるたびに 1 つ取り出す: 数なら HTTP status、`("slow", s)` なら s 秒かかる、
    例外ならそれを送出、関数なら通常の応答を渡して返り値を応答にする、None なら通常の応答。"""

    def __init__(self, vt: VTime, *, drop=lambda symbol, t: False, shift_hours=0, **kw):
        self.vt = vt
        self.inner = FakeBridge(drop=drop, **kw)
        self.calls: list[tuple[str, dict, float]] = []
        self.script: dict[str, list] = {}
        self.shift = timedelta(hours=shift_hours)
        self.during = None

    def symbols(self):
        return [c[0] for c in self.inner.calls]

    def __call__(self, url, headers=None, timeout=None):
        request = httpx.Request("GET", url)
        self.calls.append((url, dict(headers or {}), timeout))
        if self.during is not None:
            self.during()
        symbol = url.split("/ohlcv/")[1].split("?")[0]
        step = self.script.get(symbol, [None])
        step = step.pop(0) if step else None
        if isinstance(step, BaseException):
            raise step
        if isinstance(step, tuple) and step[0] == "slow":
            self.vt.now += step[1]
        elif isinstance(step, str):          # bridge の固定 error code つきの 404
            return httpx.Response(404, json={"detail": "x"}, request=request,
                                  headers={"X-Bridge-Error-Code": step})
        elif isinstance(step, int):
            return httpx.Response(step, json={"detail": "x"}, request=request)
        elif isinstance(step, dict):
            return httpx.Response(503, json=step, request=request)
        payload = self.inner(url)
        if callable(step):
            payload = step(payload)
        if self.shift:
            for bar in payload["bars"]:
                bar["time"] = (datetime.fromisoformat(bar["time"]) + self.shift).isoformat()
        return httpx.Response(200, json=payload, request=request)


class Rig:
    def __init__(self, tmp_path, *, symbols=SYMS, now=NOW, **bridge_kw):
        self.path = tmp_path / "agentic.db"
        self.conn = connect(self.path)
        init_db(self.conn)
        self.now = now
        self.vt = VTime()
        self.bridge = Bridge(self.vt, **bridge_kw)
        self.stop = threading.Event()
        self.symbols = list(symbols)
        self.state_value = "ready"
        self.admission = WriterAdmission()
        self.open = is_market_open

    def seed(self, until, *, symbols=None, since=None, skip=lambda t: False):
        since = since or until - timedelta(days=25)
        for s in symbols or self.symbols:
            seed(self.conn, s, since, until, skip=skip)

    def tick(self, **kw):
        kw.setdefault("clock", lambda: self.now)
        kw.setdefault("wait", self.vt.wait)
        return hr.HistoryReferenceTick(
            open_conn=lambda: connect(self.path), symbols=self.symbols, base_interval="15m",
            base_url=BASE, state_fn=lambda conn: self.state_value, admission=self.admission,
            stop_event=self.stop, monotonic=self.vt.monotonic,
            request=self.bridge, is_open=lambda t: self.open(t), **kw)

    def poll(self, tick, minutes):
        """`minutes` 分後に poll し、終わるまで待つ (時計も同じ時刻にする)。"""
        self.now = NOW + timedelta(minutes=minutes)
        tick.poll(self.now)
        assert tick.join(30)

    def bars(self, symbol):
        return [r[0] for r in self.conn.execute(
            "SELECT bar_time FROM ohlcv_history WHERE symbol=? AND interval='15m' AND "
            "source='mt5' ORDER BY bar_time", (symbol,))]

    def state(self):
        raw = alert_state.get(self.conn, alert_state.HISTORY_REFERENCE_STATE_KEY)
        return json.loads(raw) if raw else None

    def expected(self, symbol, start, end, drop=lambda s, t: False):
        return [t.isoformat() for t in grid(start, end)
                if is_market_open(t) and not drop(symbol, t)]

    def end(self):
        width = 900
        return datetime.fromtimestamp(
            (self.now.timestamp() - 1800) // width * width, UTC)

    def snapshot(self):
        tables = ("history_conflicts", "history_sync_series_state", "history_sync_gaps",
                  "history_sync_resume", "history_revisions", "history_sync_runs")
        return {t: [tuple(r) for r in self.conn.execute(f"SELECT * FROM {t}")] for t in tables}


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def _midnight(dt):
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


# ---- 条件 -------------------------------------------------------------------------


def _settings(**kw):
    s = make_settings(watch=kw.pop("watch", ("JP225",)), interval=kw.pop("interval", "15m"),
                      eval_source=kw.pop("eval_source", "mt5"))
    datafeed = s.datafeed.model_copy(update={"primary": kw.pop("primary", "mt5")})
    sync = s.backtest.history_sync.model_copy(update={"auto_enabled": kw.pop("auto", True)})
    backtest = s.backtest.model_copy(update={"history_sync": sync})
    return s.model_copy(update={"datafeed": datafeed, "backtest": backtest})


@pytest.mark.parametrize("kw,expected", [
    ({}, True), ({"auto": False}, False), ({"primary": "yfinance"}, False),
    ({"eval_source": "none"}, False), ({"watch": ()}, False),
    ({"watch": ("USDJPY",)}, False), ({"interval": "1h"}, False)])
def test_the_reference_fetch_runs_only_for_an_eligible_configuration(kw, expected):
    assert hr.eligible_reference(_settings(**kw)) is expected


def test_reference_symbols_keep_the_configured_order_without_duplicates_or_trading_pairs():
    s = _settings(watch=("US500", "USDJPY", "JP225", "US500"))
    assert hr.reference_symbols(s) == ["US500", "JP225"]


def test_the_first_round_waits_ten_minutes_after_start(rig):
    t = rig.tick()
    rig.seed(rig.end())
    t.poll(NOW + timedelta(minutes=9, seconds=59))
    assert t.join(5) and rig.bridge.calls == []
    rig.poll(t, 10)
    assert rig.bridge.calls


@pytest.mark.parametrize("why", ["closed", "not_ready", "stopped"])
def test_no_request_is_made_when_the_round_cannot_start(rig, why):
    rig.seed(rig.end())
    if why == "closed":
        rig.open = lambda t: False
    elif why == "not_ready":
        rig.state_value = "degraded"
    else:
        rig.stop.set()
    assert rig.tick().run_once() is False
    assert rig.bridge.calls == [] and rig.state() is None


def test_the_next_round_after_one_that_could_not_start_is_ten_minutes_later(rig):
    rig.open = lambda t: False
    t = rig.tick()
    rig.poll(t, 10)
    rig.open = is_market_open
    rig.seed(rig.end())
    rig.now = NOW + timedelta(minutes=19, seconds=59)
    t.poll(rig.now)
    assert t.join(5) and rig.bridge.calls == []
    rig.poll(t, 20)
    assert rig.bridge.calls


def test_the_outage_state_is_read_through_the_threads_own_connection(rig):
    seen = []
    rig.seed(rig.end())
    t = rig.tick()
    t._state_fn = lambda conn: (seen.append(conn), "ready")[1]
    t.run_once()
    assert seen and all(c is not rig.conn for c in seen)


def test_the_round_stops_asking_when_the_market_closes_midway(rig):
    rig.seed(rig.end() - timedelta(days=3))
    calls = {"n": 0}

    def closes_after_two(t):
        return is_market_open(t) and not (calls["n"] >= 2 and t == rig.now)

    rig.open = closes_after_two
    rig.bridge.during = lambda: calls.__setitem__("n", calls["n"] + 1)
    assert rig.tick().run_once() is True
    assert len(rig.bridge.calls) == 2
    state = rig.state()
    assert state["reason"] == "market_closed" and state["last_ok_at"] is None


# ---- 追いつき ----------------------------------------------------------------------


def _daily_break(symbol, t):
    return t.hour == 22


def test_five_symbols_twelve_trading_days_behind_catch_up_in_one_round(tmp_path):
    rig = Rig(tmp_path, drop=_daily_break)
    until = rig.end() - timedelta(days=16)
    rig.seed(until, skip=lambda t: _daily_break("", t))
    before = {s: len(rig.bars(s)) for s in SYMS}
    assert rig.tick().run_once() is True
    state = rig.state()
    assert state["reason"] is None and state["last_ok_at"] is not None
    for s in SYMS:
        got = rig.bars(s)
        want = rig.expected(s, until - timedelta(days=25), rig.end(), _daily_break)
        assert got == want, s
        assert len(got) > before[s]
        assert state["symbols"][s]["result"] == "ok"
        assert state["symbols"][s]["last_bar"] == got[-1]
    urls = [c[0] for c in rig.bridge.calls]
    assert 60 <= len(set(urls)) <= 80 and len(urls) - len(set(urls)) <= 2 * len(SYMS)   # 金曜の窓
    assert rig.vt.now < hr.ROUND_LIMIT_SEC


def test_every_request_uses_a_fresh_id_the_history_caller_and_the_timeout(rig):
    rig.seed(rig.end() - timedelta(days=2))
    seen_callers = []
    rig.bridge.during = lambda: seen_callers.append(bridge_observe.current_caller())
    assert rig.tick().run_once() is True
    ids = [h["X-Bridge-History-Request-Id"] for _u, h, _t in rig.bridge.calls]
    assert len(ids) > 3 and len(set(ids)) == len(ids)
    assert all(hr_id.isalnum() and len(hr_id) <= 128 for hr_id in ids)
    assert {t for _u, _h, t in rig.bridge.calls} == {5.0}
    assert set(seen_callers) == {"history"}


def test_requests_start_at_least_five_seconds_apart_and_are_never_concurrent(rig):
    rig.seed(rig.end() - timedelta(days=2))
    starts = []
    rig.bridge.during = lambda: starts.append(rig.vt.now)
    assert rig.tick().run_once() is True
    assert len(starts) > 3
    assert all(b - a >= 5.0 for a, b in zip(starts, starts[1:]))


def test_a_slow_symbol_ends_the_round_and_the_others_advance_in_a_few_rounds(rig):
    rig.seed(rig.end() - timedelta(days=4))
    rig.bridge.script["JP225"] = [("slow", 3.0)] * 50
    t = rig.tick()
    order = []
    for n in range(5):
        rig.now = NOW + timedelta(hours=n)
        rig.vt.now = 0.0
        t.run_once()
        order.append(rig.state()["reason"])
    state = rig.state()
    assert "slow_response" in order
    recent = (NOW - timedelta(hours=1)).isoformat()
    assert all(state["symbols"][s]["last_bar"] >= recent for s in SYMS if s != "JP225")


def test_the_starting_symbol_rotates_with_the_hour(rig):
    rig.seed(rig.end())
    t = rig.tick()
    firsts = []
    for n in range(3):
        rig.now = NOW + timedelta(hours=n)
        rig.bridge.inner.calls.clear()
        t.run_once()
        firsts.append(rig.bridge.inner.calls[0][0])
    assert len(set(firsts)) == 3


def test_a_symbol_with_no_history_or_only_old_history_is_skipped_without_a_request(rig):
    rig.seed(rig.end(), symbols=["JP225"])
    rig.seed(rig.end() - timedelta(days=90), symbols=["US500"], since=rig.end() - timedelta(days=120))
    rig.symbols = ["JP225", "US500", "DE40"]
    assert rig.tick().run_once() is True
    state = rig.state()["symbols"]
    assert state["US500"]["result"] == "skipped" and state["US500"]["reason"] == "too_old"
    assert state["DE40"]["result"] == "skipped" and state["DE40"]["reason"] == "no_history"
    assert {s for s in rig.bridge.symbols()} == {"JP225"}


def test_a_day_with_fewer_than_twelve_bars_is_not_a_starting_point(rig):
    until = _midnight(rig.end() - timedelta(days=1)) + timedelta(hours=1)
    rig.seed(until, symbols=["JP225"], since=until - timedelta(days=5))
    rig.symbols = ["JP225"]
    assert rig.tick().run_once() is True
    first_url = rig.bridge.calls[0][0]
    assert _midnight(until - timedelta(days=1)).date().isoformat() in first_url.replace("%3A", ":")


# ---- 失敗の扱い ------------------------------------------------------------------


def test_a_failed_window_stops_the_symbol_and_the_next_round_resumes_from_it(rig):
    rig.symbols = ["JP225"]
    until = rig.end() - timedelta(days=5)
    rig.seed(until)
    rig.bridge.script["JP225"] = [None, None, ("slow", 0.0), RuntimeError("boom")]
    assert rig.tick().run_once() is True
    first = rig.state()["symbols"]["JP225"]
    assert first["result"] in ("failed", "partial") and first["reason"] == "fetch_failed"
    done = rig.bars("JP225")[-1]
    rig.vt.now = 0.0
    assert rig.tick().run_once() is True
    assert rig.bars("JP225") == rig.expected("JP225", until - timedelta(days=25), rig.end())
    assert rig.bars("JP225")[-1] > done and rig.state()["symbols"]["JP225"]["result"] == "ok"


@pytest.mark.parametrize("step,reason", [
    (httpx.ReadTimeout("t"), "timeout"), (httpx.ConnectError("c"), "bridge_unreachable"),
    (409, "bridge_busy"), ({"detail": "time_rule_mismatch"}, "time_rule_mismatch"),
    ({"detail": "time_rule_unverified"}, "time_rule_unverified"),
    ({"detail": "MT5 not connected"}, "bridge_unavailable"), (500, "bridge_error")])
def test_these_failures_end_the_round_and_the_next_request_waits_an_hour(rig, step, reason):
    rig.seed(rig.end() - timedelta(days=3))
    for symbol in SYMS:
        rig.bridge.script[symbol] = [step]
    t = rig.tick()
    rig.poll(t, 10)
    assert len(rig.bridge.calls) == 1
    assert rig.state()["reason"] == reason and rig.state()["last_ok_at"] is None
    rig.now = NOW + timedelta(minutes=69, seconds=59)
    t.poll(rig.now)
    assert t.join(30) and len(rig.bridge.calls) == 1
    rig.poll(t, 70)
    assert len(rig.bridge.calls) > 1


def test_a_not_found_symbol_fails_alone_and_the_next_symbol_continues(rig):
    rig.seed(rig.end() - timedelta(days=2))
    rig.bridge.script["US500"] = ["symbol_unavailable"]
    assert rig.tick().run_once() is True
    state = rig.state()
    assert state["reason"] is None
    assert state["symbols"]["US500"]["reason"] == "symbol_not_found"
    assert state["symbols"]["US500"]["result"] == "failed"
    assert {s: v["result"] for s, v in state["symbols"].items() if s != "US500"} == {
        s: "ok" for s in SYMS if s != "US500"}


def test_an_invalid_response_fails_the_symbol_and_the_round_goes_on(rig, monkeypatch):
    rig.seed(rig.end() - timedelta(days=2))
    original = rig.bridge.inner.__call__

    def bad(url):
        if "/ohlcv/US500" in url:
            return {"symbol": "US500", "interval": "15m", "bars": "nope"}
        return original(url)

    rig.bridge.inner = type("B", (), {"__call__": staticmethod(bad), "calls": []})()
    assert rig.tick().run_once() is True
    state = rig.state()["symbols"]
    assert state["US500"]["reason"] == "invalid_response" and state["JP225"]["result"] == "ok"


def test_a_response_over_two_seconds_is_written_and_then_the_round_ends(rig):
    rig.symbols = ["JP225", "US500"]
    until = rig.end() - timedelta(days=1)
    rig.seed(until)
    rig.bridge.script["JP225"] = [("slow", 2.5)]
    rig.vt.now = 0.0
    t = rig.tick()
    t._clock = lambda: NOW      # 回す順を固定する
    assert t.run_once() is True
    state = rig.state()
    assert state["reason"] == "slow_response"
    jp = state["symbols"]["JP225"]
    assert jp["inserted"] > 0 and "US500" not in state["symbols"]
    assert rig.bars("JP225")[-1] > rig.expected("JP225", until - timedelta(days=25), until)[-1]


def test_a_round_ends_when_its_ten_minutes_are_used_up(rig):
    rig.seed(rig.end() - timedelta(days=40))
    assert rig.tick().run_once() is True
    assert rig.state()["reason"] == "time_budget"
    assert rig.vt.now <= hr.ROUND_LIMIT_SEC + 1


# ---- 既存の不変・食い違い -------------------------------------------------------------


def test_rows_that_differ_are_left_alone_and_reported_while_missing_bars_are_added(tmp_path):
    rig = Rig(tmp_path, shift=0.0)
    rig.symbols = ["JP225"]
    until = rig.end() - timedelta(days=2)
    rig.seed(until)
    rig.conn.execute(
        "UPDATE ohlcv_history SET close=close+0.001, high=high+0.001 WHERE bar_time=?",
        (rig.expected("JP225", until - timedelta(days=1), until)[-1],))
    rig.conn.commit()
    before = rig.snapshot()
    rows = {r[0]: tuple(r) for r in rig.conn.execute(
        "SELECT bar_time,open,high,low,close,volume FROM ohlcv_history WHERE symbol='JP225'")}
    assert rig.tick().run_once() is True
    after_rows = {r[0]: tuple(r) for r in rig.conn.execute(
        "SELECT bar_time,open,high,low,close,volume FROM ohlcv_history WHERE symbol='JP225'")}
    assert {k: v for k, v in after_rows.items() if k in rows} == rows
    assert rig.snapshot() == before
    assert len(after_rows) > len(rows)
    mismatch = rig.state()["symbols"]["JP225"]["mismatch"]
    assert mismatch["count"] == 1 and mismatch["day"] == until.date().isoformat()


def test_a_manual_sync_after_the_automatic_fetch_completes_without_conflicts(tmp_path):
    rig = Rig(tmp_path)
    rig.symbols = ["JP225"]
    until = rig.end() - timedelta(days=2)
    rig.seed(until)
    assert rig.tick().run_once() is True
    clock_calls = []
    result = hs.run_sync(
        rig.conn, make_settings(watch=("JP225",)), now=rig.now, fetch=FakeBridge(),
        until_done=False, rescan=False, monotonic=lambda: 0.0,
        sleep=lambda s: clock_calls.append(s))
    assert result.conflicted == 0
    assert rig.conn.execute("SELECT COUNT(*) FROM history_conflicts").fetchone()[0] == 0


def test_a_first_window_shifted_by_an_hour_adds_not_a_single_bar(tmp_path):
    rig = Rig(tmp_path, shift_hours=1)
    rig.symbols = ["JP225"]
    until = rig.end() - timedelta(days=3)
    rig.seed(until)
    before = rig.bars("JP225")
    snapshot = rig.snapshot()
    assert rig.tick().run_once() is True
    assert rig.bars("JP225") == before and rig.snapshot() == snapshot
    assert rig.state()["symbols"]["JP225"]["reason"] in (
        "conflict_circuit_open", "inspection_insufficient")


def test_a_first_window_with_too_little_overlap_adds_nothing(tmp_path):
    rig = Rig(tmp_path, drop=lambda s, t: True)
    rig.symbols = ["JP225"]
    until = rig.end() - timedelta(days=3)
    rig.seed(until)
    before = rig.bars("JP225")
    assert rig.tick().run_once() is True
    assert rig.bars("JP225") == before
    assert rig.state()["symbols"]["JP225"]["reason"] == "inspection_insufficient"


def test_later_windows_of_the_same_round_do_not_need_an_overlap(tmp_path):
    rig = Rig(tmp_path)
    rig.symbols = ["JP225"]
    until = rig.end() - timedelta(days=4)
    rig.seed(until)
    assert rig.tick().run_once() is True
    assert rig.bars("JP225") == rig.expected("JP225", until - timedelta(days=25), rig.end())


# ---- 見直し -------------------------------------------------------------------------


def test_a_hole_inside_twenty_one_days_is_filled_by_the_review_cycle(tmp_path):
    rig = Rig(tmp_path)
    rig.symbols = ["JP225"]
    hole_day = _midnight(rig.end() - timedelta(days=9))
    hole = lambda t: hole_day <= t < hole_day + timedelta(days=1)       # noqa: E731
    rig.seed(rig.end(), skip=hole)
    t = rig.tick()
    for n in range(20):
        rig.vt.now = 0.0
        rig.now = NOW + timedelta(minutes=10 + 61 * n)
        t.run_once()
        if all(b in rig.bars("JP225") for b in rig.expected(
                "JP225", hole_day, hole_day + timedelta(days=1))):
            break
    assert rig.bars("JP225") == rig.expected("JP225", rig.end() - timedelta(days=25), rig.end())
    assert rig.state()["symbols"]["JP225"]["review_day"] is not None


def test_a_day_passed_with_an_empty_response_is_filled_after_the_terminal_catches_up(tmp_path):
    rig = Rig(tmp_path)
    rig.symbols = ["JP225"]
    rig.seed(rig.end())
    day = _midnight(rig.end() - timedelta(days=5))
    skipped = lambda t: day <= t < day + timedelta(days=1)          # noqa: E731
    rig.conn.execute("DELETE FROM ohlcv_history WHERE bar_time>=? AND bar_time<?",
                     (day.isoformat(), (day + timedelta(days=1)).isoformat()))
    rig.conn.commit()
    rig.bridge.inner.drop = lambda symbol, t: skipped(t)
    t = rig.tick()
    for n in range(24):
        rig.vt.now = 0.0
        rig.now = NOW + timedelta(minutes=10 + 61 * n)
        t.run_once()
    assert not any(day.isoformat() <= b < (day + timedelta(days=1)).isoformat()
                   for b in rig.bars("JP225"))
    rig.bridge.inner.drop = lambda symbol, t: False
    for n in range(24, 48):
        rig.vt.now = 0.0
        rig.now = NOW + timedelta(minutes=10 + 61 * n)
        t.run_once()
    assert all(b in rig.bars("JP225")
               for b in rig.expected("JP225", day, day + timedelta(days=1)))


def test_the_review_day_advances_only_on_success_and_skips_closed_days(tmp_path):
    rig = Rig(tmp_path)
    rig.symbols = ["JP225"]
    rig.seed(rig.end())
    t = rig.tick()
    t.run_once()
    first = rig.state()["symbols"]["JP225"]["review_day"]
    assert first >= (rig.now.date() - timedelta(days=21)).isoformat()
    rig.bridge.script["JP225"] = [None, 500]
    rig.vt.now = 0.0
    t.run_once()
    assert rig.state()["symbols"]["JP225"]["review_day"] == first
    seen = {first}
    for _ in range(14):
        rig.vt.now = 0.0
        t.run_once()
        seen.add(rig.state()["symbols"]["JP225"]["review_day"])
    days = sorted(seen)
    assert all(has_open_time(_midnight(datetime.fromisoformat(d).replace(tzinfo=UTC)),
                             _midnight(datetime.fromisoformat(d).replace(tzinfo=UTC))
                             + timedelta(days=1)) for d in days)
    assert len(days) > 5
    assert days[-1] <= (rig.now.date() - timedelta(days=2)).isoformat()


def test_the_review_wraps_back_to_twenty_one_days_after_reaching_two_days_ago(tmp_path):
    rig = Rig(tmp_path)
    rig.symbols = ["JP225"]
    rig.seed(rig.end())
    two_days_ago = (rig.now.date() - timedelta(days=2)).isoformat()
    t = rig.tick()
    t.run_once()
    state = alert_state.get(rig.conn, alert_state.HISTORY_REFERENCE_STATE_KEY)
    data = json.loads(state)
    data["symbols"]["JP225"]["review_day"] = two_days_ago
    alert_state.set(rig.conn, alert_state.HISTORY_REFERENCE_STATE_KEY, json.dumps(data), now=rig.now)
    rig.conn.commit()
    rig.vt.now = 0.0
    t.run_once()
    assert rig.state()["symbols"]["JP225"]["review_day"] <= (
        rig.now.date() - timedelta(days=19)).isoformat()


def test_a_missed_round_does_not_make_the_review_skip_a_day(tmp_path):
    rig = Rig(tmp_path)
    rig.symbols = ["JP225"]
    rig.seed(rig.end())
    t = rig.tick()
    t.run_once()
    first = rig.state()["symbols"]["JP225"]["review_day"]
    rig.now = NOW + timedelta(hours=7)
    rig.vt.now = 0.0
    t.run_once()
    second = rig.state()["symbols"]["JP225"]["review_day"]
    gap = (datetime.fromisoformat(second) - datetime.fromisoformat(first)).days
    assert 1 <= gap <= 3         # 閉場の日だけ飛ぶ


# ---- 書込みの待ち -----------------------------------------------------------------------


def _busy_lease(monkeypatch, state):
    real = history_lease.history_mutation_lease

    def lease(conn):
        if state["busy"]:
            raise history_lease.HistoryLeaseBusy("held")
        return real(conn)

    monkeypatch.setattr("agentic_fx.store.history_import.history_mutation_lease", lease)


def test_a_busy_lease_is_waited_out_and_the_write_is_redone_without_asking_again(
        tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    rig.symbols = ["JP225"]
    until = rig.end() - timedelta(days=1)
    rig.seed(until)
    state = {"busy": True}
    _busy_lease(monkeypatch, state)
    original_wait = rig.vt.wait
    waits = []

    def wait(seconds):
        waits.append(seconds)
        if len(waits) >= 2:
            state["busy"] = False
        return original_wait(seconds)

    t = rig.tick()
    t._wait_for = wait
    assert t.run_once() is True
    assert rig.bars("JP225") == rig.expected("JP225", until - timedelta(days=25), rig.end())
    assert [w for w in waits if w == hr.WRITE_RETRY_WAIT_SEC]
    urls = [c[0] for c in rig.bridge.calls]
    assert urls.count(urls[0]) == 1
    assert rig.state()["symbols"]["JP225"]["inserted"] == len(rig.bars("JP225")) - len(
        rig.expected("JP225", until - timedelta(days=25), until))


def test_a_lease_that_stays_busy_for_five_minutes_ends_the_round(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    rig.symbols = ["JP225", "US500"]
    rig.seed(rig.end() - timedelta(days=1))
    _busy_lease(monkeypatch, {"busy": True})
    before = rig.bars("JP225")
    assert rig.tick().run_once() is True
    assert rig.bars("JP225") == before
    state = rig.state()
    assert state["reason"] == "database_busy" and state["last_ok_at"] is None
    assert len(rig.bridge.calls) == 1
    assert 270 <= sum(w for w in rig.vt.waits if w == hr.WRITE_RETRY_WAIT_SEC) <= 300


def test_the_state_write_waits_only_briefly_for_the_database(tmp_path):
    rig = Rig(tmp_path)
    rig.seed(rig.end())
    blocker = connect(rig.path)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        assert rig.tick().run_once() is False
        assert time.monotonic() - started < 3.0
    finally:
        blocker.rollback()
        blocker.close()


def test_a_deferred_state_write_is_retried_in_ten_minutes(rig):
    import contextlib
    rig.seed(rig.end())

    @contextlib.contextmanager
    def scope():
        raise WriteDeferred()
        yield

    t = rig.tick(write_scope=scope)
    rig.poll(t, 10)
    assert rig.state() is None
    calls = len(rig.bridge.calls)
    rig.now = NOW + timedelta(minutes=19, seconds=59)
    t.poll(rig.now)
    assert t.join(30) and len(rig.bridge.calls) == calls
    rig.poll(t, 20)
    assert len(rig.bridge.calls) > calls


# ---- 停止・隔離 ------------------------------------------------------------------


def test_a_stop_during_the_wait_between_requests_ends_the_thread_at_once(tmp_path):
    rig = Rig(tmp_path)
    rig.seed(rig.end() - timedelta(days=3))
    t = rig.tick(wait=lambda seconds: rig.stop.wait(seconds))     # 実際の待ち (停止で中断できる)
    first_done = threading.Event()
    rig.bridge.during = first_done.set
    t.poll(NOW + timedelta(minutes=10))
    assert first_done.wait(10)
    started = time.monotonic()
    rig.stop.set()
    assert t.join(hr.HTTP_TIMEOUT_SEC + 2)
    assert time.monotonic() - started < 2.0
    assert len(rig.bridge.calls) == 1


def test_the_join_limit_in_the_service_covers_the_http_timeout_plus_two_seconds():
    from agentic_fx.service import _ECON_WORKER_JOIN_TIMEOUT_SEC
    assert _ECON_WORKER_JOIN_TIMEOUT_SEC >= hr.HTTP_TIMEOUT_SEC + 2


def test_a_hanging_request_does_not_hold_poll_or_the_trade_side_promotion(tmp_path):
    rig = Rig(tmp_path)
    rig.seed(rig.end())
    entered, release = threading.Event(), threading.Event()
    rig.bridge.during = lambda: (entered.set(), release.wait(20))
    t = rig.tick()
    t.poll(NOW + timedelta(minutes=10))
    assert entered.wait(10)
    started = time.monotonic()
    t.poll(NOW + timedelta(minutes=11))
    promote = HistoryPromoteTick(
        open_conn=lambda: connect(rig.path), pairs=["USDJPY"], base_interval="15m",
        reconcile="1h", admission=rig.admission, clock=lambda: rig.now)
    assert promote.run_once() in (True, False)
    assert time.monotonic() - started < 3.0
    release.set()
    rig.stop.set()
    assert t.join(10)


def test_an_exception_in_the_request_is_a_symbol_failure_not_a_thread_crash(rig):
    rig.seed(rig.end() - timedelta(days=1))
    rig.bridge.script["JP225"] = [ValueError("secret-bearing text")]
    t = rig.tick()
    t.poll(NOW + timedelta(minutes=10))
    assert t.join(30)
    state = rig.state()
    assert state["symbols"]["JP225"]["reason"] == "fetch_failed"
    assert "secret" not in json.dumps(state)


def test_a_crash_in_a_round_is_swallowed_and_retried_in_ten_minutes(rig, monkeypatch):
    rig.seed(rig.end())
    t = rig.tick()
    monkeypatch.setattr(t, "run_once", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    t.poll(NOW + timedelta(minutes=10))
    assert t.join(5)
    t.poll(NOW + timedelta(minutes=19, seconds=59))
    assert t.join(5)
    assert t._next_due == rig.now + timedelta(minutes=10)


# ---- 夏時間・日境界 ---------------------------------------------------------------------


@pytest.mark.parametrize("now", [
    datetime(2026, 3, 11, 12, 0, 7, tzinfo=UTC),     # 米国の夏時間の開始 (3/8) を跨ぐ
    datetime(2026, 11, 4, 12, 0, 7, tzinfo=UTC),     # 終了 (11/1) を跨ぐ
    datetime(2026, 12, 8, 0, 20, 7, tzinfo=UTC)])    # 日境界の直後
def test_no_bar_is_lost_or_duplicated_across_dst_changes_and_day_boundaries(tmp_path, now):
    rig = Rig(tmp_path, now=now)
    rig.symbols = ["JP225"]
    until = rig.end() - timedelta(days=9)
    rig.seed(until)
    assert rig.tick().run_once() is True
    got = rig.bars("JP225")
    assert got == rig.expected("JP225", until - timedelta(days=25), rig.end())
    assert len(got) == len(set(got))


def test_a_configuration_whose_trading_pair_is_not_usdjpy_fetches_usdjpy_as_a_reference(tmp_path):
    base = _settings(watch=("USDJPY", "JP225", "EURUSD"))
    s = base.model_copy(update={"pairs": ["EURUSD"]})
    assert hr.eligible_reference(s)
    assert hr.reference_symbols(s) == ["USDJPY", "JP225"]
    rig = Rig(tmp_path, symbols=hr.reference_symbols(s))
    until = rig.end() - timedelta(days=3)
    rig.seed(until)
    assert rig.tick().run_once() is True
    assert rig.state()["reason"] is None
    assert set(rig.state()["symbols"]) == {"USDJPY", "JP225"}
    assert rig.bars("USDJPY") == rig.expected("USDJPY", until - timedelta(days=25), rig.end())


# ---- 実物の bridge (偽の MT5) との結合 ------------------------------------------------


def _bridge_python():
    from pathlib import Path
    import subprocess
    root = Path(__file__).resolve().parents[2]
    common = subprocess.run(["git", "-C", str(root), "rev-parse", "--git-common-dir"],
                            capture_output=True, text=True).stdout.strip()
    for base in (root, (root / common).resolve().parent):
        python = base / "mt5_bridge" / ".venv" / "bin" / "python"
        if python.exists():
            return python
    return None


def test_a_native_call_that_does_not_return_blocks_a_second_history_request(tmp_path, monkeypatch):
    import socket
    import subprocess
    import sys
    from pathlib import Path
    python = _bridge_python()
    if python is None:
        pytest.skip("bridge の venv が無い")
    root = Path(__file__).resolve().parents[2]
    state = tmp_path / "bridge"
    state.mkdir()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    harness = Path(__file__).with_name("history_reference_bridge_harness.py")
    proc = subprocess.Popen([str(python), str(harness), str(root / "mt5_bridge"), str(port),
                             str(state)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 30
        while not (state / "ready").exists():
            assert proc.poll() is None, proc.stderr.read().decode()[-2000:]
            assert time.monotonic() < deadline
            time.sleep(0.1)
        time.sleep(0.5)
        monkeypatch.setattr(hr, "HTTP_TIMEOUT_SEC", 0.6)
        rig = Rig(tmp_path)
        rig.symbols = ["JP225"]
        rig.seed(rig.end() - timedelta(days=1))
        tick = hr.HistoryReferenceTick(
            open_conn=lambda: connect(rig.path), symbols=["JP225"], base_interval="15m",
            base_url=f"http://127.0.0.1:{port}", state_fn=lambda c: "ready",
            stop_event=rig.stop, clock=lambda: rig.now, wait=lambda s: False)
        assert tick.run_once() is True
        assert rig.state()["reason"] == "timeout"
        for _ in range(2):
            assert tick.run_once() is True
            assert rig.state()["reason"] == "bridge_busy"
        assert len((state / "calls").read_text().split()) == 1
    finally:
        (state / "release").write_text("1")
        proc.terminate()
        proc.wait(10)


def test_a_round_with_a_failed_symbol_is_not_a_complete_one(rig):
    rig.seed(rig.end() - timedelta(hours=2), symbols=SYMS[1:])
    tick = rig.tick()
    rig.poll(tick, 10)                       # 履歴の無い銘柄は要求しないだけで、失敗ではない
    first = rig.state()
    assert first["symbols"][SYMS[0]]["result"] == "skipped"
    assert first["last_ok_at"] is not None

    rig.bridge.script[SYMS[2]] = ["symbol_unavailable"]
    rig.poll(tick, 80)
    second = rig.state()

    assert second["reason"] is None and second["symbols"][SYMS[2]]["result"] == "failed"
    assert second["last_ok_at"] == first["last_ok_at"]


def test_a_reported_difference_is_cleared_once_the_same_day_matches(tmp_path):
    rig = Rig(tmp_path, symbols=["US500"])
    rig.seed(rig.end() - timedelta(hours=2))
    day = rig.end().date().isoformat()
    target = rig.bars("US500")[-1]
    before = rig.conn.execute("SELECT volume FROM ohlcv_history WHERE symbol='US500' AND "
                              "interval='15m' AND bar_time=?", (target,)).fetchone()[0]

    def put(volume):
        rig.conn.execute("UPDATE ohlcv_history SET volume=? WHERE symbol='US500' AND "
                         "interval='15m' AND bar_time=?", (volume, target))
        rig.conn.commit()

    put(before + 1)
    tick = rig.tick()
    rig.poll(tick, 10)
    found = rig.state()["symbols"]["US500"]["mismatch"]
    assert (found["day"], found["count"], found["seen"]) == (day, 1, NOW.date().isoformat())

    put(before)
    rig.poll(tick, 80)
    assert rig.state()["symbols"]["US500"]["mismatch"] is None


@pytest.mark.parametrize("broken", [
    '{"version": 1, "symbols": []}', '{"version": 1}', "not json", "[]",
    '{"version": 1, "symbols": {"US500": 3}}',
    '{"version": 1, "symbols": {"US500": {"mismatch": [], "review_day": 5}}}'])
def test_a_broken_record_is_replaced_by_the_next_round(tmp_path, broken):
    rig = Rig(tmp_path, symbols=["US500"])
    rig.seed(rig.end() - timedelta(hours=2))
    alert_state.set(rig.conn, alert_state.HISTORY_REFERENCE_STATE_KEY, broken, now=NOW)

    assert rig.tick().run_once() is True

    state = rig.state()
    assert state["symbols"]["US500"]["result"] == "ok" and state["last_ok_at"] is not None


def test_a_reported_difference_expires_when_the_day_can_no_longer_be_compared(tmp_path):
    rig = Rig(tmp_path, symbols=["US500"])
    rig.seed(rig.end() - timedelta(hours=2))

    def record(seen):
        alert_state.set(rig.conn, alert_state.HISTORY_REFERENCE_STATE_KEY, json.dumps({
            "version": 1, "symbols": {"US500": {"mismatch": {
                "day": "2026-11-01", "count": 2, "seen": seen}}}}), now=NOW)        # 一覧の無い記録

    record((NOW.date() - timedelta(days=hr.REVIEW_DAYS)).isoformat())
    assert rig.tick().run_once() is True
    assert rig.state()["symbols"]["US500"]["mismatch"]["count"] == 2

    record((NOW.date() - timedelta(days=hr.REVIEW_DAYS + 1)).isoformat())
    assert rig.tick().run_once() is True
    assert rig.state()["symbols"]["US500"]["mismatch"] is None


def test_a_not_found_response_for_another_cause_is_not_blamed_on_the_symbol_name(rig):
    rig.seed(rig.end() - timedelta(days=2))
    rig.bridge.script["US500"] = ["history_copy_failed"]
    assert rig.tick().run_once() is True
    assert rig.state()["symbols"]["US500"]["reason"] == "fetch_failed"


def test_a_slow_last_window_leaves_the_symbol_ok(tmp_path):
    rig = Rig(tmp_path, symbols=["US500"])
    rig.seed(rig.end())
    rig.bridge.script["US500"] = [None, ("slow", 2.1)]       # 当日、見直しの 1 日
    assert rig.tick().run_once() is True
    state = rig.state()
    assert len(rig.bridge.calls) == 2
    assert state["reason"] == "slow_response"
    assert (state["symbols"]["US500"]["result"], state["symbols"]["US500"]["reason"]) == ("ok", None)
    assert state["last_ok_at"] is not None          # 全部処理し終えている


def test_a_symbol_whose_last_bars_are_on_a_closed_day_still_moves_on(tmp_path):
    # 土曜にも足がある銘柄。FX の閉場日が起点でも、その日と照合してから先へ進む
    now = datetime(2026, 12, 8, 12, 0, 7, tzinfo=UTC)        # 火曜
    rig = Rig(tmp_path, symbols=["BTCUSD"], now=now, every_day=True)
    saturday_end = datetime(2026, 12, 6, tzinfo=UTC)
    seed(rig.conn, "BTCUSD", saturday_end - timedelta(days=1), saturday_end, every_day=True)

    assert rig.tick().run_once() is True

    assert rig.state()["symbols"]["BTCUSD"]["result"] == "ok"
    assert rig.bars("BTCUSD")[-1] == (rig.end() - timedelta(minutes=15)).isoformat()


def test_the_first_run_time_is_kept_until_a_round_completes(rig):
    rig.seed(rig.end() - timedelta(hours=2))
    tick = rig.tick()
    rig.bridge.script = {s: [httpx.ReadTimeout("x")] * 3 for s in SYMS}
    rig.poll(tick, 10)
    first = rig.state()
    rig.poll(tick, 75)
    second = rig.state()
    assert second["last_ok_at"] is None and second["last_run_at"] != first["last_run_at"]
    assert second["first_run_at"] == first["first_run_at"]


@pytest.mark.parametrize(("dropped", "kept"), [
    ("all", True), ("half", True), ("one", True), ("none", False)])
def test_a_reported_difference_stays_unless_the_whole_day_was_compared_again(
        tmp_path, dropped, kept):
    day = datetime(2026, 12, 2, tzinfo=UTC)                  # 見直しの対象の水曜
    drop = {"all": lambda s, t: t.date() == day.date(),
            "one": lambda s, t: t == day + timedelta(hours=9),
            "half": lambda s, t: t.date() == day.date() and t.hour < 12,
            "none": lambda s, t: False}[dropped]
    rig = Rig(tmp_path, symbols=["US500"], drop=drop)
    rig.seed(rig.end() - timedelta(hours=2))
    alert_state.set(rig.conn, alert_state.HISTORY_REFERENCE_STATE_KEY, json.dumps({
        "version": 1, "symbols": {"US500": {"review_day": "2026-12-01", "mismatch": {
            "day": "2026-12-02", "count": 2, "seen": "2026-12-08"}}}}), now=NOW)

    assert rig.tick().run_once() is True

    state = rig.state()["symbols"]["US500"]
    assert state["review_day"] == "2026-12-02" and (state["mismatch"] is not None) is kept


def test_an_unreadable_first_run_time_is_replaced(rig):
    rig.seed(rig.end() - timedelta(hours=2))
    rig.bridge.script = {s: [httpx.ReadTimeout("x")] for s in SYMS}
    alert_state.set(rig.conn, alert_state.HISTORY_REFERENCE_STATE_KEY,
                    json.dumps({"version": 1, "first_run_at": "bad", "symbols": {}}), now=NOW)
    rig.tick().run_once()
    assert rig.state()["first_run_at"] == NOW.isoformat()


def test_a_round_that_left_symbols_untouched_is_not_a_complete_one(rig):
    rig.seed(rig.end())
    first = SYMS[int(NOW.timestamp() // 3600) % len(SYMS)]
    rig.bridge.script[first] = [None, ("slow", 2.1)]
    assert rig.tick().run_once() is True
    state = rig.state()
    assert list(state["symbols"]) == [first] and state["symbols"][first]["result"] == "ok"
    assert state["last_ok_at"] is None


# ---- 終端まで届かない応答 -------------------------------------------------------------


def _cut(hours, volume=1.0, slow=None):
    """その日の `hours` 時の足で終わり、最後の足が途中の値の応答にする。"""
    def change(payload):
        if slow is not None:
            slow.now += 2.1
        stop = _midnight(datetime.fromisoformat(payload["bars"][0]["time"])) + timedelta(hours=hours)
        kept = [b for b in payload["bars"] if datetime.fromisoformat(b["time"]) < stop]
        return {**payload, "bars": [*kept[:-1], {**kept[-1], "volume": volume}]}
    return change


def _cut_rig(tmp_path, *steps):
    """1 日遅れの 1 銘柄。既にある足と重なる最初の窓 (昨日) の応答を `steps` にする。"""
    rig = Rig(tmp_path, symbols=["US500"])
    rig.seed(_midnight(NOW) - timedelta(hours=12))
    rig.bridge.script["US500"] = list(steps)
    return rig


def _odd_volumes(rig):
    return rig.conn.execute("SELECT COUNT(*) FROM ohlcv_history WHERE volume<>10").fetchone()[0]


def test_a_partial_last_bar_is_read_again_in_the_same_round_and_never_stored(tmp_path):
    rig = _cut_rig(tmp_path, _cut(18))
    assert rig.tick().run_once() is True
    urls = [c[0] for c in rig.bridge.calls]
    assert urls[0] == urls[1] and urls.count(urls[0]) == 2
    assert rig.vt.waits[0] == pytest.approx(hr.REQUEST_SPACING_SEC)
    ids = [c[1][hr.HISTORY_ID_HEADER] for c in rig.bridge.calls]
    assert len(set(ids)) == len(ids)
    assert _odd_volumes(rig) == 0
    assert rig.bars("US500")[-1] == (rig.end() - WIDTH).isoformat()
    assert rig.state()["last_ok_at"] is not None


def test_a_last_bar_that_keeps_changing_leaves_the_symbol_for_the_next_round(tmp_path):
    rig = _cut_rig(tmp_path, *[_cut(18, v) for v in (1.0, 2.0, 3.0)])
    rig.symbols = ["US500", "JP225"]
    rig.seed(_midnight(NOW) - timedelta(hours=12), symbols=["JP225"])
    before = rig.bars("US500")
    assert rig.tick().run_once() is True
    state = rig.state()
    assert (state["symbols"]["US500"]["result"], state["symbols"]["US500"]["reason"]) == (
        "failed", "response_unstable")
    assert state["symbols"]["JP225"]["result"] == "ok" and state["last_ok_at"] is None
    assert rig.bars("US500") == before
    assert rig.tick().run_once() is True
    assert rig.bars("US500")[-1] == (rig.end() - WIDTH).isoformat() and _odd_volumes(rig) == 0


def test_a_slow_cut_response_is_not_followed_by_another_request(tmp_path):
    rig = _cut_rig(tmp_path)
    rig.bridge.script["US500"] = [_cut(18, slow=rig.vt)]
    before = rig.bars("US500")
    assert rig.tick().run_once() is True
    assert len(rig.bridge.calls) == 1 and rig.bars("US500") == before
    state = rig.state()
    assert state["reason"] == "slow_response" and state["symbols"]["US500"]["result"] == "failed"


def test_a_slow_second_response_is_written_when_it_confirms_the_first(tmp_path):
    rig = _cut_rig(tmp_path)
    rig.bridge.script["US500"] = [_cut(18, 10.0), _cut(18, 10.0, slow=rig.vt)]
    assert rig.tick().run_once() is True
    assert len(rig.bridge.calls) == 2 and rig.state()["reason"] == "slow_response"
    assert rig.bars("US500")[-1] == (_midnight(NOW) - timedelta(hours=6) - WIDTH).isoformat()


@pytest.mark.parametrize("steps", [
    (_cut(18), None),                                      # 読み直しで終端まで届く
    (_cut(18), _cut(20, 10.0), _cut(20, 10.0))])           # 3 回目で揃う
def test_a_write_retry_after_a_second_read_asks_nothing_more(tmp_path, monkeypatch, steps):
    rig = _cut_rig(tmp_path, *steps)
    state, retries = {"busy": True}, []
    _busy_lease(monkeypatch, state)

    def wait(seconds):
        if seconds == hr.WRITE_RETRY_WAIT_SEC:
            retries.append(len(rig.bridge.calls))
            state["busy"] = len(retries) < 2
        return rig.vt.wait(seconds)

    t = rig.tick()
    t._wait_for = wait
    assert t.run_once() is True
    assert retries == [len(steps)] * 2                     # やり直しの間に要求が増えない
    assert _odd_volumes(rig) == 0 and rig.state()["symbols"]["US500"]["result"] == "ok"


def test_an_unavailable_bridge_at_the_second_read_ends_the_round_without_a_write(tmp_path):
    rig = _cut_rig(tmp_path, _cut(18), 503)
    before = rig.bars("US500")
    assert rig.tick().run_once() is True
    assert len(rig.bridge.calls) == 2 and rig.bars("US500") == before
    assert rig.state()["reason"] == "bridge_unavailable"


def test_a_stop_during_the_wait_before_a_second_read_ends_the_round(tmp_path):
    rig = _cut_rig(tmp_path, _cut(18))
    before = rig.bars("US500")
    t = rig.tick()
    t._wait_for = lambda seconds: True
    t.run_once()
    assert len(rig.bridge.calls) == 1 and rig.bars("US500") == before


def test_differences_on_several_days_are_kept_and_cleared_one_by_one(tmp_path):
    rig = Rig(tmp_path, symbols=["US500", "JP225"])
    rig.seed(rig.end() - timedelta(hours=2))
    days = [{"day": "2026-12-02", "count": 2, "seen": "2026-12-08"},
            {"day": "2026-11-26", "count": 1, "seen": "2026-12-07"}]
    alert_state.set(rig.conn, alert_state.HISTORY_REFERENCE_STATE_KEY, json.dumps({
        "version": 1, "symbols": {
            "US500": {"review_day": "2026-12-01", "mismatches": [
                days[1], "broken", {**days[1], "day": "2026-11-27", "count": -1},
                {**days[1], "day": "2026-11-30", "count": True}, days[0]]},
            "JP225": {"mismatch": days[1]}}}), now=NOW)
    rig.bridge.script["US500"] = [None, ("slow", 2.1)]     # JP225 に回る前に回が終わる
    rig.symbols = ["US500", "JP225"] if int(NOW.timestamp() // 3600) % 2 == 0 else ["JP225", "US500"]
    assert rig.tick().run_once() is True                   # US500 が 12-02 を見直す
    symbols = rig.state()["symbols"]
    assert symbols["US500"]["mismatches"] == [days[1]]
    assert symbols["US500"]["mismatch"] == days[1]         # 一覧を知らない読み手のための 1 件
    assert "result" not in symbols["JP225"] and symbols["JP225"]["mismatches"] == [days[1]]


def test_a_new_difference_does_not_hide_an_older_day(tmp_path):
    rig = Rig(tmp_path, symbols=["US500"])
    rig.seed(rig.end() - timedelta(hours=2))
    old = {"day": "2026-11-26", "count": 1, "seen": "2026-12-08"}
    alert_state.set(rig.conn, alert_state.HISTORY_REFERENCE_STATE_KEY, json.dumps({
        "version": 1, "symbols": {"US500": {"review_day": "2026-12-01", "mismatch": old}}}), now=NOW)
    rig.conn.execute("UPDATE ohlcv_history SET volume=3 WHERE bar_time=?",
                     ((rig.end() - timedelta(hours=3)).isoformat(),))
    rig.conn.commit()
    assert rig.tick().run_once() is True
    state = rig.state()["symbols"]["US500"]
    today = {"day": NOW.date().isoformat(), "count": 1, "seen": NOW.date().isoformat()}
    assert state["mismatches"] == [today, old] and state["mismatch"] == today


def test_a_kept_difference_leaves_the_report_until_a_value_changes(tmp_path):
    rig = Rig(tmp_path, symbols=["US500"])
    rig.seed(rig.end() - timedelta(hours=2))
    rig.tick().run_once()                                  # 履歴を終端まで進める
    target = rig.bars("US500")[-1]
    day = datetime.fromisoformat(target)

    def put(volume):
        rig.conn.execute("UPDATE ohlcv_history SET volume=? WHERE symbol='US500' AND "
                         "interval='15m' AND bar_time=?", (volume, target))
        rig.conn.commit()

    def reported(minutes):
        rig.poll(tick, minutes)
        return rig.state()["symbols"]["US500"]["mismatch"]

    put(11.0)
    mt5_import.import_mt5(rig.conn, "US500", _midnight(day), rig.end(), base_url=BASE,
                          fetch=rig.bridge.inner, interval="15m", clock=lambda: rig.now,
                          utc_day_windows=True, reread_wait=lambda: None)
    ids = [r[0] for r in rig.conn.execute("SELECT id FROM history_conflicts")]
    assert len(ids) == 1
    tick = rig.tick()
    assert reported(10)["count"] == 1
    history_resolve.resolve(rig.conn, rig.path, conflict_id=ids[0], action="keep-existing",
                            reason="keep")
    assert reported(80) is None
    put(12.0)
    assert reported(150)["count"] == 1
