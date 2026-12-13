"""probe 以外の銘柄の tick は、probe が受理できない回に、規則と一致したときだけ検査に使う。"""
from __future__ import annotations

from datetime import timedelta

import pytest

from mt5_client import TimeRuleUnavailableError
from test_time_rule_state import _at, _client, _stale_tick

OFFSET = 7200            # 2026-11-04 は冬の規則
LAGS_MIN = (59, 60, 61)


def _request(client, route: str, symbol: str):
    if route == "quote":
        return client.get_quote(symbol)
    now = client.clock.now
    return client.copy_rates_range(symbol, "1m", now - timedelta(hours=1), now)


def _make_probe_unusable(client, kind: str) -> None:
    if kind == "fail":
        client._mt5.broken.add("USDJPY")
    elif kind == "same":
        client._mt5.frozen["USDJPY"] = client._last_tick_time["USDJPY"]
    else:
        client._mt5.frozen["USDJPY"] = _stale_tick(client, OFFSET)


def _client_after_first_check():
    client = _client(_at(2026, 11, 4, 12, 0), OFFSET)
    assert _request(client, "ohlcv", "USDJPY") == []
    client.clock.advance(seconds=60)
    return client


@pytest.mark.parametrize("route", ["ohlcv", "quote"])
@pytest.mark.parametrize("kind", ["fail", "same", "reject"])
@pytest.mark.parametrize("lag_min", LAGS_MIN)
def test_old_foreign_tick_does_not_latch_when_the_probe_cannot_be_accepted(route, kind, lag_min):
    client = _client_after_first_check()
    _make_probe_unusable(client, kind)
    # 休止中の銘柄: tick は動いているが、1 時間前後だけ古い
    client._mt5.frozen["EURUSD"] = int(client.clock.now.timestamp()) + OFFSET - lag_min * 60

    measured_before = client._measured_at

    _request(client, route, "EURUSD")

    assert client._measured_at == measured_before     # 規則と違う古い tick は受理しない
    assert client._mismatch_latched is False
    assert client.get_server_time()["time_rule_state"] == "ok"


@pytest.mark.parametrize("route", ["ohlcv", "quote"])
@pytest.mark.parametrize("kind", ["fail", "same", "reject"])
def test_matching_foreign_tick_keeps_the_check_going_while_the_probe_is_unusable(route, kind):
    client = _client_after_first_check()
    _make_probe_unusable(client, kind)
    client._mt5.frozen["EURUSD"] = int(client.clock.now.timestamp()) + OFFSET

    _request(client, route, "EURUSD")

    assert client._measured_at == client.clock.now.timestamp()


@pytest.mark.parametrize("route", ["ohlcv", "quote"])
def test_probe_mismatch_latches_even_when_the_foreign_symbol_matches(route):
    client = _client(_at(2026, 11, 4, 12, 0), OFFSET)
    for step in range(5):
        now = int(client.clock.now.timestamp())
        client._mt5.frozen["USDJPY"] = now + OFFSET - 3600
        client._mt5.frozen["EURUSD"] = now + OFFSET
        with pytest.raises(TimeRuleUnavailableError, match="time_rule_mismatch"):
            _request(client, route, "EURUSD")
        client.clock.advance(seconds=60)
    assert client._match_streak == 0


def test_latch_is_not_released_by_matching_foreign_ticks_while_the_probe_disagrees():
    client = _client(_at(2026, 11, 4, 12, 0), OFFSET)
    now = int(client.clock.now.timestamp())
    client._mt5.frozen["USDJPY"] = now + OFFSET - 3600
    with pytest.raises(TimeRuleUnavailableError, match="time_rule_mismatch"):
        _request(client, "ohlcv", "USDJPY")
    for _ in range(4):
        client.clock.advance(seconds=60)
        now = int(client.clock.now.timestamp())
        client._mt5.frozen["USDJPY"] = now + OFFSET - 3600
        client._mt5.frozen["EURUSD"] = now + OFFSET
        with pytest.raises(TimeRuleUnavailableError, match="time_rule_mismatch"):
            _request(client, "ohlcv", "EURUSD")
    assert client._match_streak == 0


def test_only_the_probe_releases_the_latch():
    client = _client(_at(2026, 11, 4, 12, 0), OFFSET)
    now = int(client.clock.now.timestamp())
    client._mt5.frozen["USDJPY"] = now + OFFSET - 3600
    with pytest.raises(TimeRuleUnavailableError, match="time_rule_mismatch"):
        _request(client, "ohlcv", "USDJPY")
    client._mt5.broken.add("USDJPY")
    for _ in range(5):
        client.clock.advance(seconds=60)
        client._mt5.frozen["EURUSD"] = int(client.clock.now.timestamp()) + OFFSET
        with pytest.raises(TimeRuleUnavailableError, match="time_rule_mismatch"):
            _request(client, "ohlcv", "EURUSD")
    client._mt5.broken.discard("USDJPY")
    del client._mt5.frozen["USDJPY"]
    for _ in range(2):
        client.clock.advance(seconds=60)
        with pytest.raises(TimeRuleUnavailableError, match="time_rule_mismatch"):
            _request(client, "ohlcv", "EURUSD")
    client.clock.advance(seconds=60)
    assert _request(client, "ohlcv", "EURUSD") == []
