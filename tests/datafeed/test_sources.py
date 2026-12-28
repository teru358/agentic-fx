from datetime import datetime, timezone
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
import httpx

from agentic_fx.datafeed.sources import (
    BridgeTimeRuleMismatch, BridgeTimeUnverified, INTERVAL_MIN, MT5RawSymbol, NATIVE_INTERVALS, mt5_bars, mt5_bars_range, mt5_health, mt5_quote,
    td_bars, td_quote, vendor_symbol, yf_bars, yf_quote,
)

IDX = pd.DatetimeIndex(
    [datetime(2026, 7, 22, 11, 58, tzinfo=timezone.utc),
     datetime(2026, 7, 22, 11, 59, tzinfo=timezone.utc)])
_DATA = {"Open": [148.4, 148.45], "High": [148.5, 148.55],
         "Low": [148.3, 148.4], "Close": [148.45, 148.5],
         "Volume": [100, 120]}
DF = pd.DataFrame(_DATA, index=IDX)
# 現行 yfinance デフォルトの (Price, Ticker) MultiIndex 列も検証する
DF_MULTI = pd.DataFrame(
    {(k, "USDJPY=X"): v for k, v in _DATA.items()}, index=IDX)
DF_MULTI.columns = pd.MultiIndex.from_tuples(DF_MULTI.columns)

# 修正ラウンド 1 (指摘 1): yfinance の 1d は ignore_tz=True (既定) だと
# 取引所ローカルで localize した後 naive にした index を返し、1m/5m/... は
# tz-aware だが非 UTC (取引所ローカル) の index を返す。取引所ローカル
# (America/New_York, 7/22 は EDT=UTC-4) を模したケースで絶対時刻の一致を
# 検証する。11:58 UTC == 7:58 EDT。
NY = ZoneInfo("America/New_York")
IDX_NY = pd.DatetimeIndex(
    [datetime(2026, 7, 22, 7, 58, tzinfo=NY),
     datetime(2026, 7, 22, 7, 59, tzinfo=NY)])
DF_NY = pd.DataFrame(_DATA, index=IDX_NY)

IDX_NAIVE = pd.DatetimeIndex(
    [datetime(2026, 7, 22, 11, 58), datetime(2026, 7, 22, 11, 59)])
DF_NAIVE = pd.DataFrame(_DATA, index=IDX_NAIVE)


def test_vendor_symbol_resolver():
    assert vendor_symbol("USDJPY", "yf") == "USDJPY=X"
    assert vendor_symbol("USDJPY", "td") == "USD/JPY"
    assert vendor_symbol("USDJPY", "mt5") == "USDJPY"
    with pytest.raises(KeyError):
        vendor_symbol("CHFUSD", "yf")  # 未定義は KeyError


def test_mt5_raw_symbol_is_a_distinct_validated_type_without_vendor_lookup():
    raw = MT5RawSymbol.parse("JP225.cash")
    assert raw.value == "JP225.cash"
    assert raw != "JP225.cash"
    assert "JP225.cash" not in __import__("agentic_fx.datafeed.sources", fromlist=["VENDOR_SYMBOLS"]).VENDOR_SYMBOLS
    assert MT5RawSymbol.parse("x" * 32).value == "x" * 32


@pytest.mark.parametrize("value", ["", "x" * 33, b"JP225", 1])
def test_mt5_raw_symbol_rejects_invalid_or_overlong_values(value):
    with pytest.raises(ValueError, match="mt5_raw_symbol_invalid|watch_symbol_too_long"):
        MT5RawSymbol.parse(value)


def test_yf_bars_maps_dataframe():
    with patch("yfinance.download", return_value=DF) as dl:
        bars = yf_bars("USDJPY", "1m", 1)
    assert dl.call_args[0][0] == "USDJPY=X"
    assert dl.call_args[1]["multi_level_index"] is False
    assert len(bars) == 2
    assert bars[-1].close == 148.5


def test_yf_bars_normalizes_multiindex():
    # multi_level_index=False が効かない旧版でも列を単層化して読めること
    with patch("yfinance.download", return_value=DF_MULTI):
        bars = yf_bars("USDJPY", "1m", 1)
    assert len(bars) == 2
    assert bars[-1].close == 148.5


# --- 修正ラウンド 1: 指摘 1 (Important) ---
def test_yf_bars_converts_exchange_local_tz_to_utc():
    # yfinance が取引所ローカル (tz-aware だが非 UTC) の index を返しても、
    # UTC に変換したうえで絶対時刻が保たれること (7:58 EDT == 11:58 UTC)。
    with patch("yfinance.download", return_value=DF_NY):
        bars = yf_bars("USDJPY", "1m", 1)
    assert all(b.ts.tzinfo == timezone.utc for b in bars)
    assert bars[0].ts == datetime(2026, 7, 22, 11, 58, tzinfo=timezone.utc)
    assert bars[1].ts == datetime(2026, 7, 22, 11, 59, tzinfo=timezone.utc)


