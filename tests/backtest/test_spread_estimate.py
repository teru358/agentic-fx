"""spread の無い足は、同じ系列の時間帯別の平均を費用の計算だけに使う。"""
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.backtest import holdout
from agentic_fx.backtest.dataset import HistoryDataset
from agentic_fx.backtest.metrics import compute_metrics
from agentic_fx.backtest.replay import BarFeed, quote_from_bar
from agentic_fx.backtest.runner import run_replay
from agentic_fx.backtest.timeframes import load_resampled_frame
from agentic_fx.core import sizing
from agentic_fx.core.contracts import Bar, Quote
from agentic_fx.datafeed.price_provider import _SPECS
from agentic_fx.loops.summary import build_spread_section
from agentic_fx.store import backtest_runs, ohlcv
from tests.backtest.factories import SETTINGS, WED, _conn, _row_at
from tests.core.test_scheduler_fill_recheck import pending
from tests.core.test_scheduler_protection import M, T, World
from tests.core.test_scheduler_real_spread import exact_cap

MT5 = HistoryDataset("mt5", "1m")
RULE, SPEC = SETTINGS.risk.pair_rules["USDJPY"], _SPECS["USDJPY"]
# 評価区間より後の、推定の元になる足の始まり
LATER = WED + timedelta(days=7)


def _utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def _put(conn, start, spreads, *, source="mt5", symbol="USDJPY", interval="1m"):
    ohlcv.import_history_bars(conn, [
        (symbol, interval, (start + i * M).isoformat(), 148.5, 148.55, 148.45, 148.5, 1.0, s)
        for i, s in enumerate(spreads)], source=source)


def _estimate(conn, at, *, start=None, end=None):
    feed = BarFeed(conn, "USDJPY", dataset=MT5, start=start or at, end=end or at + M)
    bar = feed.bar_at(at)
    assert bar.spread is None and feed.spread_at(at) is None
    return bar.spread_estimate


# --- 推定値の作り方 ---

def test_hours_follow_new_york_time_across_the_clock_change(tmp_path):
    conn = _conn(tmp_path)
    _put(conn, _utc(2026, 1, 7, 21), [.02] * 60)     # 冬の NY 16 時
    _put(conn, _utc(2026, 1, 7, 22), [.06] * 60)     # 冬の NY 17 時
    _put(conn, _utc(2026, 7, 22, 20), [None])        # 夏の NY 16 時
    _put(conn, _utc(2026, 7, 22, 21), [None])        # 夏の NY 17 時
    assert _estimate(conn, _utc(2026, 7, 22, 20)) == pytest.approx(.02)
    assert _estimate(conn, _utc(2026, 7, 22, 21)) == pytest.approx(.06)


@pytest.mark.parametrize("count,want", [(11, (11 * .06 + 30 * .02) / 41), (12, .06)])
def test_an_hour_with_few_bars_uses_the_mean_of_the_whole_window(tmp_path, count, want):
    conn = _conn(tmp_path)
    _put(conn, WED, [.06] * count)                    # NY 8 時
    _put(conn, WED + timedelta(hours=1), [.02] * 30)
    at = WED + timedelta(days=1)
    _put(conn, at, [None])
    assert _estimate(conn, at) == pytest.approx(want)


def test_the_window_is_ninety_days_from_the_first_measured_bar(tmp_path):
    conn = _conn(tmp_path)
    _put(conn, WED, [None])
    first = WED + M
    _put(conn, first, [.02])
    _put(conn, first + timedelta(days=90) - M, [.04])
    _put(conn, first + timedelta(days=90), [1.0])
    assert _estimate(conn, WED) == pytest.approx(.03)


def test_the_estimate_does_not_depend_on_the_replayed_period(tmp_path):
    conn = _conn(tmp_path)
    _put(conn, WED, [None] * 3)
    _put(conn, LATER, [.04] * 3)
    narrow = _estimate(conn, WED, end=WED + M)
    wide = _estimate(conn, WED, end=LATER + 3 * M)
    assert narrow == wide == pytest.approx(.04)


def test_only_the_replayed_series_is_used(tmp_path):
    conn = _conn(tmp_path)
    _put(conn, WED, [None])
    _put(conn, LATER, [.04])
    _put(conn, LATER, [1.0], source="dukascopy")
    _put(conn, LATER, [1.0], symbol="EURUSD")
    _put(conn, LATER, [1.0], interval="5m")
    assert _estimate(conn, WED) == pytest.approx(.04)


def test_a_series_without_any_spread_stays_on_the_configured_value(tmp_path):
    conn = _conn(tmp_path)
    _put(conn, WED, [None] * 2)
    assert _estimate(conn, WED) is None


