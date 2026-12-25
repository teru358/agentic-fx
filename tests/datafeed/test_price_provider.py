import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from agentic_fx.activity import ActivityLog, Category
from agentic_fx.config import load_settings
from agentic_fx.core.contracts import Bar, FixedClock, Quote
from agentic_fx.datafeed import sources
from agentic_fx.datafeed.health import DataUnhealthy
from agentic_fx.datafeed.price_provider import PriceProvider
from agentic_fx.store import ohlcv
from agentic_fx.store.db import connect, init_db

NOW = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "settings.yaml.example"


def _provider(tmp_path, mt5=False, activity=None):
    s = load_settings(EXAMPLE)
    if mt5:
        # 既存テストの大半は「mt5 優先 + yfinance へのフォールバック」を
        # 前提にしている。A2-3a (primary-only chain) では chain の並びが
        # primary + 明示 fallbacks になったため、その前提をここで明示する。
        s = s.model_copy(deep=True)
        s.datafeed.mt5.enabled = True
        s.datafeed.primary = "mt5"
        s.datafeed.fallbacks = ["yfinance"]
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn, PriceProvider(conn, s, FixedClock(NOW), activity=activity)


def _fresh_bars(pair="USDJPY", n=30, interval="1m"):
    """直近 n 本の健全なバー。interval を変えると足の幅も追従する。"""
    step = timedelta(minutes=sources.INTERVAL_MIN[interval])
    start = NOW - step * n
    return [Bar(pair, interval, start + step * i,
                148.0, 148.1, 147.9, 148.05, 10) for i in range(n)]


def test_default_uses_yfinance(tmp_path):
    _, p = _provider(tmp_path)
    q = Quote("USDJPY", 148.5, 148.5, NOW, "yfinance", observed_spread=None)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               return_value=q):
        assert p.get_quote("USDJPY").source == "yfinance"


def test_mt5_preferred_when_enabled(tmp_path):
    _, p = _provider(tmp_path, mt5=True)
    mq = Quote("USDJPY", 148.49, 148.51, NOW, "mt5", observed_spread=None)
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_quote",
               return_value=mq) as m:
        q = p.get_quote("USDJPY")
    assert q.source == "mt5"
    m.assert_called_once()


def test_falls_back_on_mt5_failure(tmp_path):
    _, p = _provider(tmp_path, mt5=True)
    yq = Quote("USDJPY", 148.5, 148.5, NOW, "yfinance", observed_spread=None)
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_quote",
               side_effect=OSError("bridge down")), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               return_value=yq):
        assert p.get_quote("USDJPY").source == "yfinance"


def test_unhealthy_quote_falls_through(tmp_path):
    _, p = _provider(tmp_path, mt5=True)
    stale = Quote("USDJPY", 148.49, 148.51, NOW - timedelta(hours=2), "mt5", observed_spread=None)
    yq = Quote("USDJPY", 148.5, 148.5, NOW, "yfinance", observed_spread=None)
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_quote",
               return_value=stale), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               return_value=yq):
        assert p.get_quote("USDJPY").source == "yfinance"


def test_all_sources_dead_raises(tmp_path):
    _, p = _provider(tmp_path)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               side_effect=OSError("down")):
        with pytest.raises(DataUnhealthy):
            p.get_quote("USDJPY")


def test_naive_datetime_from_source_falls_through(tmp_path):
    """sources 側の naive 拒否 (ValueError) でもフォールバックが効くこと。

    ソース毎の except を DataUnhealthy/HTTPError に絞ると ValueError が
    漏れて get_quote ごと落ちる (フォールバックのはずが全滅する)。
    """
    _, p = _provider(tmp_path, mt5=True)
    yq = Quote("USDJPY", 148.5, 148.5, NOW, "yfinance", observed_spread=None)
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_quote",
               side_effect=ValueError("mt5 returned a naive datetime")), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               return_value=yq):
        assert p.get_quote("USDJPY").source == "yfinance"


def test_naive_datetime_from_bars_source_falls_through(tmp_path):
    _, p = _provider(tmp_path, mt5=True)
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_bars",
               side_effect=ValueError("mt5 returned a naive datetime")), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               return_value=_fresh_bars()):
        bars = p.get_bars("USDJPY", "1m", 1)
    assert len(bars) == 29
    assert p.last_bars_source("USDJPY", "1m") == "yfinance"


def test_get_bars_caches(tmp_path):
    conn, p = _provider(tmp_path)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               return_value=_fresh_bars()):
        bars = p.get_bars("USDJPY", "1m", 1)
    assert len(bars) == 29
    assert len(ohlcv.load_cache_bars(conn, "USDJPY", "1m", source="yfinance")) == 29


def test_get_bars_falls_back_to_cache(tmp_path):
    conn, p = _provider(tmp_path)
    ohlcv.upsert_cache_bars(conn, _fresh_bars(), source="yfinance")
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               side_effect=OSError("down")):
        bars = p.get_bars("USDJPY", "1m", 1)
    assert len(bars) == 29


def test_stale_cache_is_not_used(tmp_path):
    """キャッシュも健全性検証を通ること (古いバーを黙って返さない)。"""
    conn, p = _provider(tmp_path)
    stale = [b.__class__(b.symbol, b.interval, b.ts - timedelta(days=3),
                         b.open, b.high, b.low, b.close, b.volume)
             for b in _fresh_bars()]
    ohlcv.upsert_cache_bars(conn, stale, source="yfinance")
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               side_effect=OSError("down")):
        with pytest.raises(DataUnhealthy):
            p.get_bars("USDJPY", "1m", 1)


def test_cache_freshness_allows_closed_bar_until_end_plus_grace(
        tmp_path):
    """cache の確定 1m は終端 + freshness + grace (開始から 22 分 30 秒) まで新鮮とみなす。"""
    settings = load_settings(EXAMPLE).model_copy(deep=True)
    last = datetime(2026, 7, 22, 8, 59, tzinfo=timezone.utc)
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    ohlcv.upsert_cache_bars(
        conn, [Bar("USDJPY", "1m", last, 148, 148.1, 147.9, 148.05, 10)],
        source="yfinance")
    healthy = PriceProvider(conn, settings, FixedClock(last + timedelta(minutes=22, seconds=30)))
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               side_effect=OSError("down")):
        assert healthy.get_bars("USDJPY", "1m", 1)[-1].ts == last
    stale = PriceProvider(
        conn, settings, FixedClock(last + timedelta(minutes=22, seconds=30, microseconds=1)))
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               side_effect=OSError("down")), pytest.raises(DataUnhealthy):
        stale.get_bars("USDJPY", "1m", 1)


def test_latest_1m_bar_none_on_unhealthy(tmp_path):
    _, p = _provider(tmp_path)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               side_effect=OSError("down")):
        assert p.latest_1m_bar("USDJPY") is None


def test_latest_1m_bar_logs_unexpected_exception(tmp_path, monkeypatch, caplog):
    """DataUnhealthy 以外も tick は止めないが、技術ログには残す。"""
    _, p = _provider(tmp_path)

    def broken(*_args, **_kwargs):
        raise RuntimeError("unexpected provider bug")

    monkeypatch.setattr(p, "get_bars", broken)
    with caplog.at_level(logging.WARNING, logger="agentic_fx.datafeed.price_provider"):
        assert p.latest_1m_bar("USDJPY") is None
    assert "latest 1m bar failed for USDJPY" in caplog.text
    assert "unexpected provider bug" in caplog.text


