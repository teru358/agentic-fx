"""手動の履歴取得の bridge 要求: 履歴用の枠・間隔・409・コマンドを終える失敗・ready の検査。"""
from __future__ import annotations

import re

import httpx
import pytest

from agentic_fx.datafeed import bridge_observe
from agentic_fx.datafeed.history_request import (
    BUSY_LIMIT_SEC, HISTORY_ID_HEADER, BridgeBusy, RequestAbort, RequestGate, history_fetch)
from agentic_fx.datafeed.sources import BridgeTimeRuleMismatch, BridgeTimeUnverified
from agentic_fx.store.history_import import SeriesFetchError

URL = "http://bridge.invalid/ohlcv/USDJPY?from=a&to=b&interval=1m"


def _response(status, *, json=None, headers=None):
    return httpx.Response(status, json=json, headers=headers,
                          request=httpx.Request("GET", URL))


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


# ---- history_fetch: 1 回の要求 -------------------------------------------------

def test_a_request_carries_the_history_slot_header_the_history_caller_and_a_10_second_timeout():
    seen = {}

    def send(url, *, headers, timeout):
        seen.update(url=url, headers=headers, timeout=timeout,
                    caller=bridge_observe.current_caller())
        return _response(200, json={"bars": []})
    assert history_fetch(URL, request=send) == {"bars": []}
    assert seen["url"] == URL and seen["timeout"] == 10.0 and seen["caller"] == "history"
    assert re.fullmatch(r"[0-9a-f]{32}", seen["headers"][HISTORY_ID_HEADER])
    other = {}
    history_fetch(URL, request=lambda url, *, headers, timeout: (
        other.update(id=headers[HISTORY_ID_HEADER]) or _response(200, json={})))
    assert other["id"] != seen["headers"][HISTORY_ID_HEADER]      # 要求ごとに別の ID


def test_the_caller_label_is_restored_after_the_request():
    before = bridge_observe.current_caller()
    history_fetch(URL, request=lambda url, *, headers, timeout: _response(200, json={}))
    assert bridge_observe.current_caller() == before


@pytest.mark.parametrize("error, code", [
    (httpx.ReadTimeout("t"), "timeout"),
    (httpx.ConnectTimeout("t"), "timeout"),
    (httpx.ConnectError("c"), "bridge_unreachable"),
    (httpx.RemoteProtocolError("r"), "bridge_unreachable"),
    (ConnectionRefusedError("x"), "bridge_unreachable"),
])
def test_timeout_and_connection_failures_end_the_command(error, code):
    def send(url, *, headers, timeout):
        raise error
    with pytest.raises(RequestAbort) as err:
        history_fetch(URL, request=send)
    assert err.value.code == code


def test_409_is_a_busy_signal_and_503_ends_the_command():
    with pytest.raises(BridgeBusy):
        history_fetch(URL, request=lambda url, *, headers, timeout: _response(
            409, json={"detail": "history_request_busy"}))
    with pytest.raises(RequestAbort) as err:
        history_fetch(URL, request=lambda url, *, headers, timeout: _response(503))
    assert err.value.code == "bridge_unavailable"


def test_the_time_rule_503s_keep_their_own_exceptions():
    with pytest.raises(BridgeTimeRuleMismatch):
        history_fetch(URL, request=lambda url, *, headers, timeout: _response(
            503, json={"detail": "time_rule_mismatch"}))
    with pytest.raises(BridgeTimeUnverified):
        history_fetch(URL, request=lambda url, *, headers, timeout: _response(
            503, json={"detail": "time_rule_unverified"}))


def test_other_failing_statuses_stay_ordinary_http_errors_and_do_not_end_the_command():
    with pytest.raises(httpx.HTTPStatusError):
        history_fetch(URL, request=lambda url, *, headers, timeout: _response(404))
    with pytest.raises(httpx.HTTPStatusError):
        history_fetch(URL, request=lambda url, *, headers, timeout: _response(500))