def test_yf_bars_rejects_naive_index():
    # 1d は ignore_tz=True (既定) だと naive index が返る。UTC とみなすと
    # 取引所オフセット分ずれるため fail closed で ValueError にすること。
    with patch("yfinance.download", return_value=DF_NAIVE):
        with pytest.raises(ValueError):
            yf_bars("USDJPY", "1m", 1)


def test_yf_bars_requests_ignore_tz_false():
    # 既定 (ignore_tz=None) の interval 依存解決を避け、全 interval で
    # tz-aware index を強制する。
    with patch("yfinance.download", return_value=DF) as dl:
        yf_bars("USDJPY", "1m", 1)
    assert dl.call_args[1]["ignore_tz"] is False


def test_yf_quote_uses_last_close():
    with patch("yfinance.download", return_value=DF):
        q = yf_quote("USDJPY")
    assert q.bid == q.ask == 148.5
    assert q.source == "yfinance"


def test_mt5_quote_parses_bridge_response():
    resp = MagicMock()
    resp.json.return_value = {"bid": 148.49, "ask": 148.51,
                              "time": "2026-07-22T11:59:30+00:00"}
    resp.raise_for_status = MagicMock()
    with patch("httpx.get", return_value=resp) as g:
        q = mt5_quote("http://localhost:8812", "USDJPY")
    assert "quote" in g.call_args[0][0]
    assert q.bid == 148.49 and q.source == "mt5"


@pytest.mark.parametrize(("detail", "error"), [
    ("time_rule_mismatch", BridgeTimeRuleMismatch),
    ("time_rule_unverified", BridgeTimeUnverified),
])
def test_mt5_quote_maps_time_rule_503_to_a_typed_error(detail, error):
    response = httpx.Response(503, json={"detail": detail},
                              request=httpx.Request("GET", "http://bridge/quote/USDJPY"))
    with patch("httpx.get", return_value=response):
        with pytest.raises(error):
            mt5_quote("http://bridge", "USDJPY")


def test_mt5_health_reads_connected_flag_only():
    resp = MagicMock()
    resp.json.return_value = {"mt5_connected": True, "detail": "private"}
    resp.raise_for_status = MagicMock()
    with patch("httpx.get", return_value=resp) as get:
        assert mt5_health("http://localhost:8812") is True
    assert get.call_args[0][0] == "http://localhost:8812/health"


# --- 修正ラウンド 1: 指摘 3 (Critical の前提) ---
# mt5_quote / mt5_bars_range にも共通の UTC 正規化ヘルパーを適用する。
# bridge は現行 +00:00 付き ISO を返すが、非 UTC オフセットや naive を
# 無言で受けない形にしておく (health.py の未来時刻検査が意味を持つための前提)。
def test_mt5_quote_converts_non_utc_offset_to_utc():
    resp = MagicMock()
    resp.json.return_value = {"bid": 148.49, "ask": 148.51,
                              "time": "2026-07-22T20:59:30+09:00"}
    resp.raise_for_status = MagicMock()
    with patch("httpx.get", return_value=resp):
        q = mt5_quote("http://localhost:8812", "USDJPY")
    assert q.ts == datetime(2026, 7, 22, 11, 59, 30, tzinfo=timezone.utc)
    assert q.ts.tzinfo == timezone.utc  # tzinfo 自体も UTC に変換されていること


def test_mt5_quote_rejects_naive_time():
    resp = MagicMock()
    resp.json.return_value = {"bid": 148.49, "ask": 148.51,
                              "time": "2026-07-22T11:59:30"}
    resp.raise_for_status = MagicMock()
    with patch("httpx.get", return_value=resp):
        with pytest.raises(ValueError):
            mt5_quote("http://localhost:8812", "USDJPY")


def test_mt5_bars_range_converts_non_utc_offset_to_utc():
    resp = MagicMock()
    resp.json.return_value = {"bars": [
        {"time": "2026-07-22T20:59:00+09:00", "open": 148.4, "high": 148.5,
         "low": 148.3, "close": 148.45, "volume": 100},
    ]}
    resp.raise_for_status = MagicMock()
    with patch("httpx.get", return_value=resp):
        bars = mt5_bars_range(
            "http://localhost:8812", "USDJPY", "1h",
            datetime(2026, 7, 22, tzinfo=timezone.utc),
            datetime(2026, 7, 23, tzinfo=timezone.utc))
    assert bars[0].ts == datetime(2026, 7, 22, 11, 59, tzinfo=timezone.utc)
    assert bars[0].ts.tzinfo == timezone.utc  # tzinfo 自体も UTC に変換されていること


