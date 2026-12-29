"""週の確定から報告・監理の表示・停止の依頼まで、上乗せを実際の経路で通す。"""
from __future__ import annotations

import dataclasses
import itertools
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pytest

from agentic_fx import weekly_review as wk
from agentic_fx import weekly_review_labels as labels
from agentic_fx import weekly_review_report as report
from agentic_fx import weekly_review_stops
from agentic_fx.backtest import excess
from agentic_fx.core import market_hours
from agentic_fx.ops import supervise_view
from agentic_fx.plugin import read_model_inputs
from agentic_fx.store import weekly_review as store
from tests.backtest.factories import SETTINGS
from tests.plugin.read_model_world import World
from tests.store.forward_world import Maker, open_db

UTC = timezone.utc
LABEL = date(2027, 1, 29)
END = datetime(2027, 1, 29, 22, tzinfo=UTC)
NOW = datetime(2027, 1, 31, 1, tzinfo=UTC)
WEEK = timedelta(weeks=1)
BASE = timedelta(minutes=15)
HOUR = timedelta(hours=1)
NOTICE = "30 件ほどの合格は偶然でも起こる。強みの証明ではない"

WEEK_SETTINGS = SETTINGS.model_copy(update={
    "backtest": SETTINGS.backtest.model_copy(update={"base_interval": "15m"})})


def signal_bars(count=32, hour=0):
    """窓の終わりより前の平日を新しい順に並べた、signal の足の開始時刻。"""
    day, out = datetime(2027, 1, 28, hour, tzinfo=UTC), []
    while len(out) < count:
        # 休場日 (年末年始) には足が無い
        if day.weekday() < 5 and market_hours.is_market_open(day):
            out.append(day)
        day -= timedelta(days=1)
    return sorted(out)


