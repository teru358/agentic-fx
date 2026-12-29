"""戦略ゲートの向きの検査と上乗せの判定。再生は偽装し、包んだ intent source を
実際に呼んで提案を出す。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentic_fx.backtest import excess as excess_module
from agentic_fx.plugin import approval, strategy_gate
from agentic_fx.plugin.loader import PluginMeta
from agentic_fx.plugin.resolve import ResolvedIndicatorSet
from tests.plugin.conftest import NOW, SETTINGS

_START = datetime(2025, 1, 1, tzinfo=timezone.utc)
_SETTINGS = SETTINGS.model_copy(deep=True)
_SETTINGS.backtest.eval_source = "dukascopy"
_GOOD = {"trades": 40, "pf": 1.5, "win_rate": 0.5, "avg_r": 0.2,
         "max_drawdown": 0.01, "total_pnl": 10.0, "evaluable": True,
         "fallback_spread_used": False}
_BAD = {**_GOOD, "pf": 0.5}


def _proposal(direction="long", entry_type="market"):
    return {"direction": direction, "entry_type": entry_type}


@pytest.mark.parametrize("declared, proposals, expected", [
    (None, [], [("directions_required", None)]),
    (("long",), [_proposal()] * 10, []),
    (("long",), [_proposal()] * 9, [("direction_missing", "long")]),
    (("long",), [_proposal()] * 10 + [_proposal("short")],
     [("direction_undeclared", "short")]),
    (("long", "short"), [_proposal()] * 10, [("direction_missing", "short")]),
    (("long",), [_proposal()] * 10 + [_proposal(entry_type="limit")],
     [("limit_not_scorable", None)]),
])
def test_check_directions(declared, proposals, expected):
    result = strategy_gate.check_directions(proposals, declared)
    assert [(f["reason"], f["direction"]) for f in result["findings"]] == expected


def test_check_directions_can_waive_declaration_and_count():
    assert strategy_gate.check_directions(
        [], None, require_declared=False)["findings"] == []
    assert strategy_gate.check_directions(
        [], ("long",), count_missing=False)["findings"] == []


def _bar(i=0, close=150.0):
    return SimpleNamespace(ts=_START + timedelta(hours=i), interval="1h",
                           close=close)


def test_recorder_keeps_open_proposals_and_delegates_other_attributes():
    replies = iter([
        None,
        {"action": "open", "direction": "short", "entry_type": "market",
         "stop_loss": 151.0, "take_profit": 148.0}])
    closed = []

    class _Inner:
        cpu_sec = 1.5
        skip_counts = {"missing": 1}

        def __call__(self, bar):
            return next(replies)

        def close(self):
            closed.append(True)

    sink = []
    recorder = strategy_gate.ProposalRecorder(_Inner(), pair="USDJPY", sink=sink)
    assert recorder(_bar()) is None
    assert recorder(_bar(1, close=149.5))["direction"] == "short"
    recorder.close()
    assert sink == [{
        "pair": "USDJPY", "decided_at": _START + timedelta(hours=2),
        "direction": "short", "entry_type": "market", "stop_loss": 151.0,
        "take_profit": 148.0, "signal_close": 149.5}]
    assert (recorder.cpu_sec, recorder.skip_counts, closed) == (
        1.5, {"missing": 1}, [True])


class _Source:
    cpu_sec = None

    def __init__(self, direction, entry_type):
        self._direction, self._entry_type = direction, entry_type

    def __call__(self, bar):
        return {"action": "open", "direction": self._direction,
                "entry_type": self._entry_type, "stop_loss": 149.0,
                "take_profit": 152.0}

    def close(self):
        pass


class _World:
    def __init__(self, monkeypatch, *, value=0.1, error=None,
                 in_sample=_GOOD, holdout=_GOOD, entry_type="market"):
        self.holdout_calls = 0
        self.measured = []

        def run_in_sample(settings, *, intent_source, record_fn, **kw):
            for i in range(12):
                intent_source(_bar(i))
            return dict(in_sample)

        def run_holdout(settings, *, intent_source, record_fn, **kw):
            self.holdout_calls += 1
            intent_source(_bar(100))
            return dict(holdout)

        def measure(proposals, *, history_conn, settings, dataset, pairs,
                    eval_timeframe, start, end, content_hash, replay_restarts,
                    pair_starts, clock=None):
            assert pair_starts == {pair: _START for pair in pairs}
            self.measured.append(SimpleNamespace(
                proposals=list(proposals), pairs=pairs, start=start, end=end,
                replay_restarts=replay_restarts, eval_timeframe=eval_timeframe, content_hash=content_hash))
            if error is not None:
                raise error
            return {"rules": 1, "value": value, "reason": None}

        monkeypatch.setattr(strategy_gate.holdout, "run_in_sample", run_in_sample)
        monkeypatch.setattr(strategy_gate.holdout, "run_holdout_gate", run_holdout)
        monkeypatch.setattr(strategy_gate.holdout, "_oldest_bar_start",
                            lambda *a: _START)
        monkeypatch.setattr(strategy_gate.holdout, "require_reference_history",
                            lambda *a: None)
        monkeypatch.setattr(
            strategy_gate.strategy_adapter, "build_intent_source",
            lambda meta, **kw: _Source("long", entry_type))
        monkeypatch.setattr(excess_module, "measure_excess", measure)


def _meta(tmp_path, directions=("long",)):
    return PluginMeta(name="myst", kind="strategy", path=tmp_path, params={},
                      timeframe="1h", pairs=("USDJPY",), max_bars=100,
                      content_hash="h1", directions=directions)


def _gate(conn, tmp_path, *, directions=("long",), **kw):
    return strategy_gate.evaluate_strategy_adoption_gate(
        conn, meta=_meta(tmp_path, directions), settings=_SETTINGS, now=NOW,
        resolved=ResolvedIndicatorSet.empty(tmp_path), record_fn=lambda row: None,
        **kw)


@pytest.mark.parametrize("directions, entry_type, reason, side", [
    (None, "market", "directions_required", ""),
    (("short",), "market", "direction_undeclared", "long"),
    (("long", "short"), "market", "direction_missing", "short"),
    (("long",), "limit", "limit_not_scorable", ""),
])
def test_direction_failure_is_decided_before_holdout(
        conn, tmp_path, monkeypatch, directions, entry_type, reason, side):
    world = _World(monkeypatch, entry_type=entry_type, in_sample=_BAD)
    verdict = _gate(conn, tmp_path, directions=directions, excess_mode="enforce")
    assert (verdict.direction_reason, verdict.direction_side) == (reason, side)
    assert verdict.floor_reason == ""
    assert world.holdout_calls == 0
    assert world.measured == []


def test_missing_declaration_is_waived_when_not_required(
        conn, tmp_path, monkeypatch):
    world = _World(monkeypatch)
    verdict = _gate(conn, tmp_path, directions=None, excess_mode="enforce",
                    require_directions=False)
    assert verdict.direction_reason == ""
    assert world.holdout_calls == 1


@pytest.mark.parametrize("value, reason", [
    (0.01, ""), (0.0, "excess_not_positive"), (-0.2, "excess_not_positive")])
def test_excess_is_judged_on_proposals_from_both_periods(
        conn, tmp_path, monkeypatch, value, reason):
    world = _World(monkeypatch, value=value)
    verdict = _gate(conn, tmp_path, excess_mode="enforce")
    assert verdict.excess_reason == reason
    assert verdict.excess["value"] == value
    (call,) = world.measured
    assert len(call.proposals) == 13
    assert isinstance(call.proposals[0], excess_module.Proposal)
    assert call.start == _START
    assert call.end == NOW
    assert call.replay_restarts == [strategy_gate.holdout.in_sample_until(
        NOW, _SETTINGS.backtest.holdout_months)]
    assert (call.pairs, call.eval_timeframe, call.content_hash) == (
        ["USDJPY"], "1h", "h1")


def test_uncomputable_excess_keeps_the_measure_reason(
        conn, tmp_path, monkeypatch):
    _World(monkeypatch)
    monkeypatch.setattr(
        excess_module, "measure_excess",
        lambda *a, **kw: {"rules": 1, "value": None, "reason": "too_few_scored"})
    assert _gate(conn, tmp_path, excess_mode="enforce").excess_reason == (
        "too_few_scored")


def test_excess_is_not_measured_when_the_floor_already_fails(
        conn, tmp_path, monkeypatch):
    world = _World(monkeypatch, holdout=_BAD)
    verdict = _gate(conn, tmp_path, excess_mode="enforce")
    assert verdict.floor_reason == "unprofitable"
    assert (verdict.excess, verdict.excess_reason, world.measured) == (
        None, "", [])


@pytest.mark.parametrize("excess_mode, reason", [
    ("enforce", "measure_failed"), ("warn", "")])
def test_excess_error_is_folded_into_the_result(
        conn, tmp_path, monkeypatch, excess_mode, reason):
    _World(monkeypatch, error=RuntimeError("boom"))
    verdict = _gate(conn, tmp_path, excess_mode=excess_mode)
    assert verdict.excess == {"rules": 1, "value": None,
                              "reason": "measure_failed",
                              "error": "RuntimeError"}
    assert verdict.excess_reason == reason


def test_default_mode_only_reports_and_measures_even_when_the_floor_warns(
        conn, tmp_path, monkeypatch):
    world = _World(monkeypatch, value=-1.0, in_sample=_BAD)
    verdict = _gate(conn, tmp_path, directions=None, floor_mode="warn")
    assert (verdict.direction_reason, verdict.excess_reason) == ("", "")
    assert verdict.directions["findings"][0]["reason"] == "directions_required"
    assert verdict.excess["value"] == -1.0
    assert world.holdout_calls == 1


def test_human_submit_keeps_going_and_carries_the_results(
        conn, tmp_path, monkeypatch):
    """submit は床を enforce にするが、向きと上乗せは警告だけ。"""
    _World(monkeypatch, value=-1.0)
    empty = ResolvedIndicatorSet.empty(tmp_path)
    monkeypatch.setattr(approval, "resolve_indicator_deps",
                        lambda *a, **kw: empty)
    outcome = approval.run_kind_gate(
        conn, _meta(tmp_path, directions=None), settings=_SETTINGS, now=NOW,
        inventory=SimpleNamespace(inventory=SimpleNamespace(metas=[])),
        floor_mode="enforce")
    assert outcome.verdict_kind == "ok"
    assert outcome.excess["value"] == -1.0
    assert outcome.directions["declared"] is None