def test_mt5_bars_range_rejects_naive_time():
    resp = MagicMock()
    resp.json.return_value = {"bars": [
        {"time": "2026-07-22T11:59:00", "open": 148.4, "high": 148.5,
         "low": 148.3, "close": 148.45, "volume": 100},
    ]}
    resp.raise_for_status = MagicMock()
    with patch("httpx.get", return_value=resp):
        with pytest.raises(ValueError):
            mt5_bars_range(
                "http://localhost:8812", "USDJPY", "1h",
                datetime(2026, 7, 22, tzinfo=timezone.utc),
                datetime(2026, 7, 23, tzinfo=timezone.utc))


def test_td_quote():
    resp = MagicMock()
    resp.json.return_value = {"symbol": "USD/JPY", "bid": "148.49",
                              "ask": "148.51",
                              "timestamp": 1784721570}
    resp.raise_for_status = MagicMock()
    with patch("httpx.get", return_value=resp) as g:
        q = td_quote("key", "USDJPY")
    assert g.call_args[1]["params"]["symbol"] == "USD/JPY"
    assert q.bid == 148.49 and q.source == "twelvedata"
    assert q.ts.tzinfo is not None


def test_td_bars_parses_and_maps_interval():
    resp = MagicMock()
    resp.json.return_value = {"values": [
        {"datetime": "2026-07-22 11:59:00", "open": "148.45",
         "high": "148.55", "low": "148.40", "close": "148.50"},
        {"datetime": "2026-07-22 11:58:00", "open": "148.40",
         "high": "148.50", "low": "148.30", "close": "148.45"},
    ]}
    resp.raise_for_status = MagicMock()
    with patch("httpx.get", return_value=resp) as g:
        bars = td_bars("key", "USDJPY", "1m", 30)
    params = g.call_args[1]["params"]
    assert params["interval"] == "1min"      # TD の interval 表記へ変換
    assert params["outputsize"] <= 5000      # API 上限で clamp
    assert params["symbol"] == "USD/JPY"
    assert bars[0].ts < bars[1].ts           # 昇順に並べ替え
    assert bars[-1].close == 148.5


# --- 修正ラウンド 1: 指摘 2 (Important) ---
def test_td_bars_requests_utc_timezone():
    # timezone 未指定だと Twelve Data は取引所ローカル時刻を既定にするため、
    # 明示的に "UTC" を送ること。
    resp = MagicMock()
    resp.json.return_value = {"values": [
        {"datetime": "2026-07-22 11:59:00", "open": "148.45",
         "high": "148.55", "low": "148.40", "close": "148.50"},
    ]}
    resp.raise_for_status = MagicMock()
    with patch("httpx.get", return_value=resp) as g:
        td_bars("key", "USDJPY", "1m", 30)
    assert g.call_args[1]["params"]["timezone"] == "UTC"


def test_td_bars_labels_naive_datetime_as_utc():
    # リクエストで timezone=UTC を指定しているため、応答の naive な
    # datetime 文字列は UTC ラベル付けが正当。
    resp = MagicMock()
    resp.json.return_value = {"values": [
        {"datetime": "2026-07-22 11:59:00", "open": "148.45",
         "high": "148.55", "low": "148.40", "close": "148.50"},
    ]}
    resp.raise_for_status = MagicMock()
    with patch("httpx.get", return_value=resp):
        bars = td_bars("key", "USDJPY", "1m", 30)
    assert bars[0].ts == datetime(2026, 7, 22, 11, 59, tzinfo=timezone.utc)


def test_interval_table_covers_all_supported_timeframes():
    """取引の時間軸を固定しないため、4h / 30m も表に載る (spec §5)。"""
    assert INTERVAL_MIN["1h"] == 60
    assert INTERVAL_MIN["4h"] == 240
    assert INTERVAL_MIN["30m"] == 30


def test_native_intervals_reflect_source_capability():
    """足の可否はシステムの仕様ではなくソースの能力として持つ。"""
    assert "4h" in NATIVE_INTERVALS["mt5"]        # MT5 は H4 をネイティブに持つ
    assert "4h" not in NATIVE_INTERVALS["yfinance"]  # yfinance は持たない
    assert "30m" not in NATIVE_INTERVALS["yfinance"]
    # 全ソースのネイティブ足は INTERVAL_MIN に載っていること
    for src, ivs in NATIVE_INTERVALS.items():
        assert ivs <= set(INTERVAL_MIN), f"{src} に未知の足がある"