# ---- RequestGate: 間隔 ----------------------------------------------------------

def _gate(fetch, clock, **kw):
    return RequestGate(fetch, monotonic=clock.monotonic, sleep=clock.sleep, **kw)


@pytest.mark.parametrize("elapsed, expected", [(0.0, 5.0), (0.3, 5.0), (0.5, 5.0),
                                               (0.8, 8.0), (3.0, 30.0)])
def test_the_gap_is_measured_from_the_end_of_the_response_and_is_at_least_ten_times_its_duration(
        elapsed, expected):
    clock, starts, ends = Clock(), [], []

    def fetch(url):
        starts.append(clock.now)
        clock.now += elapsed
        ends.append(clock.now)
        return {}
    gate = _gate(fetch, clock)
    for _ in range(3):
        gate(URL)
    assert [round(b - a, 6) for a, b in zip(ends, starts[1:])] == [expected, expected]


def test_the_import_floor_is_one_second():
    clock, starts = Clock(), []

    def fetch(url):
        starts.append(clock.now)
        return {}
    gate = _gate(fetch, clock, spacing=1.0)
    for _ in range(3):
        gate(URL)
    assert [round(b - a, 6) for a, b in zip(starts, starts[1:])] == [1.0, 1.0]


def test_a_failed_request_also_spaces_the_next_one_from_its_end():
    clock, starts = Clock(), []

    def fetch(url):
        starts.append(clock.now)
        clock.now += 2.0
        if len(starts) == 1:
            raise ValueError("bad body")
        return {}
    gate = _gate(fetch, clock)
    with pytest.raises(ValueError):
        gate(URL)
    gate(URL)
    assert starts[1] - (starts[0] + 2.0) == pytest.approx(20.0)
    assert gate.count == 2 and gate.aborted is None


def test_the_reread_wait_holds_the_next_request_five_seconds_after_the_last_response():
    clock, starts = Clock(), []

    def fetch(url):
        starts.append(clock.now)
        return {}
    gate = _gate(fetch, clock, spacing=1.0)
    gate(URL)
    gate.reread_wait()
    gate(URL)
    assert starts[1] - starts[0] == pytest.approx(5.0)


# ---- RequestGate: 409 -----------------------------------------------------------

def test_409_waits_five_seconds_and_continues_counting_each_waiting_request():
    clock, calls = Clock(), []

    def fetch(url):
        calls.append(clock.now)
        if len(calls) <= 3:
            raise BridgeBusy()
        return {"ok": True}
    gate = _gate(fetch, clock)
    assert gate(URL) == {"ok": True}
    assert [round(b - a, 6) for a, b in zip(calls, calls[1:])] == [5.0, 5.0, 5.0]
    assert gate.count == 4 and gate.aborted is None


@pytest.mark.parametrize("took, requests", [(9.0, 1), (4.0, 2)])
def test_a_slow_409_never_stretches_the_wait_beyond_one_minute(took, requests):
    """次に要求できる時刻が期限を超えるなら、待たずにその場で終える。"""
    clock, calls = Clock(), []

    def fetch(url):
        calls.append(clock.now)
        clock.now += took
        raise BridgeBusy()
    gate = RequestGate(fetch, spacing=5.0, monotonic=clock.monotonic, sleep=clock.sleep)
    with pytest.raises(SeriesFetchError) as err:
        gate("u")
    assert err.value.code == "bridge_busy" and gate.aborted == "bridge_busy"
    assert len(calls) == requests
    assert calls[-1] - (calls[0] + took) <= 60.0


def test_409_ends_the_command_after_one_minute():
    clock, calls = Clock(), []

    def fetch(url):
        calls.append(clock.now)
        raise BridgeBusy()
    gate = _gate(fetch, clock)
    with pytest.raises(SeriesFetchError) as err:
        gate(URL)
    assert err.value.code == "bridge_busy" and gate.aborted == "bridge_busy"
    assert calls[0] == 0.0 and calls[-1] == BUSY_LIMIT_SEC and len(calls) == 13
    assert gate.count == 13
    with pytest.raises(SeriesFetchError):             # 以降は要求しない
        gate(URL)
    assert gate.count == 13


