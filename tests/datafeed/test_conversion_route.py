"""換算の経路と、評価に要る銘柄の集合。"""
import pytest

from agentic_fx.datafeed.health import DataUnhealthy
from agentic_fx.datafeed.price_provider import conversion_route, history_symbols


def test_same_currency_needs_no_symbol():
    assert conversion_route("JPY", "JPY") == ()


def test_direct_and_inverse():
    assert conversion_route("USD", "JPY") == (("USDJPY", False),)
    assert conversion_route("JPY", "USD") == (("USDJPY", True),)


def test_cross_through_usd():
    assert conversion_route("EUR", "JPY") == (("EURUSD", False), ("USDJPY", False))
    assert conversion_route("GBP", "EUR") == (("GBPUSD", False), ("EURUSD", True))


def test_no_route_names_the_missing_leg():
    with pytest.raises(DataUnhealthy, match="cannot convert CHF->JPY: no symbol for CHF/USD"):
        conversion_route("CHF", "JPY")
    with pytest.raises(DataUnhealthy, match="no symbol for USD/CHF"):
        conversion_route("EUR", "CHF")


@pytest.mark.parametrize("pairs,account,expected", [
    (["USDJPY"], "JPY", ["USDJPY"]),
    (["EURUSD"], "JPY", ["EURUSD", "USDJPY"]),
    (["EURUSD"], "USD", ["EURUSD"]),
    (["USDJPY"], "USD", ["USDJPY"]),
    (["EURUSD", "USDJPY"], "JPY", ["EURUSD", "USDJPY"]),
    (["USDJPY", "EURUSD", "USDJPY"], "JPY", ["USDJPY", "EURUSD"]),
    (["USDJPY"], "EUR", ["USDJPY", "EURUSD"]),
    # 仕様や経路の無い銘柄は、そのまま残すだけ (再生の側が断る)
    (["GBPUSD"], "JPY", ["GBPUSD"]),
    (["EURUSD"], "CHF", ["EURUSD"]),
])
def test_history_symbols(pairs, account, expected):
    assert history_symbols(pairs, account) == expected