def test_latest_1m_bar_returns_last(tmp_path):
    _, p = _provider(tmp_path)
    fresh = _fresh_bars()
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               return_value=fresh):
        assert p.latest_1m_bar("USDJPY").ts == fresh[-2].ts


def test_spec_builtin(tmp_path):
    _, p = _provider(tmp_path)
    assert p.spec("USDJPY").pip_size == 0.01
    assert p.spec("EURUSD").pip_size == 0.0001
    assert p.spec("USDJPY").contract_size == 100_000


def test_spec_unknown_pair_raises(tmp_path):
    _, p = _provider(tmp_path)
    with pytest.raises(DataUnhealthy):
        p.spec("GBPAUD")


def test_td_quote_used_when_mt5_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("TWELVEDATA_API_KEY", "k")
    s = load_settings(EXAMPLE).model_copy(deep=True)
    s.datafeed.mt5.enabled = True
    s.datafeed.twelvedata.enabled = True
    s.datafeed.primary = "mt5"
    s.datafeed.fallbacks = ["twelvedata"]
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    p = PriceProvider(conn, s, FixedClock(NOW))
    tdq = Quote("USDJPY", 148.49, 148.51, NOW, "twelvedata", observed_spread=None)
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_quote",
               side_effect=OSError("down")), \
         patch("agentic_fx.datafeed.price_provider.sources.td_quote",
               return_value=tdq):
        assert p.get_quote("USDJPY").source == "twelvedata"


def _td_only_provider(tmp_path):
    """TD のみ enabled の provider (失敗経路のメッセージを単離するため)。"""
    s = load_settings(EXAMPLE).model_copy(deep=True)
    s.datafeed.twelvedata.enabled = True
    s.datafeed.yfinance.enabled = False
    s.datafeed.primary = "twelvedata"
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return PriceProvider(conn, s, FixedClock(NOW))


def test_td_http_error_does_not_leak_api_key(tmp_path, monkeypatch, caplog):
    """TD の 401 で API キーが DataUnhealthy にもログにも出ないこと。

    td_quote/td_bars は Twelve Data の仕様上 apikey をクエリで送るため、
    httpx の例外文字列は URL ごとキーを含む。集約するこの層で潰す。
    401 という診断情報は残すこと。
    """
    monkeypatch.setenv("TWELVEDATA_API_KEY", "SECRET_KEY_123")
    p = _td_only_provider(tmp_path)
    url = ("https://api.twelvedata.com/quote"
           "?symbol=USD%2FJPY&apikey=SECRET_KEY_123")
    req = httpx.Request("GET", url)
    err = httpx.HTTPStatusError(
        f"Client error '401 Unauthorized' for url '{url}'",
        request=req, response=httpx.Response(401, request=req))
    with caplog.at_level(logging.WARNING, logger="agentic_fx.price"), \
         patch("agentic_fx.datafeed.price_provider.sources.td_quote",
               side_effect=err):
        with pytest.raises(DataUnhealthy) as ei:
            p.get_quote("USDJPY")
    assert "SECRET_KEY_123" not in str(ei.value)
    assert "SECRET_KEY_123" not in caplog.text
    assert "401" in str(ei.value) and "401" in caplog.text


def test_td_bars_http_error_does_not_leak_api_key(tmp_path, monkeypatch, caplog):
    """bars 側の集約も同じ扱い (quote だけ塞いでも意味がない)。"""
    monkeypatch.setenv("TWELVEDATA_API_KEY", "SECRET_KEY_123")
    p = _td_only_provider(tmp_path)
    url = ("https://api.twelvedata.com/time_series"
           "?symbol=USD%2FJPY&apikey=SECRET_KEY_123")
    req = httpx.Request("GET", url)
    err = httpx.HTTPStatusError(
        f"Client error '429 Too Many Requests' for url '{url}'",
        request=req, response=httpx.Response(429, request=req))
    with caplog.at_level(logging.WARNING, logger="agentic_fx.price"), \
         patch("agentic_fx.datafeed.price_provider.sources.td_bars",
               side_effect=err):
        with pytest.raises(DataUnhealthy) as ei:
            p.get_bars("USDJPY", "1m", 1)
    assert "SECRET_KEY_123" not in str(ei.value)
    assert "SECRET_KEY_123" not in caplog.text
    assert "429" in str(ei.value) and "429" in caplog.text


def test_secret_is_redacted_from_non_httpx_messages(tmp_path, monkeypatch, caplog):
    """多層防御: httpx 以外の経路で apikey が混入しても伏字にする。"""
    monkeypatch.setenv("TWELVEDATA_API_KEY", "SECRET_KEY_123")
    p = _td_only_provider(tmp_path)
    with caplog.at_level(logging.WARNING, logger="agentic_fx.price"), \
         patch("agentic_fx.datafeed.price_provider.sources.td_quote",
               side_effect=RuntimeError(
                   "boom while calling ...&apikey=SECRET_KEY_123")):
        with pytest.raises(DataUnhealthy) as ei:
            p.get_quote("USDJPY")
    assert "SECRET_KEY_123" not in str(ei.value)
    assert "SECRET_KEY_123" not in caplog.text
    assert "boom" in str(ei.value)          # 自前メッセージの情報量は落とさない


def test_our_own_error_messages_keep_detail(tmp_path):
    """DataUnhealthy/ValueError など自前のメッセージは削らない (診断に必要)。"""
    _, p = _provider(tmp_path)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               return_value=_gappy_1h_base()):
        with pytest.raises(DataUnhealthy, match="gap"):
            p.get_bars("USDJPY", "4h")


def test_td_skipped_without_api_key(tmp_path, monkeypatch):
    """enabled でも API キーが無ければ試さない (呼べば必ず失敗するため)。"""
    monkeypatch.delenv("TWELVEDATA_API_KEY", raising=False)
    s = load_settings(EXAMPLE).model_copy(deep=True)
    s.datafeed.twelvedata.enabled = True
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    p = PriceProvider(conn, s, FixedClock(NOW))
    yq = Quote("USDJPY", 148.5, 148.5, NOW, "yfinance", observed_spread=None)
    with patch("agentic_fx.datafeed.price_provider.sources.td_quote") as td, \
         patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               return_value=yq):
        assert p.get_quote("USDJPY").source == "yfinance"
    td.assert_not_called()


def test_yfinance_disabled_is_respected(tmp_path):
    s = load_settings(EXAMPLE).model_copy(deep=True)
    s.datafeed.yfinance.enabled = False
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    p = PriceProvider(conn, s, FixedClock(NOW))
    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote") as yq:
        with pytest.raises(DataUnhealthy):
            p.get_quote("USDJPY")
        yq.assert_not_called()