# ---- RequestGate: コマンドを終える失敗 -------------------------------------------

@pytest.mark.parametrize("error, code", [
    (RequestAbort("timeout"), "timeout"),
    (RequestAbort("bridge_unreachable"), "bridge_unreachable"),
    (RequestAbort("bridge_unavailable"), "bridge_unavailable"),
])
def test_an_abort_fails_the_request_and_blocks_every_later_one(error, code):
    clock, calls = Clock(), []

    def fetch(url):
        calls.append(url)
        raise error
    gate = _gate(fetch, clock)
    with pytest.raises(SeriesFetchError) as err:
        gate(URL)
    assert err.value.code == code and gate.aborted == code
    with pytest.raises(SeriesFetchError) as again:
        gate(URL + "x")
    assert again.value.code == code
    assert len(calls) == 1 and gate.count == 1          # 別の窓・系列にも要求しない
    assert clock.sleeps == []


@pytest.mark.parametrize("error, code", [
    (BridgeTimeRuleMismatch(), "time_rule_mismatch"),
    (BridgeTimeUnverified(), "time_rule_unverified"),
])
def test_a_time_rule_503_keeps_its_exception_and_also_ends_the_command(error, code):
    clock, calls = Clock(), []

    def fetch(url):
        calls.append(url)
        raise error
    gate = _gate(fetch, clock)
    with pytest.raises(type(error)):
        gate(URL)
    assert gate.aborted == code
    with pytest.raises(SeriesFetchError):
        gate(URL)
    assert len(calls) == 1


def test_an_ordinary_error_does_not_end_the_command():
    clock = Clock()
    gate = _gate(lambda url: (_ for _ in ()).throw(ValueError("x")), clock)
    with pytest.raises(ValueError):
        gate(URL)
    assert gate.aborted is None


# ---- RequestGate: ready の検査 ----------------------------------------------------

def test_not_ready_ends_the_command_without_a_request():
    clock, calls = Clock(), []
    gate = _gate(lambda url: calls.append(url) or {}, clock, ready_check=lambda: False)
    with pytest.raises(SeriesFetchError) as err:
        gate(URL)
    assert err.value.code == "not_ready" and gate.aborted == "not_ready"
    assert calls == [] and gate.count == 0


def test_a_ready_check_that_cannot_read_counts_as_not_ready():
    def broken():
        raise RuntimeError("cannot read")
    gate = _gate(lambda url: {}, Clock(), ready_check=broken)
    with pytest.raises(SeriesFetchError) as err:
        gate(URL)
    assert err.value.code == "not_ready"


def test_ready_is_checked_before_every_request_including_the_409_waits():
    clock, checks, calls = Clock(), [], []
    state = {"ready": True}

    def check():
        checks.append(clock.now)
        return state["ready"]

    def fetch(url):
        calls.append(clock.now)
        if len(calls) == 1:
            state["ready"] = False
            raise BridgeBusy()
        return {}
    gate = _gate(fetch, clock, ready_check=check)
    with pytest.raises(SeriesFetchError) as err:
        gate(URL)
    assert err.value.code == "not_ready"
    assert len(calls) == 1 and len(checks) == 2           # 待ちの後の要求の前にも見る
    assert checks[1] - calls[0] == pytest.approx(5.0)     # 見るのは待った後、要求の直前


def test_the_ready_check_runs_after_the_pacing_wait():
    clock, order = Clock(), []
    gate = _gate(lambda url: order.append(("fetch", clock.now)) or {}, clock,
                 ready_check=lambda: order.append(("check", clock.now)) or True)
    gate(URL)
    gate(URL)
    assert order[2] == ("check", 5.0) and order[3] == ("fetch", 5.0)