# --- 値の運び方と式 ---

def test_the_estimate_travels_apart_from_the_measured_fields(tmp_path):
    conn = _conn(tmp_path)
    _put(conn, WED, [None])
    _put(conn, LATER, [.04])
    bar = BarFeed(conn, "USDJPY", dataset=MT5, start=WED, end=WED + M).bar_at(WED)
    spread, source = sizing.bar_spread(bar, RULE, SPEC)
    quote = quote_from_bar(bar, spread, source="mt5")
    assert (spread, source) == (pytest.approx(.04), "estimated")
    assert bar.spread is None and quote.observed_spread is None
    assert quote.spread_estimate == bar.spread_estimate == pytest.approx(.04)
    assert quote.ask - quote.bid == pytest.approx(.04)
    assert sizing.effective_spread(quote, RULE, SPEC) == (spread, "estimated")
    assert sizing.bar_spread(bar, None, SPEC) == (spread, "estimated")


@pytest.mark.parametrize("measured,estimate,want", [
    (None, .004, (.01, "configured")), (None, .01 + 5e-9, (.01, "configured")),
    (None, .04, (.04, "estimated")), (.02, .04, (.02, "measured")),
    (.004, .04, (.01, "configured")), (None, None, (.01, "configured"))])
def test_measured_wins_and_the_configured_value_is_the_floor(measured, estimate, want):
    bar = Bar("USDJPY", "1m", WED, 1, 1, 1, 1, 0, spread=measured, spread_estimate=estimate)
    quote = Quote("USDJPY", 1, 1, WED, "mt5", measured, spread_estimate=estimate)
    assert sizing.bar_spread(bar, RULE, SPEC) == want
    assert sizing.effective_spread(quote, RULE, SPEC) == want


# --- 再生の費用 ---

def _open(direction, sl, tp, **extra):
    return {"action": "open", "pair": "USDJPY", "direction": direction,
            "entry_type": "market", "horizon": "day", "stop_loss": sl,
            "take_profit": tp, "reasoning": "bt", **extra}


SCENARIOS = {
    # 成行の約定価格と、期限の決済
    "market_long": (_open("long", 148.0, 149.8), {}),
    "short_deadline": (_open("short", 149.0, 147.0), {}),
    # ask だけが損切りに届く
    "short_stop": (_open("short", 148.62, 148.1), {70: (148.59, 148.45)}),
    # ask だけが利確に届かなくなる
    "short_target": (_open("short", 148.65, 148.1), {70: (148.55, 148.07)}),
    # 安値の ask が指値に届くかが spread で変わる
    "limit": (_open("long", 147.8, 149.0, entry_type="limit", limit_price=148.2,
                    expires_in="6h"), {70: (148.55, 148.17)}),
}


def _replay(tmp_path, name, *, measured, source_spread=None):
    intent, spikes = SCENARIOS[name]
    conn = _conn(tmp_path)
    end = WED + timedelta(hours=10)
    rows = []
    for i in range(10 * 60):
        high, low = spikes.get(i, (148.55, 148.45))
        rows.append(_row_at(WED + i * M, o=148.5, h=high, l=low, c=148.5, spread=measured))
    ohlcv.import_history_bars(conn, rows, source="mt5")
    if source_spread is not None:
        _put(conn, LATER, [source_spread] * 3)
    pending_intent = [intent]
    result = run_replay(SETTINGS, symbol="USDJPY", dataset=MT5, start=WED, end=end,
                        intent_source=lambda _: pending_intent.pop() if pending_intent else None,
                        eval_timeframe="1h", history_conn=conn)
    orders = [{k: o[k] for k in ("status", "quantity", "avg_fill_price", "filled_at",
                                 "close_price", "close_reason", "realized_pnl", "closed_at")}
              for o in result.orders]
    return orders, result, conn


@pytest.mark.parametrize("name", SCENARIOS)
def test_an_estimated_spread_fills_like_the_same_measured_spread(tmp_path, name):
    for sub in "abc":
        (tmp_path / sub).mkdir()
    estimated, result, _ = _replay(tmp_path / "a", name, measured=None, source_spread=.04)
    measured, _, _ = _replay(tmp_path / "b", name, measured=.04)
    configured, _, _ = _replay(tmp_path / "c", name, measured=None)
    assert estimated and estimated == measured
    assert estimated != configured
    metrics = compute_metrics(result)
    assert metrics["spread_fallback_bars"] == 600
    assert metrics["spread_observed_bars"] == metrics["spread_configured_bars"] == 0
    assert result.fallback_spread_used is True