def _raw_bridge(seen):
    import httpx

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"symbol": "x", "interval": "1h", "bars": [
            {"time": "2026-10-26T09:00:00+00:00", "open": 1, "high": 2, "low": 0.5,
             "close": 1.5, "volume": 7}]})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    return lambda url, **kw: client.get(url, **kw)


START = datetime(2026, 10, 26, 8, tzinfo=timezone.utc)
END = datetime(2026, 10, 26, 12, tzinfo=timezone.utc)


def test_mt5_raw_adapter_gets_a_symbol_missing_from_the_vendor_table():
    from agentic_fx.datafeed.sources import VENDOR_SYMBOLS, mt5_raw_bars_range

    assert "JP225" not in VENDOR_SYMBOLS
    seen = []
    with patch("httpx.get", side_effect=_raw_bridge(seen)):
        bars = mt5_raw_bars_range("http://bridge:8812/", MT5RawSymbol.parse("JP225"),
                                  "1h", START, END, timeout=3)
    assert seen[0].url.path == "/ohlcv/JP225"
    assert seen[0].url.params["interval"] == "1h"
    assert [(b.symbol, b.interval, b.close) for b in bars] == [("JP225", "1h", 1.5)]


@pytest.mark.parametrize("raw", ["JP225.cash", "A/B", "A?B", "A#B", "A B", "A%2FB"])
def test_mt5_raw_adapter_keeps_the_symbol_inside_one_path_segment(raw):
    from agentic_fx.datafeed.sources import mt5_raw_bars_range

    seen = []
    with patch("httpx.get", side_effect=_raw_bridge(seen)):
        bars = mt5_raw_bars_range("http://bridge:8812", MT5RawSymbol.parse(raw),
                                  "1h", START, END)
    from urllib.parse import quote, unquote

    path = seen[0].url.raw_path.decode().split("?")[0]
    assert path == "/ohlcv/" + quote(raw, safe="")
    assert path.count("/") == 2
    assert unquote(path.split("/")[2]) == raw
    assert seen[0].url.query.decode().count("?") == 0
    assert bars[0].symbol == raw


def test_mt5_raw_adapter_rejects_a_plain_string():
    from agentic_fx.datafeed.sources import mt5_raw_bars_range

    with pytest.raises(TypeError):
        mt5_raw_bars_range("http://bridge:8812", "JP225", "1h", START, END)


def test_trading_pair_adapter_still_resolves_through_the_vendor_table():
    seen = []
    with patch("httpx.get", side_effect=_raw_bridge(seen)):
        bars = mt5_bars_range("http://bridge:8812", "USDJPY", "1h", START, END)
    assert seen[0].url.path == "/ohlcv/USDJPY" and bars[0].symbol == "USDJPY"
    with pytest.raises(KeyError):
        mt5_bars_range("http://bridge:8812", "JP225", "1h", START, END)


def test_non_503_response_is_not_parsed_for_time_rule_detail():
    from agentic_fx.datafeed.sources import _raise_mt5_time_rule_error

    class _Response:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            raise AssertionError("body must not be parsed")

    _raise_mt5_time_rule_error(_Response())


def test_non_503_error_status_raises_without_parsing_the_body():
    from agentic_fx.datafeed.sources import _raise_mt5_time_rule_error
    response = httpx.Response(500, content=b"not json",
                              request=httpx.Request("GET", "http://bridge/x"))
    with pytest.raises(httpx.HTTPStatusError):
        _raise_mt5_time_rule_error(response)


@pytest.mark.parametrize('raw', [False, True])
def test_mt5_range_reads_only_positive_finite_spreads(raw):
    from agentic_fx.datafeed.sources import mt5_raw_bars_range
    rows = [dict(time=IDX[0].isoformat(), open=1, high=1, low=1, close=1, volume=1, spread=v)
            for v in (0.004, None, 0, -1, float('nan'), float('inf'))]
    rows.append(dict(time=IDX[0].isoformat(), open=1, high=1, low=1, close=1, volume=1))
    response = MagicMock()
    response.json.return_value = {'bars': rows}
    with patch('agentic_fx.datafeed.sources.bridge_observe.bridge_get', return_value=response):
        bars = (mt5_raw_bars_range('http://x', MT5RawSymbol.parse('USDJPY'), '1m', IDX[0], IDX[1])
                if raw else mt5_bars_range('http://x', 'USDJPY', '1m', IDX[0], IDX[1]))
    assert [b.spread for b in bars] == [0.004, None, None, None, None, None, None]
