"""手動の mt5 取込の bridge 要求: 読み直しの待ち・コマンドを終える失敗・CLI の表示。"""
from __future__ import annotations

from datetime import timedelta

import pytest

from agentic_fx.backtest import cli
from agentic_fx.backtest.mt5_import import import_mt5
from agentic_fx.datafeed import history_request
from agentic_fx.datafeed.history_request import BridgeBusy, RequestAbort, RequestGate
from agentic_fx.store.history_import import MANUAL_WRITE_KW
from tests.backtest.factories import H, _conn
from tests.backtest.test_mt5_import import _minutes, _scripted
from tests.backtest.test_mt5_import_clock import T2, _bridge, _cli_import


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _gate(fetch, clock, **kw):
    return RequestGate(fetch, spacing=1.0, monotonic=clock.monotonic, sleep=clock.sleep, **kw)


def _import(conn, gate, **kw):
    return import_mt5(conn, "USDJPY", H, H + timedelta(minutes=5), base_url="http://x",
                      fetch=gate, reread_wait=gate.reread_wait, **MANUAL_WRITE_KW, **kw)


def test_a_reread_waits_five_seconds_after_the_last_response_even_with_a_one_second_floor(tmp_path):
    clock = Clock()
    fetch, calls = _scripted(_minutes(3, last=1), _minutes(5, edge=True))
    out = _import(_conn(tmp_path), _gate(fetch, clock))
    assert (out.status, out.inserted, len(calls)) == ("ok", 5, 2)
    assert clock.sleeps == [5.0]


@pytest.mark.parametrize("error, code", [
    (RequestAbort("timeout"), "timeout"),
    (RequestAbort("bridge_unreachable"), "bridge_unreachable"),
    (RequestAbort("bridge_unavailable"), "bridge_unavailable"),
])
def test_a_failure_that_ends_the_command_writes_nothing_and_requests_no_further_window(
        tmp_path, error, code):
    conn, clock, calls = _conn(tmp_path), Clock(), []

    def fetch(url):
        calls.append(url)
        raise error
    gate = _gate(fetch, clock)
    out = import_mt5(conn, "USDJPY", H, H + timedelta(days=3), base_url="http://x", fetch=gate,
                     reread_wait=gate.reread_wait, **MANUAL_WRITE_KW)
    assert (out.status, out.failure, out.inserted) == ("failed", code, 0)
    assert len(calls) == 1 and gate.aborted == code
    assert conn.execute("SELECT COUNT(*) FROM ohlcv_history").fetchone()[0] == 0


def test_409_waits_and_continues_then_the_import_succeeds(tmp_path):
    conn, clock = _conn(tmp_path), Clock()
    fetch, calls = _scripted(BridgeBusy(), BridgeBusy(), _minutes(5, edge=True))
    out = _import(conn, _gate(fetch, clock))
    assert (out.status, out.inserted, len(calls)) == ("ok", 5, 3)
    assert clock.sleeps == [5.0, 5.0]


def test_the_cli_import_prints_the_reason_and_says_nothing_was_written(
        tmp_path, monkeypatch, capsys):
    def fetch(url):
        raise RequestAbort("timeout")
    rc, out = _cli_import(tmp_path, monkeypatch, capsys, T2,
                          "2026-11-04T10:00", "2026-11-04T13:00", fetch)
    assert rc == 1
    assert "reason=timeout" in out.err and "10 秒以内に応答しません" in out.err and "0 行" in out.err


def test_the_cli_import_asks_the_bridge_through_the_history_request_layer(
        tmp_path, monkeypatch, capsys):
    seen = []
    inner = _bridge()

    def fetch(url):
        seen.append(url)
        return inner(url)
    rc, out = _cli_import(tmp_path, monkeypatch, capsys, T2,
                          "2026-11-04T10:00", "2026-11-04T13:00", fetch)
    assert rc == 0 and seen
    assert history_request.IMPORT_SPACING_SEC == 1.0 and cli._import_gate(None)._spacing == 1.0


def test_the_cli_import_waits_five_seconds_before_it_rereads_a_short_answer(
        tmp_path, monkeypatch, capsys):
    clock = Clock()
    fetch, calls = _scripted(_minutes(3, last=1), _minutes(5, edge=True))
    monkeypatch.setattr(cli, "_import_gate", lambda ready_check: _gate(fetch, clock))
    rc, out = _cli_import(tmp_path, monkeypatch, capsys, T2, H.strftime("%Y-%m-%dT%H:%M"),
                          (H + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M"),
                          lambda url: pytest.fail("gate を通らない要求"), interval="1m")
    assert rc == 0 and "inserted=5" in out.out, out
    assert len(calls) == 2 and clock.sleeps == [5.0]
