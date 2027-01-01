"""取得の回の後の作成から、`afx_market` の応答まで。"""
from __future__ import annotations

import functools
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlparse

import httpx
import pytest
import yaml

from agentic_fx.config import Settings
from agentic_fx.core.market_hours import is_market_open
from agentic_fx.core.market_map_build import build_market_map
from agentic_fx.core.market_map_fetch import FetchResult, MarketMapFetchTick
from agentic_fx.datafeed.price_provider import instrument_spec
from agentic_fx.ops import keys
from agentic_fx.ops.client import ApiClient
from agentic_fx.ops.contracts import Principal
from agentic_fx.store.db import connect
from tests.market_map_fixtures import AS_OF, SYMBOLS, bar, seed_bars, seed_history

from ._api import make_api
from .conftest import REPO
from .test_mcp_server import _call

NOW = AS_OF + timedelta(minutes=2)


def _bridge(url, headers=None, timeout=None):
    parsed = urlparse(url)
    _, kind, symbol = parsed.path.split("/")
    if kind == "quote":
        price = bar(symbol, AS_OF)[1]
        payload = {"symbol": symbol, "bid": price, "ask": price * 1.0001,
                   "spread_points": 1, "time": NOW.isoformat()}
    else:
        query = parse_qs(parsed.query)
        t = datetime.fromisoformat(unquote(query["from"][0]))
        end = datetime.fromisoformat(unquote(query["to"][0]))
        bars = []
        while t <= end:
            if is_market_open(t):
                row = bar(symbol, t)
                bars.append(dict(zip(("time", "open", "high", "low", "close", "volume"), row)))
            t += timedelta(hours=1)
        payload = {"symbol": symbol, "interval": "1h", "bars": bars}
    return httpx.Response(200, json=payload, request=httpx.Request("GET", url))


@pytest.fixture
def live(ops_env, monkeypatch):
    raw = yaml.safe_load((REPO / "config" / "settings.yaml.example").read_text(encoding="utf-8"))
    raw["market_map"] = {"symbols": SYMBOLS}
    raw["datafeed"]["mt5"]["enabled"] = True
    raw["datafeed"]["primary"] = "yfinance"
    raw["display_timezone"] = "Asia/Tokyo"
    ops_env.settings = Settings.model_validate(raw)
    ops_env.wall.now = NOW + timedelta(minutes=5)
    directory = keys.key_dir(ops_env.root)
    keys.ensure_initialized(directory, root=ops_env.root)
    keys.enroll(directory, Principal.SUPERVISOR)
    monkeypatch.setattr(ApiClient, "_verify", lambda _client, _sock: None)
    api = make_api(ops_env)
    yield api
    api.server.stop(5.0)


def test_the_map_made_after_the_fetch_is_read_by_the_tool(live, ops_env):
    # 取得が直近の 48 本を足すので、その前までを入れておく
    seed_bars(ops_env.conn, end=AS_OF - timedelta(hours=1))
    for pair in ("USDJPY", "EURUSD"):
        seed_history(ops_env.conn, pair)
    mono = [1000.0]

    def wait(seconds):
        mono[0] += seconds
        return False

    stop = threading.Event()
    # 参照銘柄は評価用の履歴だけを読む。業者には頼まない
    ops_env.conn.executemany(
        "INSERT INTO ohlcv_history (symbol, interval, bar_time, open, high, low, close, "
        "volume, source) VALUES ('XAUUSD', '1m', ?, ?, ?, ?, ?, 1, 'mt5')",
        [((t - timedelta(minutes=1)).isoformat(), *[price] * 4)
         for t, price in ((AS_OF - timedelta(days=1), 100.0), (AS_OF, 110.0))])
    ops_env.conn.commit()
    asked = []

    def bridge(url, **kwargs):
        asked.append(urlparse(url).path.split("/")[2])
        return _bridge(url, **kwargs)

    build = functools.partial(
        build_market_map, currencies=dict(SYMBOLS), pairs=["USDJPY", "EURUSD"],
        watch_symbols=["XAUUSD"],
        base_interval="1m", pip_size_fn=lambda pair: instrument_spec(pair).pip_size,
        write_scope=None, stop_event=stop, clock=lambda: NOW,
        monotonic=lambda: mono[0], wait=wait)
    tick = MarketMapFetchTick(
        open_conn=lambda: connect(ops_env.db_path), symbols=list(SYMBOLS.values()),
        base_url="http://bridge.invalid", state_fn=lambda conn: "ready",
        grace=timedelta(seconds=30), stop_event=stop, clock=lambda: NOW,
        monotonic=lambda: mono[0], wait=wait, request=bridge, after_fetch=build)
    assert tick.run_once() is True

    response = _call(ops_env.root, "afx_market")
    print(json.dumps(response, ensure_ascii=False, indent=1))
    assert response["state"] == "現在"
    assert response["note"] == "今の状態の説明で、予測ではない。未採点"
    assert response["price_zones"]["name"] == "取引の多い価格帯 (近似。建玉ではない)"
    assert response["as_of"]["utc"] == AS_OF.isoformat()
    assert response["as_of"]["local"] == (AS_OF + timedelta(hours=9)).strftime("%Y-%m-%dT%H:%M:%S+09:00")
    assert [r["currency"] for r in response["strength"]["5d"]["ranking"]][0] != "NZD"
    assert len(response["strength"]["5d"]["ranking"]) == 8
    assert set(response["trends"]) == set(SYMBOLS.values())
    assert response["price_zones"]["pairs"]["USDJPY"]["zones"]
    assert response["price_zones"]["pairs"]["EURUSD"]["zones"]
    quotes = ops_env.conn.execute("SELECT quotes_json FROM market_maps").fetchone()[0]
    assert set(json.loads(quotes)) == set(SYMBOLS.values())
    assert set(asked) == set(SYMBOLS.values())
    assets = response["assets"]
    assert assets["note"] == "値動きは資金の移動量ではない。8 通貨の平均で見た変化。7 日の普段との比は目安。"
    gold = assets["items"]["XAUUSD"]
    assert gold["group"] == "金" and gold["end"]["utc"] == AS_OF.isoformat()
    assert gold["periods"]["24h"]["change_pct"] == pytest.approx(9.531)
    assert gold["periods"]["24h"]["average_change_pct"] is not None
    assert "truncated" not in response


def test_no_map_yet_and_a_daemon_that_is_down(live, ops_env):
    missing = _call(ops_env.root, "afx_market")
    assert missing["state"] == "not_created_yet"
    assert missing["message"] == "見取り図はまだ作られていません"
    seed_bars(ops_env.conn)
    build_market_map(
        ops_env.conn, FetchResult(NOW, {}, time.monotonic() + 600), currencies=dict(SYMBOLS),
        pairs=["USDJPY"], watch_symbols=[], base_interval="1m", pip_size_fn=lambda pair: 0.01, write_scope=None,
        stop_event=threading.Event(), clock=lambda: NOW)
    ops_env.wall.now = datetime(2026, 7, 22, 14, 0, tzinfo=timezone.utc)
    ops_env.conn.execute("UPDATE market_maps SET last_bar_at=?",
                         (datetime(2026, 7, 24, 20, tzinfo=timezone.utc).isoformat(),))
    ops_env.conn.commit()
    ops_env.wall.now = datetime(2026, 7, 25, 10, 0, tzinfo=timezone.utc)
    assert _call(ops_env.root, "afx_market")["state"] == "閉場中。最後の状態"
    live.server.stop(5.0)
    assert _call(ops_env.root, "afx_market")["reason"] == "daemon_unreachable"
