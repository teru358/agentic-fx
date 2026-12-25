"""worker を作り直す途中の出来事が、改善の `run_backtest` にどう見えるか。

本物の worker を起こし、2 つめの worker の起動に合わせて出来事を差し込む。
"""
from __future__ import annotations

import json

import pytest

from agentic_fx.plugin import sandbox, strategy_adapter

from tests.plugin._worker_isolation_support import needs_sandbox

from .test_improve_backtest_real_worker import (
    _activity_text, _arrange, _call_through_registry,
)

_PER_WORKER = 100

pytestmark = needs_sandbox


@pytest.fixture
def hooked(tmp_path, monkeypatch):
    """完走する候補と、worker の起動 / close に差し込む口。"""
    monkeypatch.setattr(strategy_adapter, "_CALLS_PER_WORKER", _PER_WORKER)
    loop, ctx, activity = _arrange(tmp_path, "plugin_error", {})
    (ctx.staging_dir / "probe" / "plugin.py").write_text(
        "def evaluate(df, indicators, signals, params):\n"
        "    return {'action': 'hold', 'rationale': 'flat'}\n")
    starts: list[int] = []
    hooks: dict = {}
    real_enter, real_close = sandbox.PluginSession.__enter__, sandbox.PluginSession.close

    def enter(session):
        starts.append(1)
        hook = hooks.get(("start", len(starts)))
        if hook:
            hook(session)
        return real_enter(session)

    def close(session):
        real_close(session)
        hook = hooks.get(("closed", len(starts)))
        if hook:
            hook(session)

    monkeypatch.setattr(sandbox.PluginSession, "__enter__", enter)
    monkeypatch.setattr(sandbox.PluginSession, "close", close)
    return ctx, activity, starts, hooks


def _line(activity):
    (line,) = [l for l in _activity_text(activity).splitlines()
               if "backtest_cpu" in l]
    return line


def test_a_completed_backtest_records_how_many_workers_it_used(hooked):
    ctx, activity, starts, _hooks = hooked
    out = ctx.rpc_handlers["run_backtest"]({"name": "probe", "pair": "USDJPY"})
    assert "error" not in out, out
    assert len(starts) > 1
    assert f"signal=null workers={len(starts)}" in _line(activity)


def test_a_replacement_that_cannot_be_isolated_still_spends_the_budget(hooked):
    ctx, activity, starts, hooks = hooked

    def refuse(session):
        raise session._unavailable("worker_bootstrap_failed")

    hooks[("start", 2)] = refuse
    raw, entries = _call_through_registry(ctx)
    response = json.loads(raw)
    assert (response["started"], response["error"]) == (
        True, "worker_sandbox_unavailable")
    assert entries[0]["result_summary"]["started"] is True
    line = _line(activity)
    assert "result=sandbox_unavailable" in line
    assert "workers=1 sandbox_reason=worker_bootstrap_failed" in line


def test_a_candidate_rewritten_during_the_run_is_reported_with_its_own_word(hooked):
    ctx, activity, starts, hooks = hooked
    plugin_py = ctx.staging_dir / "probe" / "plugin.py"
    hooks[("start", 2)] = lambda session: plugin_py.write_text(
        plugin_py.read_text() + "X = 1\n")
    raw, _entries = _call_through_registry(ctx)
    response = json.loads(raw)
    assert (response["started"], response["error"]) == (
        True, "candidate_changed_during_backtest")
    assert "実行中に候補が変わりました" in response["hint"]
    assert "result=candidate_changed" in _line(activity)


def test_an_abandoned_call_does_not_start_the_next_worker(hooked):
    ctx, activity, starts, hooks = hooked
    call = ctx.rpc_slot.begin()
    hooks[("closed", 1)] = lambda session: call.abandon()
    ctx.rpc_handlers["run_backtest"]({"name": "probe", "pair": "USDJPY"})
    assert len(starts) == 1
    assert "result=abandoned" in _line(activity)