def test_get_bars_derives_4h_from_1h_on_yfinance(tmp_path):
    """yfinance は 4h をネイティブに持たないので 1h から導出する。

    足を固定しない方針のため、4h の要求を拒否せず導出で満たす。
    由来を記録して「ネイティブ 4h」と区別できることも併せて確認する。
    """
    _, p = _provider(tmp_path)   # yfinance のみ enabled
    p.clock = FixedClock(NOW + timedelta(seconds=30))
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               return_value=_fresh_bars(interval="1h", n=100)) as yb:
        bars = p.get_bars("USDJPY", "4h")
    yb.assert_called_once()
    assert yb.call_args.args[1] == "1h"          # 1h を取りに行っている
    assert all(b.interval == "4h" for b in bars)  # 返るのは 4h
    assert "derived" in p.bars_origin("USDJPY", "4h")
    assert p.last_bars_source("USDJPY", "4h") == "yfinance"  # 品質フラグは素の名前


def test_only_base_bars_are_cached_for_derive_only_intervals(tmp_path):
    """導出足は保存せず base 足を保存する (境界がソース依存の足を残さない)。

    ohlcv の PK は (symbol, interval, bar_time) で由来を区別できないため、
    格子の違う 4h が同じ系列に混ざると重複した足を 1 本の系列として返す。
    """
    conn, p = _provider(tmp_path)
    p.clock = FixedClock(NOW + timedelta(seconds=30))
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               return_value=_fresh_bars(interval="1h", n=100)):
        bars = p.get_bars("USDJPY", "4h")
    assert bars and all(b.interval == "4h" for b in bars)
    assert ohlcv.load_cache_bars(conn, "USDJPY", "4h", source="yfinance") == []      # 導出足は保存しない
    assert len(ohlcv.load_cache_bars(conn, "USDJPY", "1h", source="yfinance")) == 100  # base を保存する


def test_get_bars_1d_derives_from_1h_not_4h(tmp_path):
    """1d の base は 1h。4h を base にすると格子問題が裏口から入る。"""
    _, p = _provider(tmp_path, mt5=True)
    p.clock = FixedClock(NOW + timedelta(days=1, hours=12, seconds=30))
    p.settings = p.settings.model_copy(deep=True)
    p.settings.datafeed.freshness_max_min = 3_000
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_bars",
               return_value=_fresh_bars(interval="1h", n=200)) as mb:
        bars = p.get_bars("USDJPY", "1d")
    assert mb.call_args.args[2] == "1h"
    assert all(b.interval == "1d" for b in bars)
    assert p.bars_origin("USDJPY", "1d") == "mt5(1h→1d derived)"


def test_get_bars_derives_30m_from_15m_on_yfinance(tmp_path):
    """分足の導出 (yfinance に 30m は無い)。pandas の freq alias 写像の実地確認。"""
    _, p = _provider(tmp_path)
    p.clock = FixedClock(NOW + timedelta(seconds=30))
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               return_value=_fresh_bars(interval="15m", n=200)) as yb:
        bars = p.get_bars("USDJPY", "30m")
    assert yb.call_args.args[1] == "15m"
    assert all(b.interval == "30m" for b in bars)
    assert all(b.ts.minute % 30 == 0 for b in bars)


def _gappy_1h_base():
    """開場中 (水曜 02:00-06:00 UTC) の 1h 足が 5 本欠けた base 足。

    導出後の 4h では穴がバケット内に吸収されて連続に見える (00-04 バケットは
    00,01 が残り、04-08 バケットは 07 が残るため、4h 側に gap は現れない)。
    base 足の段階で検査しないと素通りする — これが塞ぐべき fail closed の穴。
    """
    dropped = {NOW - timedelta(hours=h) for h in range(6, 11)}
    return [b for b in _fresh_bars(interval="1h", n=100) if b.ts not in dropped]


def test_derive_rejects_source_with_gappy_base_bars(tmp_path):
    """base 足に開場中の欠損があるソースは採用しない (導出足では見えない)。"""
    _, p = _provider(tmp_path)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               return_value=_gappy_1h_base()):
        with pytest.raises(DataUnhealthy, match="gap"):
            p.get_bars("USDJPY", "4h")


def test_derive_gappy_base_falls_through_to_next_candidate(tmp_path):
    """base 不健全の DataUnhealthy は get_bars ごと落とさずフォールバックに流す。"""
    conn, p = _provider(tmp_path)
    p.clock = FixedClock(NOW + timedelta(seconds=30))
    ohlcv.upsert_cache_bars(conn, _fresh_bars(interval="1h", n=100), source="yfinance")
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               return_value=_gappy_1h_base()):
        bars = p.get_bars("USDJPY", "4h")
    assert bars and all(b.interval == "4h" for b in bars)
    assert p.last_bars_source("USDJPY", "4h") == "cache"


def test_derive_accepts_healthy_base_bars(tmp_path):
    """base 足が健全なら従来どおり導出足を返す (非退行)。"""
    _, p = _provider(tmp_path)
    p.clock = FixedClock(NOW + timedelta(seconds=30))
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               return_value=_fresh_bars(interval="1h", n=100)):
        bars = p.get_bars("USDJPY", "4h")
    assert bars and all(b.interval == "4h" for b in bars)
    assert p.last_bars_source("USDJPY", "4h") == "yfinance"


def test_native_4h_is_never_requested_even_when_source_has_it(tmp_path):
    """MT5 は 4h をネイティブに持つが要求しない (境界がソース依存のため)。

    実測 (2026-07-28、稼働中の bridge): MT5 ネイティブ H4 の境界は真 UTC の
    21/01/05/09/13/17 時で、1h から epoch 導出した 4h (00/04/08/12/16/20) と
    1 本も時刻を共有しない。混ざると重複した足が 1 本の系列として返る。
    """
    _, p = _provider(tmp_path, mt5=True)
    p.clock = FixedClock(NOW + timedelta(seconds=30))
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_bars",
               return_value=_fresh_bars(interval="1h", n=100)) as mb:
        bars = p.get_bars("USDJPY", "4h")
    assert mb.call_args.args[2] == "1h"      # ネイティブ 4h を要求しない
    assert all(b.interval == "4h" for b in bars)
    assert p.bars_origin("USDJPY", "4h") == "mt5(1h→4h derived)"
    assert p.last_bars_source("USDJPY", "4h") == "mt5"   # 品質フラグは素の名前


def test_mt5_native_bars_are_stored_under_mt5_live_source(tmp_path):
    """F1 (fix round 1, codex Critical): live MT5 は ohlcv に "mt5-live" と
    して永続化される ("mt5" では一括インポータ用の source と衝突する)。
    品質フラグ (`last_bars_source`) はチェーン表示名 "mt5" のまま変わらない。
    """
    conn, p = _provider(tmp_path, mt5=True)
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_bars",
               return_value=_fresh_bars(interval="1m", n=30)):
        p.get_bars("USDJPY", "1m", 1)
    assert p.last_bars_source("USDJPY", "1m") == "mt5"
    assert len(ohlcv.load_cache_bars(conn, "USDJPY", "1m", source="mt5-live")) == 29
    # プラン 9 Task 16 以降、"mt5" は IMPORT_SOURCES 側の名前なので、
    # キャッシュ読みは「空が返る」ではなく「読み側 allowlist が拒否する」。
    # 混入していないことの保証としては後者の方が強い。
    with pytest.raises(ValueError):
        ohlcv.load_cache_bars(conn, "USDJPY", "1m", source="mt5")


