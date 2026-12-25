"""実測かどうかは価格の源が決める。"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentic_fx.core.contracts import Bar, FixedClock, Quote
from agentic_fx.datafeed import sources
from agentic_fx.datafeed.health import DataUnhealthy, validate_quote
from agentic_fx.datafeed.price_provider import PriceProvider
from agentic_fx.store.db import connect, init_db
from tests.core.test_executor_snapshot import SETTINGS

NOW = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)


class Response:
    status_code = 200

    def __init__(self, body):
        self.body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self.body


def mt5(monkeypatch, bid, ask):
    monkeypatch.setattr(sources.bridge_observe, "bridge_get",
                        lambda *a, **k: Response(
                            {"bid": bid, "ask": ask, "time": NOW.isoformat()}))
    return sources.mt5_quote("http://bridge", "USDJPY")


def test_mt5_observes_the_spread_only_when_ask_is_above_bid(monkeypatch):
    assert mt5(monkeypatch, 148.49, 148.51).observed_spread == 148.51 - 148.49
    assert mt5(monkeypatch, 148.50, 148.50).observed_spread is None
    assert mt5(monkeypatch, 148.51, 148.50).observed_spread is None


def test_yfinance_does_not_observe_a_spread(monkeypatch):
    monkeypatch.setattr(sources, "yf_bars", lambda *a: [
        Bar("USDJPY", "1m", NOW, 148.5, 148.5, 148.5, 148.5, 1.0)])
    assert sources.yf_quote("USDJPY").observed_spread is None


def test_twelvedata_does_not_claim_an_observation(monkeypatch):
    monkeypatch.setattr(sources.httpx, "get", lambda *a, **k: Response(
        {"bid": "148.40", "ask": "148.60", "timestamp": int(NOW.timestamp())}))
    assert sources.td_quote("k", "USDJPY").observed_spread is None


@pytest.mark.parametrize("observed", [None, 0.0, 0.02])
def test_validate_quote_accepts_absent_or_non_negative_observations(observed):
    validate_quote(Quote("USDJPY", 148.49, 148.51, NOW, "t",
                         observed_spread=observed), NOW, 20)


@pytest.mark.parametrize("observed", [float("nan"), float("inf"), -1e-9])
def test_validate_quote_rejects_broken_observations(observed):
    with pytest.raises(DataUnhealthy, match="observed spread"):
        validate_quote(Quote("USDJPY", 148.49, 148.51, NOW, "t",
                             observed_spread=observed), NOW, 20)


def provider(tmp_path, monkeypatch):
    settings = SETTINGS.model_copy(update={"datafeed": SETTINGS.datafeed.model_copy(update={
        "primary": "mt5", "fallbacks": ["yfinance"],
        "mt5": SETTINGS.datafeed.mt5.model_copy(update={"enabled": True})})})
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    calls = []

    def fail(*a, **k):
        calls.append("mt5")
        raise RuntimeError("down")

    monkeypatch.setattr(sources, "mt5_quote", fail)
    monkeypatch.setattr(sources, "yf_quote", lambda pair: (
        calls.append("yfinance"),
        Quote(pair, 148.5, 148.5, NOW, "yfinance", observed_spread=None))[1])
    return PriceProvider(conn, settings, FixedClock(NOW)), calls


def test_the_deadline_is_checked_before_each_source(tmp_path, monkeypatch):
    built, calls = provider(tmp_path, monkeypatch)
    checked = []

    def check(leg):
        checked.append(leg)
        if len(checked) > 1:
            raise DataUnhealthy("deadline exceeded")

    with pytest.raises(DataUnhealthy, match="deadline"):
        built.get_quote("USDJPY", deadline_check=check)
    assert calls == ["mt5"]
    assert checked == ["quote:mt5:USDJPY", "quote:yfinance:USDJPY"]


def test_an_expired_deadline_sends_no_request(tmp_path, monkeypatch):
    built, calls = provider(tmp_path, monkeypatch)

    def check(leg):
        raise DataUnhealthy("deadline exceeded")

    with pytest.raises(DataUnhealthy):
        built.get_quote("USDJPY", deadline_check=check)
    assert calls == []
    assert built.get_quote("USDJPY").source == "yfinance"


@pytest.mark.parametrize("leg_age,ok", [(20, True), (21, False)])
def test_a_carried_rate_leg_has_its_own_freshness_limit(leg_age, ok):
    from agentic_fx.core.contracts import ConversionRate
    from agentic_fx.datafeed.health import validate_rate_snapshot
    rate = ConversionRate(148.5, "USD", "JPY", (NOW - timedelta(minutes=leg_age),))
    check = lambda: validate_rate_snapshot(
        [rate], NOW, freshness_max_min=20, max_skew_min=60)
    if ok:
        check()
    else:
        with pytest.raises(DataUnhealthy, match="not fresh"):
            check()