def history(conn, spikes=(), *, until=END, skip=(), at_stop=(), source="dukascopy",
            step=BASE, interval="15m"):
    """横ばいの 15 分足。`spikes` の足だけ利確の価格まで上に振れる。"""
    rows, at = [], END - 11 * WEEK
    spikes, skip, at_stop = set(spikes), set(skip), set(at_stop)
    while at < until:
        if market_hours.is_market_open(at) and at not in skip:
            high = 151.5 if at in spikes else 150.0
            # ask (中値 + spread の半分) が損切りの価格になる足
            price, spread = (148.75, 0.5) if at in at_stop else (150.0, 0.0)
            rows.append(("USDJPY", interval, at.isoformat(), price, max(high, price), price, price,
                         1.0, source, spread))
        at += step
    conn.executemany(
        "INSERT INTO ohlcv_history (symbol, interval, bar_time, open, high, low, close, "
        "volume, source, spread) VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()


class Env:
    def __init__(self, tmp_path):
        self.conn = open_db(tmp_path / "data" / "agentic.db")
        self.world = World(tmp_path, self.conn)
        self.make = Maker(self.conn)

    def deploy(self, *, drop=(), payload=None, name="strat"):
        meta = self.world.deploy(name, "strategy")
        extra = {"eval_source": "dukascopy", "base_interval": "15m", "eval_timeframe": "1h",
                 "metrics": {"USDJPY": {"trades": 40, "pf": 1.2, "avg_r": 0.1}},
                 **(payload or {})}
        for key in drop:
            extra.pop(key)
        approval = self.world.request(meta, status="approved", kind="strategy", extra=extra)
        self.world.journal(name, approval, new_target=f".versions/{name}/{meta.artifact_hash}",
                           at=END - 10 * WEEK)
        self.meta = meta
        return meta

    def signals(self, bars, *, pnl=50.0, payload=None, timeframe="1h", pair="USDJPY"):
        body = json.dumps({"action": "open", "direction": "long", "entry_type": "market",
                           "limit_price": None, "stop_loss": 149.0, "take_profit": 151.0,
                           **(payload or {})})
        for bar in bars:
            self.make.decide(at=bar + HOUR + timedelta(minutes=5), pnl=pnl, payload=body,
                             content_hash=self.meta.content_hash, bar_ts=bar.isoformat(),
                             timeframe=timeframe, pair=pair)

    def read(self, conn):
        return read_model_inputs.collect_inputs(self.world.plugins, conn, raise_retryable=True)

    def finalize(self, settings=WEEK_SETTINGS, **kw):
        return wk.finalize_week(self.conn, self.conn, LABEL, END, now=NOW,
                                read_inputs=self.read, settings=settings, **kw)

    def row(self):
        [row] = store.strategies_of(self.conn, LABEL.isoformat())
        return row

    def report(self):
        return report.render_report(self.conn, LABEL.isoformat())

    def view(self):
        result = supervise_view.strategies(self.conn, lambda: None,
                                           plugins_root=self.world.plugins, now=NOW)
        [item] = result["strategies"]
        return item["weekly"]

    def stops(self):
        return weekly_review_stops.propose_stops(
            self.conn, plugins_root=self.world.plugins, read_inputs=self.read,
            clock=lambda: NOW)


@pytest.fixture
def env(tmp_path):
    made = Env(tmp_path)
    yield made
    made.conn.close()


def spikes_after(bars):
    # 判断時刻 (足の終わり) の次の base 足で利確に届く
    return [bar + HOUR + BASE for bar in bars]


def standard(env, *, spikes=True, pnl=50.0, **deploy):
    env.deploy(**deploy)
    bars = signal_bars()
    env.signals(bars, pnl=pnl)
    history(env.conn, spikes_after(bars) if spikes else ())
    return bars


def test_a_week_with_excess_passes_and_shows_it_everywhere(env):
    standard(env)
    assert env.finalize() == store.COMMITTED
    row = env.row()
    assert row["rule_version"] == 3 and row["sign"] == "above_floor" and row["reasons"] == []
    assert row["excess_reason"] is None and row["excess_count"] == 32
    assert row["excess_value"] > 0.5
    assert row["excess_low"] <= row["excess_value"] <= row["excess_high"]
    assert labels.presentation(row)[0] == "passed"
    text = env.report()
    assert f"上乗せ {row['excess_value']:+.2f}R (90%: " in text and "32 件" in text
    assert NOTICE in text and "機械採点上は床超え" in text
    view = env.view()
    assert view["label"] == "passed" and view["excess_notice"] == NOTICE
    assert view["excess_text"] == labels.excess_text(row)
    assert env.stops() == []


def test_a_positive_average_without_excess_stays_observing(env):
    standard(env, spikes=False)
    env.finalize()
    row = env.row()
    assert row["sign"] == "above_floor" and row["excess_value"] == pytest.approx(0.0)
    assert labels.presentation(row)[0] == "observing"
    assert "上乗せが +0.05 以下" in env.report() and "強みは未証明" in env.report()
    assert NOTICE not in env.report()
    view = env.view()
    assert view["label"] == "observing" and view["excess_notice"] is None
    assert env.stops() == []


@pytest.mark.parametrize("spikes", [True, False])
def test_a_losing_strategy_is_proposed_for_stop_whatever_the_excess(env, spikes):
    standard(env, spikes=spikes, pnl=-50.0)
    env.finalize()
    row = env.row()
    assert row["sign"] == "stop_candidate" and row["excess_value"] is not None
    assert env.view()["label"] == "stop_candidate"
    assert len(env.stops()) == 1


def test_a_losing_strategy_is_proposed_for_stop_when_excess_cannot_be_computed(env):
    standard(env, pnl=-50.0, drop=("eval_source",))
    env.finalize()
    assert env.row()["excess_reason"] == "approval_unreadable"
    assert len(env.stops()) == 1


@pytest.mark.parametrize("value,label", [(0.0499, "observing"), (0.05, "observing"),
                                         (0.0501, "passed")])
def test_the_excess_line_through_the_finalized_week(env, monkeypatch, value, label):
    standard(env)
    monkeypatch.setattr(excess, "measure_excess", lambda *a, **k: {
        "value": np.float64(value), "interval": [np.float64(-0.1), np.float64(0.2)],
        "scored": np.int64(32), "reason": None})
    env.finalize()
    row = env.row()
    assert (row["excess_value"], row["excess_low"], row["excess_high"], row["excess_count"]) == (
        value, -0.1, 0.2, 32)
    assert env.view()["label"] == label
    assert env.stops() == []


def test_an_interval_that_cannot_be_drawn_is_stored_as_null(env, monkeypatch):
    standard(env)
    monkeypatch.setattr(excess, "measure_excess", lambda *a, **k: {
        "value": 0.3, "interval": None, "scored": 32, "reason": None})
    env.finalize()
    assert env.row()["excess_low"] is None and env.row()["excess_high"] is None
    assert "90%: 出せない" in env.report() and "強みは未証明" in env.report()


def test_the_proposals_are_built_from_the_scored_signals(env, monkeypatch):
    bars = standard(env)
    seen = {}

    def spy(proposals, **kwargs):
        seen.update(kwargs, proposals=proposals)
        return {"value": 0.3, "interval": None, "scored": len(proposals), "reason": None}
    monkeypatch.setattr(excess, "measure_excess", spy)
    env.finalize()
    assert [p.decided_at for p in seen["proposals"]] == [bar + HOUR for bar in bars]
    first = seen["proposals"][0]
    assert (first.pair, first.direction, first.entry_type, first.stop_loss, first.take_profit,
            first.signal_close) == ("USDJPY", "long", "market", 149.0, 151.0, 150.0)
    assert seen["pairs"] == ["USDJPY"] and seen["eval_timeframe"] == "1h"
    assert seen["end"] == END and seen["start"] == END - 10 * WEEK
    assert seen["content_hash"] == env.meta.content_hash
    assert env.row()["n"] == 32


# ---------------------------------------------------------------- 計算できない理由

PAYLOAD_SHAPES = [
    {"pairs": ["USDJPY"], "metrics": None},
    {"metrics": {"USDJPY": {"trades": 1}}},
    {"metrics": None, "in_sample": {"USDJPY": {"trades": 1}}},
]


@pytest.mark.parametrize("shape", PAYLOAD_SHAPES)
def test_every_approval_route_names_its_pairs(env, shape):
    standard(env, payload=shape)
    env.finalize()
    assert env.row()["excess_reason"] is None


def _approval_missing_key(env):
    standard(env, drop=("eval_timeframe",))
    return WEEK_SETTINGS


def _approval_without_pairs(env):
    standard(env, drop=("metrics",))
    return WEEK_SETTINGS


def _unconfigured(env):
    standard(env)
    return WEEK_SETTINGS.model_copy(update={"backtest": WEEK_SETTINGS.backtest.model_copy(
        update={"eval_source": "none"})})


def _source(env):
    standard(env, payload={"eval_source": "mt5"})
    return WEEK_SETTINGS


def _base(env):
    standard(env, payload={"base_interval": "5m"})
    return WEEK_SETTINGS


def _timeframe(env):
    standard(env, payload={"eval_timeframe": "4h"})
    return WEEK_SETTINGS


def _pair(env):
    standard(env, payload={"metrics": {"EURUSD": {"trades": 1}}})
    return WEEK_SETTINGS


def _pair_not_configured(env):
    standard(env)
    return WEEK_SETTINGS.model_copy(update={"pairs": ["EURUSD"]})


def _signals(env, *, payload=None, bars=None, history_kw=None, **kw):
    env.deploy(**kw)
    bars = bars or signal_bars()
    env.signals(bars, payload=payload)
    history(env.conn, spikes_after(bars), **(history_kw or {}))
    return WEEK_SETTINGS


def _unreadable(env):
    return _signals(env, payload={"take_profit": "x"})


def _bar_missing(env):
    bar = signal_bars()[3]
    return _signals(env, history_kw={"skip": [bar + n * BASE for n in range(4)]})


def _short_history(env):
    return _signals(env, history_kw={"until": END - BASE})


def _daily(env):
    env.deploy(payload={"eval_timeframe": "24h"})
    bars = signal_bars()
    env.signals(bars, timeframe="1d")
    history(env.conn)
    return WEEK_SETTINGS


def _limit(env):
    return _signals(env, payload={"entry_type": "limit", "limit_price": 150.0})


def _few(env):
    return _signals(env, bars=signal_bars(29))


def _unscorable(env):
    # 2 件だけ入りの価格を損切りと同じにして、R の分母を 0 にする
    bars = signal_bars()
    return _signals(env, history_kw={"at_stop": [bar + HOUR for bar in bars[:2]]})


def _raises(env, monkeypatch, result):
    standard(env)

    def measure(*args, **kwargs):
        if isinstance(result, BaseException):
            raise result
        return result
    monkeypatch.setattr(excess, "measure_excess", measure)
    return WEEK_SETTINGS


CASES = {
    "history_unconfigured": _unconfigured,
    "approval_unreadable": _approval_missing_key,
    "source_changed": _source,
    "base_interval_changed": _base,
    "timeframe_changed": _timeframe,
    "pair_changed": _pair,
    "signal_unreadable": _unreadable,
    "signal_bar_missing": _bar_missing,
    "history_incomplete": _short_history,
    "timeframe_unsupported": _daily,
    "limit_not_scorable": _limit,
    "too_few_scored": _few,
    "too_many_unscorable": _unscorable,
}
RAISED = {
    "timeout": {"value": None, "interval": None, "scored": 0, "reason": "timeout"},
    "measure_failed": ValueError("boom /secret/path"),
}


def _expect_unavailable(env, reason):
    row = env.row()
    assert row["excess_reason"] == reason
    assert (row["excess_value"], row["excess_low"], row["excess_high"]) == (None, None, None)
    assert store.get_week(env.conn, LABEL.isoformat())["status"] == "completed"
    word = labels.weekly_excess.REASONS[reason]
    assert word in env.report() and word in env.view()["excess_text"]
    assert labels.presentation(row)[0] != "passed" and env.view()["label"] != "passed"
    assert env.stops() == []
    if row["sign"] == "above_floor" and not row["reasons"]:
        assert env.view()["label_text"] == f"観測中 (上乗せを計算できない: {word})"


@pytest.mark.parametrize("reason", sorted(CASES))
def test_each_reason_reaches_the_row_the_report_and_the_view(env, reason):
    env.finalize(CASES[reason](env))
    _expect_unavailable(env, reason)


@pytest.mark.parametrize("reason", sorted(RAISED))
def test_a_failure_of_the_measure_does_not_stop_the_week(env, monkeypatch, reason):
    env.finalize(_raises(env, monkeypatch, RAISED[reason]))
    _expect_unavailable(env, reason)
    assert "/secret/path" not in env.report()


@pytest.mark.parametrize("make,reason", [(_approval_without_pairs, "approval_unreadable"),
                                         (_pair_not_configured, "pair_changed")])
def test_the_other_ways_to_lose_the_pair(env, make, reason):
    env.finalize(make(env))
    assert env.row()["excess_reason"] == reason


def test_the_reason_list_is_all_covered():
    from agentic_fx import weekly_excess
    assert set(weekly_excess.REASONS) == set(CASES) | set(RAISED)


def test_an_unknown_reason_of_the_measure_is_not_stored(env, monkeypatch):
    env.finalize(_raises(env, monkeypatch, {
        "value": None, "interval": None, "scored": 0, "reason": "something new"}))
    assert env.row()["excess_reason"] == "measure_failed"


def test_a_value_that_is_not_finite_is_not_a_pass(env, monkeypatch):
    env.finalize(_raises(env, monkeypatch, {
        "value": float("nan"), "interval": None, "scored": 32, "reason": None}))
    assert env.row()["excess_reason"] == "measure_failed"


def test_a_locked_database_retries_the_week_instead_of_recording_a_reason(env, monkeypatch):
    settings = _raises(env, monkeypatch, sqlite3.OperationalError("database is locked"))
    with pytest.raises(sqlite3.OperationalError):
        env.finalize(settings)
    assert store.get_week(env.conn, LABEL.isoformat()) is None


def test_the_history_is_measured_outside_the_write_scope(env, monkeypatch):
    standard(env)
    events = []

    class Scope:
        def __enter__(self):
            events.append("enter")

        def __exit__(self, *args):
            events.append("exit")

    original = excess.measure_excess
    monkeypatch.setattr(excess, "measure_excess", lambda *a, **k: (
        events.append("measure"), original(*a, **k))[1])
    env.finalize(write_scope=Scope)
    assert events == ["measure", "enter", "exit"]


@pytest.mark.parametrize("last_start,reason", [
    (datetime(2027, 1, 29, 21, 55, tzinfo=UTC), None),
    (datetime(2027, 1, 29, 21, 50, tzinfo=UTC), "history_incomplete")])
def test_the_five_minute_history_has_to_reach_the_day_close(env, last_start, reason):
    five = timedelta(minutes=5)
    env.deploy(payload={"base_interval": "5m"})
    bars = signal_bars()
    env.signals(bars)
    history(env.conn, [bar + HOUR + five for bar in bars], until=last_start + five,
            step=five, interval="5m")
    env.finalize(SETTINGS.model_copy(update={"backtest": SETTINGS.backtest.model_copy(
        update={"base_interval": "5m"})}))
    assert env.row()["excess_reason"] == reason


def test_excess_alone_does_not_pass_an_average_near_zero(env):
    standard(env, pnl=3.0)
    env.finalize()
    row = env.row()
    assert row["sign"] == "near_zero" and row["excess_value"] > 0.5
    assert env.view()["label"] == "observing" and NOTICE not in env.report()
    assert env.stops() == []


# ---------------------------------------------------------------- 停止候補は変わらない

def _old_stop(n, days, avg) -> bool:
    return n >= 30 and days >= 28 and avg is not None and avg < -0.05


def _summary(n, days, avg):
    return {"state": "ok", "first_decided_at": (END - timedelta(days=days)).isoformat(),
            "recent_decisions": 1,
            "generation": {"started_at": (END - 20 * WEEK).isoformat()},
            "series": {"all": {"n": n, "avg_r": avg}}, "holes": {}}


def test_the_stop_candidates_are_the_same_as_under_the_second_rule():
    table = list(itertools.product([29, 30, 60], [27, 28, 60],
                                   [None, -1.0, -0.0501, -0.05, 0.0, 0.05, 0.0501, 1.0]))
    for n, days, avg in table:
        sign = wk.judge(_summary(n, days, avg), end=END).sign
        assert (sign == "stop_candidate") == _old_stop(n, days, avg), (n, days, avg)
    signs = ["indeterminate", "insufficient", "stop_candidate", "near_zero", "above_floor"]
    for state, sign, reasons, value in itertools.product(
            ["ok", "failed", "undetermined"], signs, [[], ["no_recent_decisions"]],
            [None, -1.0, 0.05, 1.0]):
        row = {"state": state, "sign": sign, "reasons": reasons, "excess_value": value}
        old = labels.presentation({**row, "rule_version": 2})
        new = labels.presentation({**row, "rule_version": 3})
        assert (new[0] == "stop_candidate") == (old[0] == "stop_candidate"), row
        assert new[1] == old[1]
        if state != "ok" or sign != "above_floor" or reasons or value == 1.0:
            assert new == old, row


def test_a_week_of_the_second_rule_is_still_read_as_before(env, monkeypatch):
    standard(env)
    with monkeypatch.context() as patch:
        patch.setattr(store, "RULE_VERSION", 2)
        patch.setattr(wk.weekly_excess, "measure", lambda *a, **k: {})
        env.finalize()
    row = env.row()
    assert row["rule_version"] == 2 and row["excess_value"] is None
    assert labels.presentation(row)[0] == "passed"
    assert "前の規則の判定" in env.report() and "上乗せ: 未計測" in env.report()
    view = env.view()
    assert (view["label"], view["rule_note"], view["excess_text"]) == (
        "passed", "前の規則の判定", "上乗せ: 未計測")