def test_mt5_derived_base_bars_are_stored_under_mt5_live_source(tmp_path):
    """F1: `_derive` の base 足保存も同じ変換を通る。"""
    conn, p = _provider(tmp_path, mt5=True)
    p.clock = FixedClock(NOW + timedelta(seconds=30))
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_bars",
               return_value=_fresh_bars(interval="1h", n=100)):
        p.get_bars("USDJPY", "4h")
    assert len(ohlcv.load_cache_bars(conn, "USDJPY", "1h", source="mt5-live")) == 100


def test_cache_fallback_reads_mt5_live_storage_source(tmp_path):
    """F1+F6: キャッシュフォールバックは "mt5-live" (永続化 ID) で読み、
    "mt5" (チェーン表示名) では読まない。優先順位 (MT5→yfinance) も守る。"""
    conn, p = _provider(tmp_path, mt5=True)
    ohlcv.upsert_cache_bars(conn, _fresh_bars(interval="1m", n=30), source="mt5-live")
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_bars",
               side_effect=OSError("down")), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               side_effect=OSError("down")):
        bars = p.get_bars("USDJPY", "1m", 1)
    assert len(bars) == 29
    assert p.last_bars_source("USDJPY", "1m") == "cache"


def test_cache_fallback_prefers_mt5_live_over_yfinance_cache(tmp_path):
    """F6: source を外側ループにしても、MT5 優先度が yfinance より高いまま
    であること (優先順位が崩れていないことの直接確認)。"""
    conn, p = _provider(tmp_path, mt5=True)
    mt5_bars = _fresh_bars(interval="1m", n=30)
    yf_bars = [b.__class__(b.symbol, b.interval, b.ts, 999, 999, 999, 999,
                           b.volume) for b in mt5_bars]
    ohlcv.upsert_cache_bars(conn, mt5_bars, source="mt5-live")
    ohlcv.upsert_cache_bars(conn, yf_bars, source="yfinance")
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_bars",
               side_effect=OSError("down")), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               side_effect=OSError("down")):
        bars = p.get_bars("USDJPY", "1m", 1)
    assert bars[0].open == mt5_bars[0].open  # mt5-live のキャッシュが優先


def test_cache_fallback_does_not_use_only_first_live_source(tmp_path):
    """sonnet SURVIVED 変異の再現防止: `live_sources` を先頭 1 件だけに
    切り詰めると、優先度 1 位 (mt5) のキャッシュが無い時に 2 位以降
    (yfinance) へフォールバックできなくなる。両方の実装 (source 外側/
    interval 外側どちらでも) で崩れうる普遍的な回帰ガード。"""
    conn, p = _provider(tmp_path, mt5=True)
    # mt5-live のキャッシュは無い。yfinance のキャッシュだけ用意する
    ohlcv.upsert_cache_bars(conn, _fresh_bars(interval="1m", n=30), source="yfinance")
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_bars",
               side_effect=OSError("down")), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               side_effect=OSError("down")):
        bars = p.get_bars("USDJPY", "1m", 1)
    assert len(bars) == 29
    assert p.last_bars_source("USDJPY", "1m") == "cache"


def test_cache_fallback_derives_4h_from_cached_1h(tmp_path):
    """全ソース失敗時、キャッシュの base 足から導出する (4h の行は読まない)。"""
    conn, p = _provider(tmp_path)
    p.clock = FixedClock(NOW + timedelta(seconds=30))
    ohlcv.upsert_cache_bars(conn, _fresh_bars(interval="1h", n=100), source="yfinance")
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               side_effect=OSError("down")):
        bars = p.get_bars("USDJPY", "4h")
    assert bars and all(b.interval == "4h" for b in bars)
    assert all(b.ts.hour % 4 == 0 for b in bars)          # epoch 錨の格子
    assert p.last_bars_source("USDJPY", "4h") == "cache"  # 品質フラグは "cache"
    assert p.bars_origin("USDJPY", "4h") == "cache(1h→4h derived)"


def test_cache_fallback_derives_30m_from_cached_15m(tmp_path):
    """DERIVE_ONLY 外の導出足 (30m) もキャッシュから復元できること。

    導出足は保存しない設計にしたので、30m の行はどこにも存在しない。
    base (15m) の行へ流れないと、修正前は効いていたフォールバックが死ぬ。
    """
    conn, p = _provider(tmp_path)
    p.clock = FixedClock(NOW + timedelta(seconds=30))
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               return_value=_fresh_bars(interval="15m", n=200)):
        p.get_bars("USDJPY", "30m")
    assert ohlcv.load_cache_bars(conn, "USDJPY", "30m", source="yfinance") == []   # 導出足は保存されない
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               side_effect=OSError("down")):
        bars = p.get_bars("USDJPY", "30m")
    assert bars and all(b.interval == "30m" for b in bars)
    assert p.last_bars_source("USDJPY", "30m") == "cache"
    assert p.bars_origin("USDJPY", "30m") == "cache(15m→30m derived)"


def test_cache_direct_read_still_works_for_native_intervals(tmp_path):
    """ネイティブ足は従来どおり interval の行を直読みする (非退行)。"""
    conn, p = _provider(tmp_path)
    ohlcv.upsert_cache_bars(conn, _fresh_bars(interval="15m", n=100), source="yfinance")
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               side_effect=OSError("down")):
        bars = p.get_bars("USDJPY", "15m")
    assert len(bars) == 99
    assert p.bars_origin("USDJPY", "15m") == "cache"


def test_stale_grid_rows_are_not_read_for_derive_only_intervals(tmp_path):
    """旧バイナリが書いた 4h の行は読まない (ブローカー格子の混入を防ぐ)。"""
    conn, p = _provider(tmp_path)
    ohlcv.upsert_cache_bars(conn, _fresh_bars(interval="4h", n=30), source="yfinance")  # 旧形式の残骸
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               side_effect=OSError("down")):
        with pytest.raises(DataUnhealthy):
            p.get_bars("USDJPY", "4h")


def test_cache_fallback_rejects_unhealthy_base(tmp_path):
    """キャッシュの base 足が不健全なら DataUnhealthy (fail closed の非退行)。"""
    conn, p = _provider(tmp_path)
    ohlcv.upsert_cache_bars(conn, _gappy_1h_base(), source="yfinance")
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               side_effect=OSError("down")):
        with pytest.raises(DataUnhealthy):
            p.get_bars("USDJPY", "4h")


def test_get_bars_rejects_unknown_interval(tmp_path):
    _, p = _provider(tmp_path)
    with pytest.raises(ValueError, match="unknown interval"):
        p.get_bars("USDJPY", "3h")


def test_last_bars_source_tracks_quality_flag(tmp_path):
    conn, p = _provider(tmp_path)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               return_value=_fresh_bars()):
        p.get_bars("USDJPY", "1m", 1)
    assert p.last_bars_source("USDJPY", "1m") == "yfinance"
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               side_effect=OSError("down")):
        p.get_bars("USDJPY", "1m", 1)  # キャッシュフォールバック
    assert p.last_bars_source("USDJPY", "1m") == "cache"


def test_healthcheck_requires_bars_too(tmp_path):
    _, p = _provider(tmp_path)
    q = Quote("USDJPY", 148.5, 148.5, NOW, "yfinance", observed_spread=None)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               return_value=q), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               side_effect=OSError("down")):
        with pytest.raises(DataUnhealthy):
            p.healthcheck("USDJPY")  # quote 健全でも bars 全滅なら fail closed