def test_the_source_is_read_once_per_replay(tmp_path):
    conn = _conn(tmp_path)
    _put(conn, WED, [None] * 180)
    _put(conn, LATER, [.04] * 3)
    statements = []
    conn.set_trace_callback(statements.append)
    run_replay(SETTINGS, symbol="USDJPY", dataset=MT5, start=WED, end=WED + 180 * M,
               intent_source=lambda _: None, eval_timeframe="1h", history_conn=conn)
    assert len([s for s in statements if "spread IS NOT NULL" in s]) == 1


@pytest.mark.parametrize("estimate,filled", [(None, True), (.01, True), (.02, False)])
def test_the_limit_recheck_counts_the_estimate_in_the_total_risk(tmp_path, estimate, filled):
    w = World(tmp_path)
    exact_cap(w, .1)
    oid = pending(w, quantity=.1)
    w.add(T, 148.25, low=148.15)
    w.series[-1] = replace(w.series[-1], spread_estimate=estimate)
    w.tick(T + M)
    assert (w.row(oid)["status"] == "open") is filled
    if not filled:
        assert "total risk 4200 > cap 4100" in w.log()
        assert "estimated" not in w.log()


def test_an_estimated_recheck_that_stays_under_the_cap_fills(tmp_path):
    w = World(tmp_path)
    exact_cap(w, .1)
    oid = pending(w, quantity=.1)
    w.add(T, 148.1)                  # 指値より有利に約定し、損切りまでが縮む
    w.series[-1] = replace(w.series[-1], spread_estimate=.02)
    w.tick(T + M)
    assert w.row(oid)["status"] == "open"
    assert w.row(oid)["avg_fill_price"] < 148.2


# --- 費用の計算の外に出さない ---

def test_the_trade_prompt_does_not_show_an_estimate(tmp_path):
    quote = Quote("USDJPY", 148.48, 148.52, WED, "mt5", None, spread_estimate=.0437)
    text = build_spread_section(
        _conn(tmp_path), {"USDJPY": quote}, pair_rules=SETTINGS.risk.pair_rules,
        spec_fn=_SPECS.__getitem__, now=WED, grace=M)
    assert "spread 実測なし" in text
    assert "4.4" not in text and "0437" not in text


def test_signal_and_plugin_inputs_and_history_never_see_the_estimate(tmp_path):
    conn = _conn(tmp_path)
    _put(conn, WED, [None] * 180)
    _put(conn, LATER, [.04] * 3)
    before = [tuple(r) for r in conn.execute("SELECT * FROM ohlcv_history ORDER BY bar_time")]
    changes = conn.total_changes
    seen = []

    def intent_source(closed_bar):
        seen.append(closed_bar)
        frame = load_resampled_frame(conn, "USDJPY", "1h", source="mt5", base_interval="1m",
                                     until=closed_bar.ts + 60 * M, max_bars=10)
        assert len(frame) and frame["spread"].isna().all()
        assert "spread_estimate" not in frame.columns
        return None

    run_replay(SETTINGS, symbol="USDJPY", dataset=MT5, start=WED, end=WED + 181 * M,
               intent_source=intent_source, eval_timeframe="1h", history_conn=conn)
    assert seen
    assert all(b.spread is None and b.spread_estimate is None for b in seen)
    assert conn.total_changes == changes
    assert [tuple(r) for r in conn.execute(
        "SELECT * FROM ohlcv_history ORDER BY bar_time")] == before
    # 判断の prompt が読む表にも書かない
    assert conn.execute("SELECT COUNT(*) FROM ohlcv_cache").fetchone()[0] == 0


def test_the_improvement_reply_says_only_that_a_fallback_was_used(tmp_path, monkeypatch):
    conn = _conn(tmp_path)
    _put(conn, WED - timedelta(days=300), [None] * 3)
    _put(conn, WED - timedelta(days=200), [.0437] * 3)
    monkeypatch.setattr(holdout, "core_commit", lambda: "test")
    public = holdout.run_in_sample(
        SETTINGS, history_conn=conn, symbol="USDJPY", dataset=MT5,
        intent_source=lambda _: None, eval_timeframe="1h", plugin_ref="x",
        content_hash="x", kind="strategy", now=WED)
    seen = backtest_runs.in_sample_view(conn)[0]["metrics"]
    assert seen["fallback_spread_used"] is True
    assert not [key for key in seen if key.startswith("spread_")]
    for reply in (public, seen):
        text = json.dumps(reply)
        assert "estimat" not in text and "0437" not in text and "4.37" not in text
