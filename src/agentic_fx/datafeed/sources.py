"""ソース別 fetcher (yfinance / MT5 bridge / Twelve Data)。例外は送出、選択は provider。

論理シンボル → vendor 別シンボルは VENDOR_SYMBOLS で明示解決する
(関連指標 — DXY 等 — の追加はこの表への行追加、設計書 §5)。"""
from __future__ import annotations

import os
import math
from urllib.parse import quote
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
import pandas as pd
import yfinance

from agentic_fx.core.contracts import Bar, Quote
from agentic_fx.datafeed import bridge_observe


class BridgeTimeRuleMismatch(RuntimeError):
    """The bridge measured a broker offset that conflicts with its time rule."""

    def __init__(self, message: str = "MT5 bridge time rule mismatch") -> None:
        super().__init__(message)


class BridgeTimeUnverified(RuntimeError):
    """The bridge has not recently verified the broker clock against its rule."""

    def __init__(self, message: str = "MT5 bridge time rule is unverified") -> None:
        super().__init__(message)

INTERVAL_MIN: dict[str, float] = {
    "1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240, "1d": 1440}

# _TD_INTERVAL は NATIVE_INTERVALS より先に定義すること (後者が参照する)
_TD_INTERVAL = {"1m": "1min", "5m": "5min", "15m": "15min", "30m": "30min",
                "1h": "1h", "4h": "4h", "1d": "1day"}
_TD_MAX_OUTPUTSIZE = 5000

# ソース毎のネイティブ対応足。取引の時間軸は固定しないため、足の可否は
# 「システムの仕様」ではなく「ソースの能力」として持つ。ネイティブに無い
# 足は PriceProvider がより細かい足から resample で導出する。
NATIVE_INTERVALS: dict[str, frozenset[str]] = {
    "mt5": frozenset({"1m", "5m", "15m", "30m", "1h", "4h", "1d"}),
    "twelvedata": frozenset(_TD_INTERVAL),
    "yfinance": frozenset({"1m", "5m", "15m", "1h", "1d"}),
}

VENDOR_SYMBOLS: dict[str, dict[str, str]] = {
    "USDJPY": {"yf": "USDJPY=X", "td": "USD/JPY", "mt5": "USDJPY"},
    "EURUSD": {"yf": "EURUSD=X", "td": "EUR/USD", "mt5": "EURUSD"},
    # 口座通貨換算のクロス解決 (USD 経由) 用。Phase 1 で GBP 建てペアを
    # 取引可能にするものではなく、任意通貨ペア対応の換算層 (口座通貨と換算)
    # がクロス経路を一般に解決できることの検証に使う。
    "GBPUSD": {"yf": "GBPUSD=X", "td": "GBP/USD", "mt5": "GBPUSD"},
    # 関連指標の拡張例 (Phase 1 では未使用):
    "DXY": {"yf": "DX-Y.NYB", "td": "DXY"},
}


@dataclass(frozen=True, slots=True)
class MT5RawSymbol:
    """Validated broker spelling for analysis-only MT5 reference series.

    This is deliberately not a logical trading pair and has no conversion via
    ``VENDOR_SYMBOLS``.  ``mt5_raw_bars_range`` is the only consumer.
    """
    value: str

    @classmethod
    def parse(cls, value: object) -> "MT5RawSymbol":
        if not isinstance(value, str) or not value:
            raise ValueError("mt5_raw_symbol_invalid")
        try:
            size = len(value.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise ValueError("mt5_raw_symbol_invalid") from exc
        if size > 32:
            raise ValueError("watch_symbol_too_long")
        return cls(value)


def vendor_symbol(logical: str, vendor: str) -> str:
    return VENDOR_SYMBOLS[logical][vendor]


def _to_utc(t: datetime, source: str) -> datetime:
    """tz-aware datetime を UTC に正規化する (修正ラウンド 1: 指摘 1/3 共通)。

    naive は ValueError で fail closed する — 「naive なら UTC とみなす」は
    禁止 (プロジェクト制約)。tz 情報が落ちているときに UTC を仮定すると
    絶対時刻が静かにずれる (yfinance の 1d が ignore_tz=True 既定で
    取引所ローカル→naive を返す欠陥が実例)。Bar/Quote を構築する
    sources.py 側でここに正規化を集約し、直接 fetcher を呼ぶ経路
    (テスト・将来の backfill) にも漏れなく適用する。
    """
    if t.tzinfo is None:
        raise ValueError(
            f"{source} returned a naive datetime; tz info is required "
            "(cannot safely assume UTC)")
    return t.astimezone(timezone.utc)


def _flatten_yf_columns(df: pd.DataFrame) -> pd.DataFrame:
    if isinstance(df.columns, pd.MultiIndex):
        df = df.copy()
        df.columns = df.columns.get_level_values(0)
    return df


def yf_bars(pair: str, interval: str, lookback_days: int, *, timeout: float = 10) -> list[Bar]:
    # ignore_tz=False を明示: 既定 (None) だと yfinance が
    # `interval[-1] not in ('m', 'h')` で ignore_tz を解決してしまい、
    # 1d だけ取引所ローカル→naive (絶対時刻がずれる)、他の足は tz-aware
    # だが非 UTC (取引所ローカル) の index を返す (修正ラウンド 1: 指摘 1)。
    df = yfinance.download(
        vendor_symbol(pair, "yf"), interval=interval,
        period=f"{lookback_days}d", progress=False, auto_adjust=False,
        multi_level_index=False, ignore_tz=False, timeout=timeout)
    df = _flatten_yf_columns(df)
    bars: list[Bar] = []
    for ts, row in df.iterrows():
        t = _to_utc(ts.to_pydatetime(), "yfinance")
        volume = row["Volume"] if "Volume" in row else 0.0
        bars.append(Bar(pair, interval, t, float(row["Open"]),
                        float(row["High"]), float(row["Low"]),
                        float(row["Close"]), float(volume or 0)))
    return bars


def yf_quote(pair: str) -> Quote:
    bars = yf_bars(pair, "1m", 1)
    if not bars:
        raise RuntimeError(f"yfinance returned no data for {pair}")
    last = bars[-1]
    # 終値から作った気配で、spread は測っていない
    return Quote(pair, last.close, last.close, last.ts, "yfinance",
                 observed_spread=None)


def _mt5_headers() -> dict[str, str]:
    """bridge の API キー。auth_required が偽なら未設定でも通る。"""
    key = os.environ.get("MT5_BRIDGE_API_KEY")
    return {"X-Bridge-Api-Key": key} if key else {}


def _raise_mt5_time_rule_error(response: httpx.Response) -> None:
    if response.status_code != 503:
        response.raise_for_status()
        return
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    if detail == "time_rule_mismatch":
        raise BridgeTimeRuleMismatch()
    if detail == "time_rule_unverified":
        raise BridgeTimeUnverified()
    response.raise_for_status()


def mt5_health(bridge_url: str, *, timeout: float = 10) -> bool:
    """Return whether the bridge reports an attached MT5 terminal."""
    response = bridge_observe.bridge_get(f"{bridge_url.rstrip('/')}/health",
                         headers=_mt5_headers(), timeout=timeout)
    response.raise_for_status()
    return response.json().get("mt5_connected") is True


def mt5_quote(bridge_url: str, pair: str) -> Quote:
    # symbol はパスパラメータ (クエリではない — 実 bridge 仕様)
    sym = vendor_symbol(pair, "mt5")
    r = bridge_observe.bridge_get(f"{bridge_url}/quote/{sym}",
                  headers=_mt5_headers(), timeout=10)
    _raise_mt5_time_rule_error(r)
    return parse_mt5_quote(pair, r.json())


def parse_mt5_quote(symbol: str, d: dict) -> Quote:
    """bridge の `/quote` の本文 {symbol, bid, ask, spread_points, time} を Quote にする。"""
    # bridge は現行 +00:00 付き ISO を返すが、_to_utc を通すことで
    # 非 UTC オフセット・naive を無言で受けない形にしておく
    # (修正ラウンド 1: 指摘 3 の前提。MT5 サーバ時刻が UTC でない場合の
    # 実害は bridge 改修が必要だが、少なくとも sources.py 側は fail closed にする)。
    bid, ask = float(d["bid"]), float(d["ask"])
    return Quote(symbol, bid, ask,
                 _to_utc(datetime.fromisoformat(d["time"]), "mt5"), "mt5",
                 observed_spread=ask - bid if ask > bid else None)


def _mt5_spread(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None


def mt5_bars_range(bridge_url: str, pair: str, interval: str,
                   start: datetime, end: datetime, *, timeout: float = 30) -> list[Bar]:
    """期間指定でバーを取る (bridge の本来の形。copy_rates_range ベース)。

    Phase 2 の長期 backfill もこの関数をそのまま使う。
    """
    sym = vendor_symbol(pair, "mt5")
    r = bridge_observe.bridge_get(f"{bridge_url}/ohlcv/{sym}",
                  params={"from": start.isoformat(), "to": end.isoformat(),
                          "interval": interval},
                  headers=_mt5_headers(), timeout=timeout)
    _raise_mt5_time_rule_error(r)
    payload = r.json()          # {symbol, interval, bars: [...]}
    # bar の出来高キーは "volume" (bridge が MT5 の tick_volume を変換済み)。
    # "tick_volume" を読むと全バーが 0 になる
    return [Bar(pair, interval, _to_utc(datetime.fromisoformat(x["time"]), "mt5"),
                float(x["open"]), float(x["high"]), float(x["low"]),
                float(x["close"]), float(x["volume"]), _mt5_spread(x.get("spread")))
            for x in payload["bars"]]


def mt5_raw_bars_range(bridge_url: str, symbol: MT5RawSymbol, interval: str,
                       start: datetime, end: datetime, *, timeout: float = 30) -> list[Bar]:
    """Fetch a broker-spelled analysis symbol; never maps through ``VENDOR_SYMBOLS``.

    The symbol is percent-encoded as one path segment, and the returned bars carry
    the raw spelling.
    """
    if not isinstance(symbol, MT5RawSymbol):
        raise TypeError("mt5_raw_bars_range requires an MT5RawSymbol")
    r = bridge_observe.bridge_get(f"{bridge_url.rstrip('/')}/ohlcv/{quote(symbol.value, safe='')}",
                  params={"from": start.isoformat(), "to": end.isoformat(),
                          "interval": interval},
                  headers=_mt5_headers(), timeout=timeout)
    _raise_mt5_time_rule_error(r)
    payload = r.json()
    return [Bar(symbol.value, interval,
                _to_utc(datetime.fromisoformat(x["time"]), "mt5"),
                float(x["open"]), float(x["high"]), float(x["low"]),
                float(x["close"]), float(x["volume"]), _mt5_spread(x.get("spread")))
            for x in payload["bars"]]


def mt5_bars(bridge_url: str, pair: str, interval: str,
             lookback_days: int) -> list[Bar]:
    """lookback_days 形式の薄いラッパー (他ソースと同じ呼び口を保つため)。"""
    end = datetime.now(timezone.utc)
    return mt5_bars_range(bridge_url, pair, interval,
                          end - timedelta(days=lookback_days), end)


def td_quote(api_key: str, pair: str) -> Quote:
    r = httpx.get("https://api.twelvedata.com/quote",
                  params={"symbol": vendor_symbol(pair, "td"),
                          "apikey": api_key}, timeout=10)
    r.raise_for_status()
    d = r.json()
    ts = datetime.fromtimestamp(int(d["timestamp"]), tz=timezone.utc)
    # bid・ask が実測か確かめていないので、spread は未観測にする
    return Quote(pair, float(d["bid"]), float(d["ask"]), ts, "twelvedata",
                 observed_spread=None)


def td_bars(api_key: str, pair: str, interval: str,
            lookback_days: int, *, timeout: float = 30) -> list[Bar]:
    size = min(_TD_MAX_OUTPUTSIZE,
               int(lookback_days * 1440 / INTERVAL_MIN[interval]))
    # timezone を明示しないと Twelve Data は取引所ローカル時刻を既定にし、
    # 絶対時刻そのものがずれる (修正ラウンド 1: 指摘 2)。"UTC" を明示送信する。
    r = httpx.get("https://api.twelvedata.com/time_series",
                  params={"symbol": vendor_symbol(pair, "td"),
                          "interval": _TD_INTERVAL[interval],
                          "outputsize": size, "timezone": "UTC",
                          "apikey": api_key}, timeout=timeout)
    r.raise_for_status()
    values = r.json().get("values", [])
    bars = []
    for v in values:
        raw_ts = datetime.fromisoformat(v["datetime"])
        if raw_ts.tzinfo is None:
            # リクエストで timezone=UTC を指定しているため、naive な応答は
            # UTC ラベル付けが正当 (指摘 2)。汎用ヘルパー (_to_utc) の
            # フラグ引数にはしない — フラグとリクエストパラメータは後から
            # 容易に乖離するため、このリクエストに紐づく分岐としてここに書く。
            ts = raw_ts.replace(tzinfo=timezone.utc)
        else:
            ts = _to_utc(raw_ts, "twelvedata")
        bars.append(Bar(pair, interval, ts, float(v["open"]),
                        float(v["high"]), float(v["low"]),
                        float(v["close"]), 0.0))
    bars.sort(key=lambda b: b.ts)
    return bars