def test_healthcheck_returns_quote_source(tmp_path):
    _, p = _provider(tmp_path)
    q = Quote("USDJPY", 148.5, 148.5, NOW, "yfinance", observed_spread=None)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               return_value=q), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               return_value=_fresh_bars(interval="1h", n=50)):
        assert p.healthcheck("USDJPY") == "yfinance"


def test_healthcheck_covers_all_primary_intervals(tmp_path):
    """primary_intervals を増やせば healthcheck の対象も増える (1h 決め打ちでない)。"""
    s = load_settings(EXAMPLE).model_copy(deep=True)
    s.datafeed.primary_intervals = ["1h", "15m"]
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    p = PriceProvider(conn, s, FixedClock(NOW))
    q = Quote("USDJPY", 148.5, 148.5, NOW, "yfinance", observed_spread=None)

    def _bars(pair, interval, days):
        if interval == "15m":
            raise OSError("down")
        return _fresh_bars(interval=interval, n=50)

    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               return_value=q), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               side_effect=_bars):
        with pytest.raises(DataUnhealthy):
            p.healthcheck("USDJPY")


def test_healthcheck_ignores_unavailable_context_timeframe(tmp_path):
    s = load_settings(EXAMPLE).model_copy(deep=True)
    s.datafeed.decision_timeframes = ["15m"]
    s.datafeed.primary_intervals = ["15m"]
    s.datafeed.context_timeframes = ["1h"]
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    p = PriceProvider(conn, s, FixedClock(NOW))
    q = Quote("USDJPY", 148.5, 148.5, NOW, "yfinance", observed_spread=None)
    requested = []

    def _bars(pair, interval, days):
        requested.append(interval)
        if interval == "1h":
            raise OSError("context unavailable")
        return _fresh_bars(interval=interval, n=50)

    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               return_value=q), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               side_effect=_bars):
        assert p.healthcheck("USDJPY") == "yfinance"
    assert requested == ["15m"]


# ---- to_account_rate -------------------------------------------------------
#
# 改訂第 16 版 (口座通貨と換算) 準拠。旧 quote_to_account_rate からの変更点:
# ①戻り値が ConversionRate 値オブジェクト (float ではない)
# ②mid ではなく保守側 (直接=ask、逆数=1/bid、クロスは脚ごと保守側) を使う
# ③脚間・判断内スナップショットの時刻差 (skew) を検証する
# 互換 alias は作らないため、呼び出し側は全て to_account_rate に更新する。

_SKEW = 20.0  # settings.yaml.example の freshness_max_min と同じ値を再利用


def _quote_map(**prices):
    """pair → (bid, ask) を返す yf_quote のスタブを作る。"""
    def _fn(pair):
        if pair not in prices:
            raise OSError(f"no data for {pair}")
        bid, ask = prices[pair]
        return Quote(pair, bid, ask, NOW, "yfinance", observed_spread=None)
    return _fn


def _rate(p, ccy, account_ccy, **kw):
    kw.setdefault("reference_ts", NOW)
    kw.setdefault("max_skew_min", _SKEW)
    return p.to_account_rate(ccy, account_ccy, **kw)


def test_to_account_rate_same_currency_is_one(tmp_path):
    """同一通貨はレート取得を試みない (無用な外部アクセス・失敗点を作らない)。"""
    _, p = _provider(tmp_path)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote") as yq:
        rate = _rate(p, "JPY", "JPY")
    yq.assert_not_called()
    assert rate.value == 1.0
    assert rate.from_ccy == "JPY" and rate.to_ccy == "JPY"


def test_to_account_rate_direct_pair_uses_ask_not_mid(tmp_path):
    """quote=USD / account=JPY → 直接ペア USDJPY の **ask** (保守側)。

    保守側を mid に変える変異のピン: mid (148.5) ではなく ask (149.0) を
    使うことをここで固定する。
    """
    _, p = _provider(tmp_path)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               side_effect=_quote_map(USDJPY=(148.0, 149.0))):
        rate = _rate(p, "USD", "JPY")
    assert rate.value == pytest.approx(149.0)
    assert rate.value != pytest.approx(148.5)   # mid ではない
    assert rate.from_ccy == "USD" and rate.to_ccy == "JPY"
    assert rate.leg_ts == (NOW,)


def test_to_account_rate_inverse_pair_uses_one_over_bid(tmp_path):
    """quote=JPY / account=USD → USDJPY の **1/bid** (保守側)。"""
    _, p = _provider(tmp_path)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               side_effect=_quote_map(USDJPY=(148.0, 149.0))):
        rate = _rate(p, "JPY", "USD")
    assert rate.value == pytest.approx(1 / 148.0)
    assert rate.value != pytest.approx(1 / 148.5)   # mid の逆数ではない
    assert rate.value * 148.0 == pytest.approx(1.0)


def test_to_account_rate_via_usd_cross(tmp_path):
    """直接・逆ペアとも無い場合は USD 経由 (EUR→USD→JPY)、脚ごとに保守側。"""
    _, p = _provider(tmp_path)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               side_effect=_quote_map(EURUSD=(1.08, 1.09),
                                      USDJPY=(148.0, 149.0))):
        rate = _rate(p, "EUR", "JPY")
    assert rate.value == pytest.approx(1.09 * 149.0)  # 両脚とも ask (保守側)
    assert len(rate.leg_ts) == 2


def test_to_account_rate_eurjpy_golden_matches_order_calc_profit(tmp_path):
    """EURUSD golden (ブリーフ実測): 1 lot +100pt → 100 USD → 16,367 JPY
    @ USDJPY 163.665 (order_calc_profit 実測、2026-07-29 OANDA-Japan)。

    ask==bid==163.665 に揃える — mid でも同じ数値になってしまうと、
    「保守側」のピンと golden が偶然一致してしまい変異を殺せないため。
    """
    _, p = _provider(tmp_path)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               side_effect=_quote_map(EURUSD=(1.0999, 1.1001),
                                      USDJPY=(163.665, 163.665))):
        rate = _rate(p, "USD", "JPY")
    pnl_usd = 100.0
    pnl_jpy = pnl_usd * rate.value
    assert pnl_jpy == pytest.approx(16_367, abs=1)


def test_to_account_rate_stale_quote_raises(tmp_path):
    """レート用 quote が陳腐なら DataUnhealthy (握りつぶさない)。

    古いレートでのサイジングは無音の過大建玉になる。
    """
    _, p = _provider(tmp_path)
    stale = Quote("USDJPY", 148.0, 149.0, NOW - timedelta(hours=5), "yfinance", observed_spread=None)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               return_value=stale):
        with pytest.raises(DataUnhealthy):
            _rate(p, "USD", "JPY")


def test_to_account_rate_unknown_symbol_raises(tmp_path):
    """VENDOR_SYMBOLS 未登録の通貨対は DataUnhealthy。

    GBP は EURGBP/GBPJPY クロス解決テスト向けに GBPUSD を登録したため、
    ここでは未登録のまま残る通貨 (CHF) を使う。
    """
    _, p = _provider(tmp_path)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote") as yq:
        with pytest.raises(DataUnhealthy, match="CHF"):
            _rate(p, "CHF", "JPY")
    yq.assert_not_called()   # 存在しないシンボルを取りに行かない


