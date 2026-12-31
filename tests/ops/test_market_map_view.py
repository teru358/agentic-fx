"""`GET /v1/supervise/market` が返す中身。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from agentic_fx.ops import market_map_view
from agentic_fx.store import market_maps
from agentic_fx.store.db import connect, init_db

UTC = timezone.utc
WED = datetime(2026, 7, 22, 12, tzinfo=UTC)
EVERYONE = ["AUD", "CAD", "CHF", "EUR", "GBP", "JPY", "NZD", "USD"]


def _result(as_of, ranking, *, rules_version=1, included=None):
    included = included or sorted(ranking)
    strength = {c: (len(ranking) - i) / 1000 for i, c in enumerate(ranking)}
    period = {"strength": strength, "ranking": ranking, "included": included,
              "unknown": {c: "missing_end" for c in set(EVERYONE) - set(included)},
              "missing_fraction": {}}
    pair = ranking[0] + ranking[-1]
    crosses = {pair: {"change": 0.007, "standardized": 1.5},
               "USDJPY": {"change": -0.001, "standardized": None}}
    trend = {"flow": 0.5, "direction": "up", "position": 80.0}
    return {"rules_version": rules_version, "as_of": as_of.isoformat(),
            "strength": {p: period for p in ("4h", "24h", "5d")},
            "crosses": {p: crosses for p in ("4h", "24h", "5d")},
            "trends": {"USDJPY": {"1d": trend, "4h": trend, "1h": trend, "alignment": "up"}},
            "invalid": {},
            "profiles": {"USDJPY": {"zones": [{"lower": 150.0, "upper": 150.05,
                                               "volume": 9.0}]},
                         "EURUSD": {"reason": "no_bars"}}}


def _add(conn, as_of, ranking=EVERYONE, **kw):
    result = _result(as_of, list(ranking), **kw)
    conn.execute("BEGIN")
    market_maps.insert(conn, created_at=(as_of + timedelta(minutes=3)).isoformat(),
                       last_bar_at=as_of.isoformat(), result=result, quotes={})
    conn.commit()


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    init_db(c)
    yield c
    c.close()


def _view(conn, now=WED + timedelta(minutes=10), configured=True, fetching=True):
    return market_map_view.market_map(conn, lambda: None, configured=configured, now=now,
                                      fetching=fetching,
                                      zone=ZoneInfo("America/New_York"))


def test_the_latest_map(conn):
    _add(conn, WED - timedelta(hours=1), ["USD", *[c for c in EVERYONE if c != "USD"]])
    _add(conn, WED)
    view = _view(conn)
    assert view["state"] == "現在"
    assert view["as_of"] == {"local": "2026-07-22T08:00:00-04:00",
                             "utc": "2026-07-22T12:00:00+00:00"}
    assert view["created_at"]["utc"] == "2026-07-22T12:03:00+00:00"
    assert view["note"] == "今の状態の説明で、予測ではない。未採点"
    day = view["strength"]["24h"]
    assert [r["currency"] for r in day["ranking"]] == EVERYONE
    assert day["ranking"][0]["value_pct"] == pytest.approx(0.8)
    assert day["strongest_weakest"] == {"pair": "AUDUSD", "change_pct": pytest.approx(0.7),
                                        "vs_usual": 1.5}
    assert day["traded"] == {"USDJPY": {"change_pct": pytest.approx(-0.1), "vs_usual": None}}
    assert day["unknown"] == {}
    assert view["trends"]["USDJPY"]["4h"] == {"direction": "up", "flow": 0.5,
                                              "position_pct": 80.0}
    assert view["trends"]["USDJPY"]["alignment"] == "up"
    assert view["price_zones"]["name"] == "取引の多い価格帯 (近似。建玉ではない)"
    assert view["price_zones"]["pairs"] == {
        "USDJPY": {"zones": [{"lower": 150.0, "upper": 150.05}]},
        "EURUSD": {"reason": "no_bars"}}


@pytest.mark.parametrize("age,state", [
    (timedelta(hours=2, minutes=59), "現在"), (timedelta(hours=3), "古い")])
def test_an_old_map_hides_the_order(conn, age, state):
    _add(conn, WED)
    view = _view(conn, now=WED + age)
    assert view["state"] == state
    assert ("strength" in view) is (state == "現在")
    assert "trends" in view and "price_zones" in view
    if state == "古い":
        assert "ranking" not in json.dumps(view)


FRIDAY_CLOSE = datetime(2026, 7, 24, 21, tzinfo=UTC)


@pytest.mark.parametrize("last,state", [
    (FRIDAY_CLOSE, "閉場中。最後の状態"),
    (FRIDAY_CLOSE - timedelta(hours=2), "閉場中。最後の状態"),
    (FRIDAY_CLOSE - timedelta(hours=3), "古い")])
def test_a_closed_market_shows_the_last_state(conn, last, state):
    _add(conn, last)
    view = _view(conn, now=FRIDAY_CLOSE + timedelta(hours=20))
    assert view["state"] == state
    assert ("strength" in view) is (state != "古い")
    assert view["market_open"] is False


def test_the_change_of_order_against_24_hours_before(conn):
    before = ["CAD", "AUD", "CHF", "EUR", "GBP", "JPY", "NZD", "USD"]
    _add(conn, WED - timedelta(hours=24), before)
    _add(conn, WED)
    day = _view(conn)["strength"]["24h"]
    assert day["compared_with"]["utc"] == (WED - timedelta(hours=24)).isoformat()
    assert {r["currency"]: r["rank_change"] for r in day["ranking"]} == {
        "AUD": 1, "CAD": -1, "CHF": 0, "EUR": 0, "GBP": 0, "JPY": 0, "NZD": 0, "USD": 0}


def test_24_hours_before_skips_the_closed_market(conn):
    monday = datetime(2026, 7, 27, 12, tzinfo=UTC)
    friday = datetime(2026, 7, 24, 12, tzinfo=UTC) - timedelta(hours=0)
    _add(conn, friday)
    _add(conn, monday)
    day = _view(conn, now=monday)["strength"]["24h"]
    assert day["compared_with"]["utc"] == friday.isoformat()


def test_the_first_day_of_the_week_is_compared_with_the_friday_close(conn):
    monday_close = FRIDAY_CLOSE + timedelta(days=3)
    _add(conn, FRIDAY_CLOSE)
    _add(conn, monday_close)
    day = _view(conn, now=monday_close + timedelta(minutes=5))["strength"]["24h"]
    assert day["compared_with"]["utc"] == FRIDAY_CLOSE.isoformat()


def test_a_configuration_that_cannot_fetch_is_told_apart_from_waiting(conn):
    assert _view(conn, fetching=False)["state"] == "source_disabled"
    _add(conn, WED)
    assert _view(conn, fetching=False)["state"] == "現在"


@pytest.mark.parametrize("kwargs,ranking", [
    ({}, EVERYONE[:-1]),
    ({"rules_version": 2}, EVERYONE),
])
def test_maps_that_cannot_be_compared_give_no_change(conn, kwargs, ranking):
    _add(conn, WED - timedelta(hours=24), ranking, **kwargs)
    _add(conn, WED)
    day = _view(conn)["strength"]["24h"]
    assert "compared_with" not in day
    assert all("rank_change" not in r for r in day["ranking"])


def test_fewer_than_five_currencies_have_no_order(conn):
    result = _result(WED, ["USD", "EUR", "JPY", "GBP"])
    for period in result["strength"].values():
        period["ranking"] = None
    conn.execute("BEGIN")
    market_maps.insert(conn, created_at=WED.isoformat(), last_bar_at=WED.isoformat(),
                       result=result, quotes={})
    conn.commit()
    day = _view(conn)["strength"]["24h"]
    assert day["ranking"] is None and day["reason"] == "fewer_than_5_currencies"
    assert day["included"] == ["EUR", "GBP", "JPY", "USD"]
    assert "strongest_weakest" not in day


def test_each_missing_case_says_why(conn):
    assert _view(conn)["state"] == "not_created_yet"
    _add(conn, WED)
    off = _view(conn, configured=False)
    assert off["state"] == "not_configured" and "strength" not in off
    conn.execute("DROP TABLE market_maps")
    assert _view(conn)["state"] == "no_table"


def test_just_after_reopening_the_map_is_old_by_the_clock(conn):
    _add(conn, FRIDAY_CLOSE)
    view = _view(conn, now=datetime(2026, 7, 26, 21, 5, tzinfo=UTC))
    assert view["market_open"] is True and view["state"] == "古い"
