"""休止した銘柄の古い tick を、サーバ時刻の食い違いと取り違えない。どの銘柄も同じに扱う。"""
from __future__ import annotations

from datetime import timedelta

import pytest

from mt5_client import TimeRuleUnavailableError
from test_time_rule_state import _at, _client, _stale_tick

OFFSET = 7200            # 2026-11-04 は冬の規則
HOUR = 3600
PAIRS = [("USDJPY", "EURUSD"), ("EURUSD", "USDJPY"), ("EURUSD", "US500")]   # (probe, 要求)


def _request(client, route: str, symbol: str):
    if route == "quote":
        return client.get_quote(symbol)
    now = client.clock.now
    return client.copy_rates_range(symbol, "1m", now - timedelta(hours=1), now)


def _epoch(client) -> int:
    return int(client.clock.now.timestamp())


def _checked_client(probe: str):
    client = _client(_at(2026, 11, 4, 12, 0), OFFSET)
    client._probe_symbol = probe
    _request(client, "ohlcv", probe)
    client.clock.advance(seconds=60)
    return client


def _break(client, symbol: str, kind: str) -> None:
    if kind == "fail":
        client._mt5.broken.add(symbol)
    elif kind == "same":
        client._mt5.frozen[symbol] = client._last_tick_time[symbol]
    else:
        client._mt5.frozen[symbol] = _stale_tick(client, OFFSET)


@pytest.mark.parametrize("route", ["ohlcv", "quote"])
@pytest.mark.parametrize("kind", ["fail", "same", "reject"])
@pytest.mark.parametrize("lag_min", [59, 60, 61, 120])
@pytest.mark.parametrize(("probe", "requested"), PAIRS)
def test_a_stopped_symbol_does_not_latch(route, kind, lag_min, probe, requested):
    client = _checked_client(probe)
    _break(client, probe, kind)
    client._mt5.frozen[requested] = _epoch(client) + OFFSET - lag_min * 60
    measured_at = client._measured_at

    for _ in range(4):               # 止まった tick は動かないので、何度要求しても食い違いにしない
        _request(client, route, requested)
        assert client._measured_at == measured_at
        assert client.get_server_time()["time_rule_state"] == "ok"
        client.clock.advance(seconds=60)


@pytest.mark.parametrize(("probe", "stopped"), PAIRS)
def test_a_stopped_symbol_seen_once_a_day_does_not_latch(probe, stopped):
    client = _checked_client(probe)
    for _ in range(2):               # 毎日、休止のちょうど 1 時間後に見る: tick は前日から動いている
        client._mt5.broken.discard(probe)
        _request(client, "ohlcv", probe)
        client.clock.advance(seconds=60)
        client._mt5.broken.add(probe)
        client._mt5.frozen[stopped] = _epoch(client) + OFFSET - HOUR
        _request(client, "ohlcv", stopped)
        assert client.get_server_time()["time_rule_state"] == "ok"
        client.clock.advance(hours=23, minutes=59)


@pytest.mark.parametrize(("probe", "requested"), PAIRS)
@pytest.mark.parametrize("stopped", ["probe", "requested"])
def test_a_fresh_matching_tick_wins_over_a_stopped_one(probe, requested, stopped):
    client = _checked_client(probe)
    name = probe if stopped == "probe" else requested
    client._mt5.frozen[name] = _epoch(client) + OFFSET - HOUR

    assert _request(client, "ohlcv", requested) == []

    assert client._measured_at == client.clock.now.timestamp()
    assert client.get_server_time()["time_rule_state"] == "ok"


@pytest.mark.parametrize(("probe", "requested"), PAIRS)
@pytest.mark.parametrize("seen", ["probe", "requested"])
def test_a_server_running_behind_the_rule_latches_from_either_symbol(probe, requested, seen):
    client = _checked_client(probe)
    client._mt5.broken.add(requested if seen == "probe" else probe)
    client._mt5.offset = OFFSET - HOUR
    _request(client, "ohlcv", requested)
    client.clock.advance(seconds=60)

    with pytest.raises(TimeRuleUnavailableError, match="time_rule_mismatch"):
        _request(client, "ohlcv", requested)


@pytest.mark.parametrize(("probe", "requested"), PAIRS)
@pytest.mark.parametrize("seen", ["probe", "requested"])
def test_a_server_running_ahead_of_the_rule_latches_at_once(probe, requested, seen):
    # tick が未来に進むことは無いので、休止では説明できない
    client = _checked_client(probe)
    client._mt5.broken.add(requested if seen == "probe" else probe)
    client._mt5.offset = OFFSET + HOUR

    with pytest.raises(TimeRuleUnavailableError, match="time_rule_mismatch"):
        _request(client, "ohlcv", requested)


def test_the_check_works_without_a_usable_probe_symbol():
    client = _client(_at(2026, 11, 4, 12, 0), OFFSET)
    client._mt5.broken.add("USDJPY")
    for _ in range(8):
        assert _request(client, "ohlcv", "EURUSD") == []
        client.clock.advance(seconds=60)


@pytest.mark.parametrize("ages", [(2 * HOUR, HOUR), (HOUR, HOUR)])
def test_a_stopped_symbol_seen_for_the_first_time_through_a_cached_tick_does_not_latch(ages):
    # 端末が購読を始めた直後: 古い控えの tick の次に、休止前の最後の tick (1 時間古い) が来る
    client = _checked_client("USDJPY")
    client._mt5.broken.add("USDJPY")
    client._last_tick_time.pop("US500", None)
    client._last_tick_time = dict(client._last_tick_time)
    for age in (*ages, HOUR + 60):
        client._mt5.frozen["US500"] = _epoch(client) + OFFSET - age
        _request(client, "ohlcv", "US500")
        assert client.get_server_time()["time_rule_state"] == "ok"
        client.clock.advance(seconds=60)


@pytest.mark.parametrize("gap_min", [1, 6, 50])
def test_a_server_behind_the_rule_is_found_when_ticks_or_measurements_are_sparse(gap_min):
    client = _checked_client("USDJPY")
    client._mt5.offset = OFFSET - HOUR
    client.get_server_time()
    client._mt5.frozen["USDJPY"] = client._last_tick_time["USDJPY"]
    client.clock.advance(seconds=60)
    client.get_server_time()                     # tick が動かない観測が挟まる
    del client._mt5.frozen["USDJPY"]
    client.clock.advance(seconds=(gap_min - 1) * 60 or 60)

    with pytest.raises(TimeRuleUnavailableError, match="time_rule_mismatch"):
        _request(client, "ohlcv", "USDJPY")


def test_market_data_stops_while_the_delay_cannot_be_confirmed():
    client = _checked_client("USDJPY")
    client._mt5.offset = OFFSET - HOUR
    for _ in range(3):                           # 測定の間が期限より長い
        client.clock.advance(seconds=3060)
        with pytest.raises(TimeRuleUnavailableError, match="time_rule_unverified"):
            _request(client, "ohlcv", "USDJPY")


def test_a_matching_tick_in_between_discards_the_earlier_delay():
    client = _checked_client("USDJPY")
    for lag in (HOUR, 0, HOUR):
        client._mt5.frozen["USDJPY"] = _epoch(client) + OFFSET - lag
        _request(client, "ohlcv", "USDJPY")
        assert client.get_server_time()["time_rule_state"] == "ok"
        client.clock.advance(seconds=60)