def test_to_account_rate_cross_missing_leg_raises(tmp_path):
    """USD 経由の片脚が取れなければ DataUnhealthy (推測で埋めない)。"""
    _, p = _provider(tmp_path)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               side_effect=_quote_map(EURUSD=(1.08, 1.08))):
        with pytest.raises(DataUnhealthy):
            _rate(p, "EUR", "JPY")


def test_to_account_rate_gbp_jpy_cross_via_usd(tmp_path):
    """GBP→JPY: GBPJPY 直接シンボル未登録のため GBPUSD × USDJPY で解決し、
    保守側 (両脚 ask) を使うこと。この 1 通貨対の解決は GBPJPY (base=GBP)・
    EURGBP (quote=GBP) の両ペアの換算が共通して依拠する経路 (設計書の
    「①直接→②逆ペア→③USD経由クロス」は通貨対にのみ依存し、取引ペア文字列
    には依存しない汎用関数であることの確認)。"""
    _, p = _provider(tmp_path)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               side_effect=_quote_map(GBPUSD=(1.25, 1.26),
                                      USDJPY=(163.0, 163.665))):
        rate = _rate(p, "GBP", "JPY")
    assert rate.value == pytest.approx(1.26 * 163.665)
    assert len(rate.leg_ts) == 2


def test_to_account_rate_snapshot_skew_exceeded_raises(tmp_path):
    """判断の基準時刻 (reference_ts) とレートの観測時刻の差が
    max_skew_min を超えたら fail closed。脚自体は fresh (validate_quote は
    通る) でも、判断全体としては古い組み合わせになり得るため。"""
    _, p = _provider(tmp_path)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               side_effect=_quote_map(USDJPY=(148.0, 149.0))):
        with pytest.raises(DataUnhealthy, match="skew"):
            _rate(p, "USD", "JPY",
                 reference_ts=NOW + timedelta(minutes=_SKEW + 1))


def test_to_account_rate_cross_leg_skew_exceeded_raises(tmp_path):
    """クロスの 2 脚が互いに freshness 内でも、脚同士の時刻差が
    max_skew_min を超えれば fail closed。"""
    _, p = _provider(tmp_path)

    # 両脚とも個別には fresh (freshness_max_min=20 以内) だが、一方は
    # +2 分 (未来許容の上限ぎりぎり)・他方は -20 分 (陳腐化の上限ぎりぎり)
    # なので脚間の差は 22 分 > 20 分 (max_skew_min) になる。
    def _fn(pair):
        if pair == "EURUSD":
            return Quote(pair, 1.08, 1.08, NOW + timedelta(minutes=2),
                        "yfinance", observed_spread=None)
        if pair == "USDJPY":
            return Quote(pair, 148.0, 149.0, NOW - timedelta(minutes=_SKEW),
                        "yfinance", observed_spread=None)
        raise OSError(f"no data for {pair}")

    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               side_effect=_fn):
        with pytest.raises(DataUnhealthy, match="skew"):
            _rate(p, "EUR", "JPY", reference_ts=NOW)


def test_to_account_rate_deadline_check_called_before_each_cross_leg(tmp_path):
    """PROV-1 (確定仕様 #5): USD クロスの `for spec in legs` の各脚の前で
    `deadline_check` が呼ばれ、そこで拒否されると 2 脚目の `_rate_of`
    (=quote 取得) が実行されない。"""
    _, p = _provider(tmp_path)
    checked: list[str] = []

    def deadline_check(leg: str) -> None:
        checked.append(leg)
        if leg == "rate:EUR:USDJPY":
            raise DataUnhealthy(f"gather deadline exceeded before {leg}")

    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               side_effect=_quote_map(EURUSD=(1.08, 1.09),
                                      USDJPY=(148.0, 149.0))) as yq:
        with pytest.raises(DataUnhealthy, match="gather deadline exceeded"):
            _rate(p, "EUR", "JPY", deadline_check=deadline_check)

    assert checked == ["rate:EUR:EURUSD", "rate:EUR:USDJPY"]
    # 2 脚目で打ち切ったので quote 取得は 1 回 (EURUSD) だけ
    assert yq.call_count == 1


def test_to_account_rate_deadline_check_not_called_for_direct_pair(tmp_path):
    """スコープ確認: 直接/逆ペア (1 脚) は `for spec in legs` を通らない
    ため `deadline_check` は呼ばれない (確定仕様 #5 のスコープは USD
    クロスの脚間のみ)。"""
    _, p = _provider(tmp_path)
    checked: list[str] = []
    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               side_effect=_quote_map(USDJPY=(148.0, 149.0))):
        _rate(p, "USD", "JPY", deadline_check=checked.append)
    assert checked == []


def test_to_account_rate_deadline_check_default_none_is_backward_compatible(
        tmp_path):
    """`deadline_check` 省略時 (既定 None) は素通り — 既存の全呼び出し元
    (直接/逆ペア/クロスいずれも) の挙動を変えないことの pin。"""
    _, p = _provider(tmp_path)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               side_effect=_quote_map(EURUSD=(1.08, 1.09),
                                      USDJPY=(148.0, 149.0))):
        rate = _rate(p, "EUR", "JPY")  # deadline_check を渡さない
    assert rate.value == pytest.approx(1.09 * 149.0)


def test_readonly_provider_skips_bar_cache_write(tmp_path):
    """CR-4 対応 (裁定書 F-5): readonly=True で構築した PriceProvider は
    get_bars 成功時に ohlcv.upsert_cache_bars を呼ばない — RO 接続下でも
    `sqlite3.OperationalError` にならないことの単体ピン。"""
    s = load_settings(EXAMPLE)
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    p = PriceProvider(conn, s, FixedClock(NOW + timedelta(seconds=30)), readonly=True)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               return_value=_fresh_bars()):
        bars = p.get_bars("USDJPY", "1m", 1)
    assert len(bars) == 30
    assert ohlcv.load_cache_bars(conn, "USDJPY", "1m", source="yfinance") == []


def test_readonly_provider_skips_derived_bar_cache_write(tmp_path):
    """readonly=True は _derive 経路 (base 足の保存) でも書込をスキップする。"""
    s = load_settings(EXAMPLE)
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    p = PriceProvider(conn, s, FixedClock(NOW + timedelta(seconds=30)), readonly=True)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               return_value=_fresh_bars(interval="1h", n=100)):
        p.get_bars("USDJPY", "4h", 5)
    assert ohlcv.load_cache_bars(conn, "USDJPY", "1h", source="yfinance") == []


def test_cached_bars_since_is_not_none_and_varies_with_lookback_days(
        tmp_path, monkeypatch):
    """spec ③ テスト 15: 非既定の lookback_days が get_bars から
    load_cache_bars(since=...) まで届く。helper 側で既定値を推測する退行は
    「lookback_days を変えても since が変わらない」形で現れるため、
    2 回の呼び出しを比較して単調性を確認する (固定値埋め込みも検出する)。
    """
    conn, p = _provider(tmp_path)
    captured_since = []
    orig = ohlcv.load_cache_bars

    def _spy(conn_, symbol, interval, *, source, since=None, until=None):
        captured_since.append(since)
        return orig(conn_, symbol, interval, source=source, since=since,
                    until=until)

    monkeypatch.setattr(ohlcv, "load_cache_bars", _spy)
    with patch("agentic_fx.datafeed.price_provider.sources.yf_bars",
               side_effect=OSError("down")):
        with pytest.raises(DataUnhealthy):
            p.get_bars("USDJPY", "1m", 1)
        since_for_1 = captured_since[-1]
        with pytest.raises(DataUnhealthy):
            p.get_bars("USDJPY", "1m", 20)
        since_for_20 = captured_since[-1]

    assert since_for_1 is not None
    assert since_for_20 is not None
    assert since_for_20 < since_for_1


