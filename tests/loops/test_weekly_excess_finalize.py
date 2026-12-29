"""週の確定から報告・監理の表示・停止の依頼まで、上乗せを実際の経路で通す。"""
from __future__ import annotations

import dataclasses
import itertools
import json
import logging
import sqlite3
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pytest

from agentic_fx import weekly_review as wk
from agentic_fx import weekly_review_labels as labels
from agentic_fx import weekly_review_report as report
from agentic_fx import weekly_review_stops
from agentic_fx.backtest import excess
from agentic_fx.core import market_hours, review_weeks
from agentic_fx.core.weekly_review_tick import WeeklyReviewTick
from agentic_fx.ops import supervise_view
from agentic_fx.plugin import read_model_inputs
from agentic_fx.store import alert_state
from agentic_fx.store import weekly_review as store
from agentic_fx.store.db import connect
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

    def deploy(self, *, drop=(), payload=None, name="strat", at=None):
        meta = self.world.deploy(name, "strategy")
        extra = {"eval_source": "dukascopy", "base_interval": "15m", "eval_timeframe": "1h",
                 "metrics": {"USDJPY": {"trades": 40, "pf": 1.2, "avg_r": 0.1}},
                 **(payload or {})}
        for key in drop:
            extra.pop(key)
        approval = self.world.request(meta, status="approved", kind="strategy", extra=extra)
        self.world.journal(name, approval, new_target=f".versions/{name}/{meta.artifact_hash}",
                           at=at or END - 10 * WEEK)
        self.meta = meta
        self.approval_id = approval
        return meta

    def signals(self, bars, *, pnl=50.0, payload=None, timeframe="1h", pair="USDJPY",
                after=timedelta(minutes=5)):
        body = json.dumps({"action": "open", "direction": "long", "entry_type": "market",
                           "limit_price": None, "stop_loss": 149.0, "take_profit": 151.0,
                           **(payload or {})})
        for bar in bars:
            self.make.decide(at=bar + HOUR + after, pnl=pnl, payload=body,
                             content_hash=self.meta.content_hash, bar_ts=bar.isoformat(),
                             timeframe=timeframe, pair=pair)

    def read(self, conn):
        return read_model_inputs.collect_inputs(self.world.plugins, conn, raise_retryable=True)

    def finalize(self, settings=WEEK_SETTINGS, at=NOW, **kw):
        return wk.finalize_week(self.conn, self.conn, LABEL, END, now=at,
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
    assert seen["baseline_start"] == END - 10 * WEEK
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
    # 写しの保存と週の確定だけが書込みの範囲に入り、採点は外で動く
    assert events == ["enter", "exit", "measure", "enter", "exit"]


@pytest.mark.parametrize("last_start,reason", [
    (datetime(2027, 1, 29, 21, 55, tzinfo=UTC), None),
    (datetime(2027, 1, 29, 21, 50, tzinfo=UTC), "history_incomplete")])
def test_the_five_minute_history_has_to_reach_the_last_bar(env, last_start, reason):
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


# ---------------------------------------------------------------- 履歴の到達と同期待ち

FRIDAY_CUT = datetime(2027, 1, 29, 14, tzinfo=UTC)
NEXT_MONDAY = datetime(2027, 2, 1, 0, tzinfo=UTC)


def add_bars(conn, start, stop):
    rows, at = [], start
    while at < stop:
        if market_hours.is_market_open(at):
            rows.append(("USDJPY", "15m", at.isoformat(), 150.0, 150.0, 150.0, 150.0, 1.0,
                         "dukascopy", 0.0))
        at += BASE
    conn.executemany(
        "INSERT INTO ohlcv_history (symbol, interval, bar_time, open, high, low, close, "
        "volume, source, spread) VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()


def lagging(env, *, until=FRIDAY_CUT, pnl=50.0):
    env.deploy()
    bars = signal_bars()
    env.signals(bars, pnl=pnl)
    history(env.conn, spikes_after(bars), until=until)
    return bars


def test_a_bar_of_the_next_week_does_not_fill_the_gap_before_the_end(env):
    lagging(env)
    add_bars(env.conn, NEXT_MONDAY, NEXT_MONDAY + BASE)
    env.finalize()
    assert env.row()["excess_reason"] == "history_incomplete"


def test_a_history_behind_the_last_signal_is_incomplete_rather_than_unmatched(env):
    lagging(env, until=signal_bars()[-1])
    env.finalize()
    assert env.row()["excess_reason"] == "history_incomplete"


def test_the_week_waits_for_the_history_and_is_finalized_when_it_arrives(env, caplog):
    lagging(env)
    wait = wk.HistoryWait()
    with caplog.at_level(logging.INFO):
        for minutes in (0, 15, 30):
            with pytest.raises(review_weeks.FinalizePending):
                env.finalize(history_wait=wait, at=NOW + timedelta(minutes=minutes))
        assert store.get_week(env.conn, LABEL.isoformat()) is None
        add_bars(env.conn, FRIDAY_CUT, END)
        assert env.finalize(history_wait=wait, at=NOW + HOUR) == store.COMMITTED
    assert env.row()["excess_reason"] is None and env.row()["excess_value"] > 0.5
    waits = [r for r in caplog.records if "history" in r.getMessage()]
    assert [r.levelno for r in waits] == [logging.INFO, logging.INFO]


REOPEN = datetime(2027, 1, 31, 22, tzinfo=UTC)


@pytest.mark.parametrize("first,limit", [
    (END + HOUR, REOPEN + 6 * HOUR),                        # 閉場中は再開から数える
    (REOPEN + 9 * HOUR, REOPEN + 15 * HOUR)])               # 再開の後は最初に見た時刻から
def test_the_wait_ends_six_hours_after_the_market_can_deliver(env, first, limit):
    lagging(env)
    wait = wk.HistoryWait()
    for at in (first, limit - timedelta(seconds=1)):
        with pytest.raises(review_weeks.FinalizePending):
            env.finalize(history_wait=wait, at=at)
    assert env.finalize(history_wait=wait, at=limit) == store.COMMITTED
    assert env.row()["excess_reason"] == "history_incomplete"


def test_the_last_bars_that_arrive_only_after_the_reopening_are_used(env):
    """最後の足の組は、市場が開いてから確定して履歴に入る。"""
    lagging(env, until=END - 2 * BASE)
    wait = wk.HistoryWait()
    for at in (NOW, NOW + 7 * HOUR, REOPEN):
        with pytest.raises(review_weeks.FinalizePending):
            env.finalize(history_wait=wait, at=at)
    add_bars(env.conn, END - 2 * BASE, END)
    assert env.finalize(history_wait=wait, at=REOPEN + HOUR) == store.COMMITTED
    assert env.row()["excess_value"] > 0.5


def test_the_wait_skips_a_closed_holiday_after_the_week():
    """終わりの直後が休場日でも、次に開く時刻から数える。"""
    close = datetime(2026, 12, 24, 22, tzinfo=UTC)
    wait = wk.HistoryWait()
    reopened = datetime(2026, 12, 27, 22, tzinfo=UTC)
    assert wait.holds("w", now=close + HOUR, close_at=close)
    assert wait.holds("w", now=reopened + 5 * HOUR, close_at=close)
    assert not wait.holds("w", now=reopened + 6 * HOUR, close_at=close)


def test_a_strategy_that_cannot_pass_does_not_hold_the_week(env):
    lagging(env, pnl=-50.0)
    assert env.finalize(history_wait=wk.HistoryWait()) == store.COMMITTED
    assert env.row()["sign"] == "stop_candidate"


@pytest.mark.parametrize("extra,reason", [
    ({"take_profit": None}, "too_few_scored"),
    ({"entry_type": "limit", "limit_price": 150.0}, "limit_not_scorable")])
def test_signals_that_can_never_be_measured_do_not_hold_the_week(env, extra, reason):
    env.deploy()
    bars = signal_bars()
    env.signals(bars[:29])
    env.signals(bars[29:], payload=extra)
    history(env.conn, spikes_after(bars), until=FRIDAY_CUT)
    assert env.finalize(history_wait=wk.HistoryWait()) == store.COMMITTED
    assert env.row()["sign"] == "above_floor"
    assert env.row()["excess_reason"] == reason


def test_too_few_signals_is_said_without_the_history(env):
    env.deploy()
    bars = signal_bars(count=29)
    env.signals(bars)
    history(env.conn, spikes_after(bars), until=FRIDAY_CUT)
    assert env.finalize(history_wait=wk.HistoryWait()) == store.COMMITTED
    assert env.row()["excess_reason"] == "too_few_scored"


def test_the_wait_does_not_push_a_week_into_the_abort(env):
    lagging(env)
    edge = END + review_weeks.ABORT_AFTER - HOUR
    assert env.finalize(history_wait=wk.HistoryWait(), at=edge) == store.COMMITTED
    week = store.get_week(env.conn, LABEL.isoformat())
    assert week["status"] == "completed"
    assert env.row()["excess_reason"] == "history_incomplete"


def test_other_reasons_are_finalized_without_waiting(env):
    standard(env, payload={"eval_source": "mt5"})
    assert env.finalize(history_wait=wk.HistoryWait()) == store.COMMITTED


def test_a_direct_evaluation_does_not_wait(env):
    lagging(env)
    evaluation = wk.evaluate_week(env.conn, LABEL, END, evaluated_at=NOW,
                                  inputs=env.read(env.conn), settings=WEEK_SETTINGS)
    assert [row.excess_reason for row in evaluation.strategies] == ["history_incomplete"]


def test_the_tick_holds_the_week_without_spending_attempts_or_warning(env, tmp_path, caplog):
    lagging(env)
    wait = wk.HistoryWait()
    clock = [NOW]
    proposed = []

    def open_conn():
        return connect(tmp_path / "data" / "agentic.db")

    tick = WeeklyReviewTick(
        open_conn=open_conn, clock=lambda: clock[0], propose=proposed.append,
        finalize=lambda conn, label, close, now: wk.finalize_week(
            conn, conn, label, close, now=now, read_inputs=env.read, settings=WEEK_SETTINGS,
            history_wait=wait))
    key = alert_state.weekly_review_attempt_key(LABEL.isoformat(), NOW.date().isoformat())
    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            tick.run_once(clock[0])
            clock[0] += timedelta(minutes=15)
    assert store.get_week(env.conn, LABEL.isoformat()) is None
    assert json.loads(alert_state.get(env.conn, key))["count"] == 0
    assert len(proposed) == 5 and caplog.records == []
    add_bars(env.conn, FRIDAY_CUT, END)
    tick.run_once(clock[0])
    assert env.row()["excess_reason"] is None


def test_a_waiting_week_holds_back_the_newer_weeks(env, tmp_path):
    older = date(2027, 1, 22)
    alert_state.set(env.conn, alert_state.WEEKLY_REVIEW_START_KEY,
                    json.dumps({"week": older.isoformat()}), now=NOW)
    called = []

    def finalize(conn, label, close, now):
        called.append(label)
        raise review_weeks.FinalizePending(label.isoformat())

    WeeklyReviewTick(open_conn=lambda: connect(tmp_path / "data" / "agentic.db"),
                     finalize=finalize, clock=lambda: NOW).run_once(NOW)
    assert called == [older]


# ---------------------------------------------------------------- 世代の承認

OTHER = {"eval_source": "mt5", "metrics": {"USDJPY": {"trades": 7, "pf": 9.0, "avg_r": 9.0}}}


def later_approval(env, *, status, decided):
    """同じ版に対する、別の条件を持つ承認の記録。"""
    approval = env.world.request(env.meta, status=status, kind="strategy", extra={
        "base_interval": "15m", "eval_timeframe": "1h", **OTHER})
    env.conn.execute("UPDATE approval_requests SET decided_at=?, created_at=? WHERE id=?",
                     (None if decided is None else decided.isoformat(),
                      (decided or NOW).isoformat(), approval))
    env.conn.commit()
    return approval


def rolled_back(env, *, approval_id=None, at=END - 9 * WEEK):
    op = env.world.deploy_op("strat", op_kind="rollback_symlink",
                             target=env.meta.artifact_hash, at=at)
    env.conn.execute("UPDATE plugin_deploy_ops SET target_content_hash=?, approval_id=? "
                     "WHERE op_id=?", (env.meta.content_hash, approval_id, op))
    env.conn.commit()


def generation_metrics_kept(env):
    assert env.row()["excess_reason"] is None
    assert env.row()["approval"]["pairs"]["USDJPY"]["trades"] == 40
    assert "件数=7" not in env.report()


@pytest.mark.parametrize("status,decided", [("pending", None),
                                            ("rejected", END - 10 * WEEK),
                                            ("approved", END - 8 * WEEK),
                                            ("approved", END + 2 * HOUR)])
def test_a_rollback_uses_only_an_approval_decided_before_it(env, status, decided):
    standard(env)
    rolled_back(env)
    later_approval(env, status=status, decided=decided)
    env.finalize()
    generation_metrics_kept(env)


def test_the_approval_number_of_a_rollback_belongs_to_the_version_it_left(env):
    # 操作が持つ承認の番号は、戻す前に配備されていた版のもの
    standard(env)
    left = env.world.raw_request({
        "name": "strat", "kind": "strategy", "content_hash": "f" * 64,
        "artifact_hash": "f" * 64, "base_interval": "15m", "eval_timeframe": "1h", **OTHER},
        status="approved")
    rolled_back(env, approval_id=left)
    env.finalize()
    generation_metrics_kept(env)


def test_a_rollback_without_an_earlier_approval_has_no_conditions(env):
    standard(env)
    rolled_back(env)
    env.conn.execute("UPDATE approval_requests SET decided_at=?", (NOW.isoformat(),))
    env.conn.commit()
    env.finalize()
    assert env.row()["excess_reason"] == "approval_unreadable"
    assert env.row()["approval"] is None


def test_a_switch_reads_its_own_approval_not_a_later_one(env):
    standard(env)
    later_approval(env, status="pending", decided=None)
    env.finalize()
    generation_metrics_kept(env)


# ---------------------------------------------------------------- 基準の窓

def test_reading_an_earlier_signal_bar_does_not_widen_the_baseline(env, monkeypatch):
    bars = signal_bars()
    started = bars[0] + HOUR + timedelta(minutes=45)
    env.deploy(at=started)
    env.signals(bars[:1], after=timedelta(minutes=50))
    env.signals(bars[1:])
    history(env.conn, spikes_after(bars))
    baseline = []
    original = excess._ArrayFeed.score

    def score(self, proposals, **kw):
        baseline.extend(p.decided_at for p in proposals)
        return original(self, proposals, **kw)
    monkeypatch.setattr(excess._ArrayFeed, "score", score)
    env.finalize()
    row = env.row()
    assert row["excess_reason"] is None and row["excess_count"] == 32
    # 窓の中に全体が収まる最初の戦略の足の終わり
    assert min(baseline) == bars[0] + 3 * HOUR


def test_the_week_records_the_history_it_measured(env):
    standard(env)
    env.finalize()
    week = env.conn.execute(
        "SELECT snapshot_id, inputs_json FROM review_weeks").fetchone()
    assert week["snapshot_id"] == env.conn.execute(
        "SELECT MAX(id) FROM history_snapshots").fetchone()[0] is not None
    assert json.loads(week["inputs_json"])["settings"]["account_currency"]
    from agentic_fx.store import weekly_review as store
    assert "inputs_json" not in store.latest_week(env.conn)


def test_a_failed_copy_leaves_only_the_excess_unavailable(env, monkeypatch):
    from agentic_fx.backtest import eval_input
    from agentic_fx.store.history_snapshot import HistorySnapshotError

    def fail(*_a, **_kw):
        raise HistorySnapshotError("no space")

    monkeypatch.setattr(eval_input, "capture", fail)
    standard(env)
    env.finalize()
    row = env.conn.execute(
        "SELECT excess_reason FROM strategy_review_weekly").fetchone()
    assert row["excess_reason"] == "measure_failed"
    assert env.conn.execute("SELECT snapshot_id FROM review_weeks").fetchone()[0] is None


def test_a_busy_lease_leaves_the_week_for_the_next_run(env, monkeypatch):
    from agentic_fx.backtest import eval_input
    from agentic_fx.core import review_weeks
    from agentic_fx.store.history_lease import HistoryLeaseBusy

    def fail(*_a, **_kw):
        raise HistoryLeaseBusy("held")

    monkeypatch.setattr(eval_input, "capture", fail)
    standard(env)
    with pytest.raises(review_weeks.FinalizePending):
        env.finalize()
    assert env.conn.execute("SELECT COUNT(*) FROM review_weeks").fetchone()[0] == 0


def test_a_waiting_week_does_not_copy_the_history(env):
    lagging(env)
    with pytest.raises(review_weeks.FinalizePending):
        env.finalize(history_wait=wk.HistoryWait())
    assert env.conn.execute("SELECT COUNT(*) FROM history_snapshots").fetchone()[0] == 0


def test_a_list_that_cannot_be_copied_leaves_only_the_excess_unavailable(
        env, tmp_path, monkeypatch):
    from agentic_fx.backtest import history_evidence

    broken = tmp_path / "list.yaml"
    broken.mkdir()
    monkeypatch.setattr(history_evidence, "no_bars_path", lambda *_a: broken)
    standard(env)
    env.finalize()
    assert env.row()["excess_reason"] == "measure_failed"


def test_a_deferred_copy_leaves_the_week_for_the_next_run(env):
    from contextlib import contextmanager

    from agentic_fx.core.writer_admission import WriteDeferred

    entered = []

    @contextmanager
    def scope():
        entered.append(1)
        if len(entered) == 1:
            raise WriteDeferred()
        yield

    standard(env)
    with pytest.raises(WriteDeferred):
        env.finalize(write_scope=scope)
    assert env.conn.execute("SELECT COUNT(*) FROM review_weeks").fetchone()[0] == 0
    assert env.finalize(write_scope=scope) == store.COMMITTED
    assert env.row()["excess_reason"] is None