def test_window_independent_of_cache_base_used_for_derivation(tmp_path, monkeypatch):
    """spec ③ テスト 4: 窓は「キャッシュ側の base」に依存しない — 1m から
    1h を作っても窓は 5 日 (キャッシュ base の比を誤って使う退行なら
    60 倍の 300 日になる)。"""
    conn, p = _provider(tmp_path)
    captured = {}
    orig = ohlcv.load_cache_bars

    def _spy(conn_, symbol, interval, *, source, since=None, until=None):
        captured.setdefault(interval, since)
        return orig(conn_, symbol, interval, source=source, since=since,
                    until=until)

    monkeypatch.setattr(ohlcv, "load_cache_bars", _spy)
    p._cached_bars("USDJPY", "1h", NOW, [], 5)

    since_1m = captured["1m"]
    assert NOW - since_1m <= timedelta(days=5, hours=1)  # floor の余白込み
    assert NOW - since_1m > timedelta(days=4)


def test_rows_older_than_window_are_excluded(tmp_path):
    """spec ③ テスト 5: 窓より古い行が結果に入らない。"""
    conn, p = _provider(tmp_path)
    old_bar = Bar("USDJPY", "1h", NOW - timedelta(days=10), 148, 148.1,
                 147.9, 148.05, 10)
    fresh_bar = Bar("USDJPY", "1h", NOW - timedelta(hours=1, minutes=1), 148, 148.1,
                    147.9, 148.05, 10)
    ohlcv.upsert_cache_bars(conn, [old_bar, fresh_bar], source="yfinance")

    result = p._cached_bars("USDJPY", "1h", NOW, [], 5)

    assert result is not None
    cached, origin = result
    assert origin == "cache"
    assert len(cached) == 1
    assert cached[0].ts == fresh_bar.ts


def test_direct_read_candidate_since_is_not_floored(tmp_path, monkeypatch):
    """spec ③ テスト 6: 直読候補 (src == interval) は window_start を
    そのまま渡す (floor すると要求より広く返してしまう)。"""
    conn, p = _provider(tmp_path)
    p.settings = p.settings.model_copy(deep=True)
    p.settings.datafeed.freshness_max_min = 120
    now = datetime(2026, 7, 22, 1, 30, 0, tzinfo=timezone.utc)
    captured = {}
    orig = ohlcv.load_cache_bars

    def _spy(conn_, symbol, interval, *, source, since=None, until=None):
        captured.setdefault(interval, since)
        return orig(conn_, symbol, interval, source=source, since=since,
                    until=until)

    monkeypatch.setattr(ohlcv, "load_cache_bars", _spy)
    p._cached_bars("USDJPY", "1h", now, [], 0)  # lookback_days=0 → window_start=now

    assert captured["1h"] == now  # 未 floor


def test_derive_candidate_since_is_floored_to_requested_interval(
        tmp_path, monkeypatch):
    """spec ③ テスト 7: 導出候補 (src != interval) は要求 interval の
    境界へ floor される — floor の基準は要求 interval であって base の
    interval ではない (1h を作るなら 1h 境界)。"""
    conn, p = _provider(tmp_path)
    now = datetime(2026, 7, 22, 0, 47, 0, tzinfo=timezone.utc)
    captured = {}
    orig = ohlcv.load_cache_bars

    def _spy(conn_, symbol, interval, *, source, since=None, until=None):
        captured.setdefault(interval, since)
        return orig(conn_, symbol, interval, source=source, since=since,
                    until=until)

    monkeypatch.setattr(ohlcv, "load_cache_bars", _spy)
    p._cached_bars("USDJPY", "1h", now, [], 0)

    assert captured["1m"] == datetime(2026, 7, 22, 0, 0, 0, tzinfo=timezone.utc)


def test_query_truncation_does_not_leave_partial_leading_bucket(tmp_path):
    """spec ③ テスト 8 (テスト 7 とは別の観測点): floor されたクエリ境界の
    ため、導出バケットの先頭が「クエリ切断由来の部分バケット」にならない
    こと。open を分単位で単調増加させ、floor が無ければバケットの open が
    境界時刻の行ではなく now 直前の 1 行だけを反映してしまうことを検出
    する。"""
    conn, p = _provider(tmp_path)
    p.settings = p.settings.model_copy(deep=True)
    p.settings.datafeed.freshness_max_min = 120
    now = datetime(2026, 7, 22, 1, 30, 0, tzinfo=timezone.utc)
    boundary = datetime(2026, 7, 22, 0, 0, 0, tzinfo=timezone.utc)
    bars = [Bar("USDJPY", "1m", boundary + timedelta(minutes=i),
               148.0 + i * 0.01, 148.1 + i * 0.01, 147.9 + i * 0.01,
               148.05 + i * 0.01, 10)
               for i in range(91)]  # 00:00 (境界) 〜 01:30 (forming)
    ohlcv.upsert_cache_bars(conn, bars, source="yfinance")

    result = p._cached_bars("USDJPY", "1h", now, [], 1)

    assert result is not None
    derived, origin = result
    assert origin == "cache(1m→1h derived)"
    assert len(derived) == 1
    assert derived[0].ts == boundary
    assert derived[0].open == 148.0


def test_read_volume_bounded_by_window_regardless_of_accumulation(tmp_path):
    """spec ③ テスト 13: DB の蓄積量に関係なく、読み込み件数が窓ぶんに
    収まる。"""
    conn, p = _provider(tmp_path)
    bars = [Bar("USDJPY", "1h", NOW - timedelta(hours=i, minutes=1), 148, 148.1, 147.9,
               148.05, 10) for i in range(30 * 24)]  # 30 日分
    ohlcv.upsert_cache_bars(conn, bars, source="yfinance")

    result = p._cached_bars("USDJPY", "1h", NOW, [], 5)  # 窓は 5 日 (native)

    assert result is not None
    cached, origin = result
    assert origin == "cache"
    assert len(cached) <= 5 * 24 + 1  # 窓 5 日ぶん (端数の余裕を許容)


def test_prior_source_window_failure_does_not_block_next_source(
        tmp_path, monkeypatch):
    """spec ③ テスト 16: 先順位 source が導出不能でも、後順位 source の
    健全なキャッシュに進む。窓計算は source 単位の try の中に置くこと —
    try の外に置くと先順位 source の失敗が後順位のキャッシュ試行を殺す。"""
    conn, p = _provider(tmp_path, mt5=True)  # mt5 有効 → チェーン先頭
    # mt5 の能力を落とし、5m を提供も導出もできないようにする
    monkeypatch.setitem(sources.NATIVE_INTERVALS, "mt5", frozenset())
    fresh = _fresh_bars(interval="5m", n=30)
    ohlcv.upsert_cache_bars(conn, fresh, source="yfinance")

    result = p._cached_bars("USDJPY", "5m", NOW, [], 5)

    assert result is not None
    cached, origin = result
    assert origin == "cache"


def test_cache_window_is_widened_by_derive_ratio(tmp_path, monkeypatch):
    """spec ③ テスト 4 の裏面 (配線の検査): 導出が要る interval では窓が
    ライブ経路と同じ ratio 倍に広がる。cache_window.live_window_days を
    呼ばず lookback_days をそのまま使う退行は、単体 (test_cache_window)
    が緑のまま素通りするのでここで殺す。"""
    conn, p = _provider(tmp_path)
    captured = {}
    orig = ohlcv.load_cache_bars

    def _spy(conn_, symbol, interval, *, source, since=None, until=None):
        captured.setdefault(interval, since)
        return orig(conn_, symbol, interval, source=source, since=since,
                    until=until)

    monkeypatch.setattr(ohlcv, "load_cache_bars", _spy)
    p._cached_bars("USDJPY", "4h", NOW, [], 5)   # 4h は DERIVE_ONLY → base 1h, ratio 4
    span = NOW - captured["1h"]
    assert timedelta(days=20) <= span < timedelta(days=20, hours=4)


# ---- A2-3a [quote-primary-only]: primary 固定 + 明示 fallback ---------------


def _mt5_primary_provider(tmp_path, fallbacks=None, activity=None):
    s = load_settings(EXAMPLE).model_copy(deep=True)
    s.datafeed.mt5.enabled = True
    s.datafeed.primary = "mt5"
    s.datafeed.fallbacks = fallbacks or []
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn, PriceProvider(conn, s, FixedClock(NOW), activity=activity)


def test_no_fallback_quote_does_not_call_yfinance_on_mt5_failure(tmp_path):
    """fallbacks 無しなら primary (mt5) 失敗で即 DataUnhealthy。yfinance は
    enabled でも一度も呼ばれない (無言のフォールバック禁止、2026-09 裁定)。"""
    _, p = _mt5_primary_provider(tmp_path)
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_quote",
               side_effect=OSError("bridge down")), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_quote") as yf:
        with pytest.raises(DataUnhealthy):
            p.get_quote("USDJPY")
    yf.assert_not_called()


def test_no_fallback_bars_does_not_call_yfinance_on_mt5_failure(tmp_path):
    _, p = _mt5_primary_provider(tmp_path)
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_bars",
               side_effect=OSError("bridge down")), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_bars") as yf:
        with pytest.raises(DataUnhealthy):
            p.get_bars("USDJPY", "1m", 1)
    yf.assert_not_called()


def test_explicit_fallback_used_when_primary_quote_fails(tmp_path):
    _, p = _mt5_primary_provider(tmp_path, fallbacks=["yfinance"])
    yq = Quote("USDJPY", 148.5, 148.5, NOW, "yfinance", observed_spread=None)
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_quote",
               side_effect=OSError("down")), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               return_value=yq) as yf:
        assert p.get_quote("USDJPY").source == "yfinance"
    yf.assert_called_once()


def test_fallback_activity_written_once_per_transition(tmp_path):
    """状態が変わるまで activity は 1 回だけ (毎 tick は出さない)。復帰後に
    再度落ちたら改めて 1 回出る。"""
    activity = ActivityLog(tmp_path / "activity.log")
    _, p = _mt5_primary_provider(tmp_path, fallbacks=["yfinance"],
                                 activity=activity)
    yq = Quote("USDJPY", 148.5, 148.5, NOW, "yfinance", observed_spread=None)
    mq = Quote("USDJPY", 148.49, 148.51, NOW, "mt5", observed_spread=None)

    def _fallback_events():
        return [l for l in activity.tail(50, Category.SYSTEM)
                if "price_source_fallback" in l]

    # tick 1: mt5 down -> yfinance フォールバック、activity 1 件
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_quote",
               side_effect=OSError("down")), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               return_value=yq):
        assert p.get_quote("USDJPY").source == "yfinance"
    assert len(_fallback_events()) == 1

    # tick 2: 依然 mt5 down (状態不変) -> 増えない
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_quote",
               side_effect=OSError("down")), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               return_value=yq):
        assert p.get_quote("USDJPY").source == "yfinance"
    assert len(_fallback_events()) == 1

    # 復帰: mt5 が直る -> primary に戻る (通知しない)
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_quote",
               return_value=mq):
        assert p.get_quote("USDJPY").source == "mt5"
    assert len(_fallback_events()) == 1

    # 再度 down -> 状態が変わったので 2 件目
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_quote",
               side_effect=OSError("down")), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_quote",
               return_value=yq):
        assert p.get_quote("USDJPY").source == "yfinance"
    assert len(_fallback_events()) == 2


def test_readonly_provider_ignores_fallbacks_even_when_configured(tmp_path):
    """readonly tool の契約 (A2-1b) は変えない: fallbacks が設定されていても
    readonly provider は primary だけを試す。"""
    s = load_settings(EXAMPLE).model_copy(deep=True)
    s.datafeed.mt5.enabled = True
    s.datafeed.primary = "mt5"
    s.datafeed.fallbacks = ["yfinance"]
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    p = PriceProvider(conn, s, FixedClock(NOW), readonly=True)
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_quote",
               side_effect=OSError("down")), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_quote") as yf:
        with pytest.raises(DataUnhealthy):
            p.get_quote("USDJPY")
    yf.assert_not_called()


def test_fallbacks_are_tried_in_declared_order_and_stop_at_first_success(tmp_path, monkeypatch):
    """fallbacks は宣言した順に試し、先に成功した源で止まる (順序を集合化・逆順にする
    変異を殺す)。primary=mt5 失敗 → yfinance 成功 → twelvedata は呼ばれない。"""
    monkeypatch.setenv("TWELVEDATA_API_KEY", "dummy")
    _, p = _mt5_primary_provider(tmp_path, fallbacks=["yfinance", "twelvedata"])
    p.settings.datafeed.twelvedata.enabled = True
    calls = []

    def yf_ok(*args, **kwargs):
        calls.append("yfinance")
        return Quote("USDJPY", 148.5, 148.5, NOW, "yfinance", observed_spread=None)

    with patch("agentic_fx.datafeed.price_provider.sources.mt5_quote",
               side_effect=OSError("bridge down")), \
         patch("agentic_fx.datafeed.price_provider.sources.yf_quote", side_effect=yf_ok), \
         patch("agentic_fx.datafeed.price_provider.sources.td_quote") as td:
        p.get_quote("USDJPY")
    assert calls == ["yfinance"]
    td.assert_not_called()
    # 逆順に宣言すれば twelvedata が先に呼ばれる
    _, p2 = _mt5_primary_provider(tmp_path, fallbacks=["twelvedata", "yfinance"])
    p2.settings.datafeed.twelvedata.enabled = True
    with patch("agentic_fx.datafeed.price_provider.sources.mt5_quote",
               side_effect=OSError("bridge down")), \
         patch("agentic_fx.datafeed.price_provider.sources.td_quote",
               return_value=Quote("USDJPY", 148.5, 148.5, NOW, "twelvedata", observed_spread=None)) as td2, \
         patch("agentic_fx.datafeed.price_provider.sources.yf_quote") as yf2:
        p2.get_quote("USDJPY")
    td2.assert_called_once()
    yf2.assert_not_called()
