"""改善の 1 回の中で、backtest と最後の検査が同じ固定した入力を読む。"""
from __future__ import annotations

import json
from pathlib import Path
from datetime import timedelta
from types import SimpleNamespace

import pytest

from agentic_fx.backtest import eval_input
from agentic_fx.config import ImproveToolBudgetSettings
from agentic_fx.plugin.loader import PluginMeta
from agentic_fx.plugin.resolve import ResolvedIndicator, ResolvedIndicatorSet
from agentic_fx.plugin.sandbox import SandboxError
from agentic_fx.tools.improve_rpc_tools import build_improve_rpc_tooldefs
from agentic_fx.tools.mission_counters import MissionToolCounters
from agentic_fx.core.contracts import FixedClock
from agentic_fx.loops.improve_rpc_ledger import ImproveRpcLedger
from agentic_fx.store import ohlcv

from tests.loops.test_improve_loop_rpc_handlers import (  # noqa: F401
    _NOW, _SAVE_KWARGS, _patch_strategy_lookup)

_BAR = (_NOW - timedelta(days=100)).replace(second=0, microsecond=0)


def _add(conn, at, close=100.0):
    ohlcv.import_history_bars(
        conn, [("USDJPY", "1m", at.isoformat(), close, close, close, close, 1.0, 0.01)],
        source="dukascopy")


def _with_source(settings, source):
    return settings.model_copy(update={
        "backtest": settings.backtest.model_copy(update={"eval_source": source})})


def _capturing_replay(monkeypatch, seen):
    def fake(settings, *, history_conn, now, record_fn, **_kw):
        fixed = eval_input.eval_input_of(history_conn)
        count = history_conn.execute("SELECT COUNT(*) FROM ohlcv_history").fetchone()[0]
        seen.append((fixed.snapshot_id, now, count))
        record_fn({**_SAVE_KWARGS, "snapshot_id": fixed.snapshot_id,
                   "inputs_json": '{"settings":"secret"}'})
        return dict(_SAVE_KWARGS["metrics"])

    monkeypatch.setattr("agentic_fx.loops.improve_loop.holdout.run_in_sample", fake)


def test_a_change_between_two_backtests_is_not_seen_and_the_time_is_fixed(
        loop_min, conn, tmp_path, monkeypatch, replayed_proposals):
    _patch_strategy_lookup(monkeypatch)
    seen = []
    _capturing_replay(monkeypatch, seen)
    _add(conn, _BAR)
    fixed = eval_input.capture(conn, eval_now=_NOW)
    staging = tmp_path / "staging" / "myst"
    staging.mkdir(parents=True)
    ledger = ImproveRpcLedger(rpc_timeout_sec_by_kind={})
    handlers = loop_min._build_rpc_handlers(
        ledger, staging_dir=staging.parent, eval_input=fixed)
    handlers["run_backtest"]({"name": "myst", "pair": "USDJPY"})
    _add(conn, _BAR + timedelta(minutes=1))
    loop_min._clock = FixedClock(_NOW + timedelta(hours=3))
    (staging / "plugin.py").write_bytes(b"def evaluate(*args): return 1\n")
    reply = handlers["run_backtest"]({"name": "myst", "pair": "USDJPY"})

    assert seen == [(fixed.snapshot_id, _NOW, 1)] * 2
    # 写しの id と入力は台帳に残り、agent への応答には出ない
    assert reply.save_kwargs["inputs_json"]
    assert "inputs_json" not in reply and "snapshot_id" not in reply
    assert "secret" not in json.dumps(dict(reply))
    fixed.release()


def test_the_ledger_rows_keep_the_snapshot_and_the_inputs(loop_min, conn):
    ledger_entry = {"kind": "run_backtest", "params": {}, "trial_count": 1,
                    "opaque_ref": "r", "result_summary": {
                        **_SAVE_KWARGS, "snapshot_id": 7, "inputs_json": "{}"}}
    loop_min._persist_ledger_rows(
        conn, ledger_entries=[ledger_entry], now=_NOW, mission_id=1,
        mission_outcome="approval")
    row = conn.execute("SELECT snapshot_id, inputs_json FROM backtest_runs").fetchone()
    assert tuple(row) == (7, "{}")


def test_prepare_fixes_the_input_once_and_the_end_of_the_mission_releases_it(
        loop_no_seam, clock):
    loop, db_path = loop_no_seam
    loop._settings = loop._settings.model_copy(update={
        "backtest": loop._settings.backtest.model_copy(update={"eval_source": "dukascopy"})})
    _mission, ctx, _runner = loop.prepare(slot_key=None, now=clock.now())
    fixed = ctx.eval_input
    assert fixed.eval_now == clock.now() and fixed.db_path.exists()
    loop.compensate_launch_failure(ctx=ctx, now=clock.now())
    assert not fixed.directory.exists()


def _meta_for(path, name="myst"):
    from agentic_fx.plugin.version_store import content_hash_bytes

    path.mkdir(parents=True, exist_ok=True)
    for filename, data in (("plugin.py", b"def evaluate(*args): return {}\n"),
                           ("config.yaml", b"kind: strategy\n"),
                           ("test_plugin.py", b"def test_candidate(): pass\n")):
        if not (path / filename).exists():
            (path / filename).write_bytes(data)
    return PluginMeta(
        name=name, kind="strategy", path=path, params={}, timeframe="1h",
        pairs=("USDJPY", "EURUSD"), max_bars=100, directions=("long",),
        content_hash=content_hash_bytes((path / "plugin.py").read_bytes(),
                                        (path / "config.yaml").read_bytes()))


@pytest.fixture
def cached_env(loop_min, conn, tmp_path, monkeypatch, replayed_proposals):
    """計算の回数を数える handler と、依存を差し替えられる解決。"""
    metrics = {**_SAVE_KWARGS["metrics"]}
    computed = []
    deps = {"items": ()}
    monkeypatch.setattr("agentic_fx.plugin.loader._discover_one",
                        lambda path, name: _meta_for(path, name))

    def resolve(meta, inventory, **_kw):
        return ResolvedIndicatorSet(inventory_root=tmp_path, items=deps["items"],
                                    all_pinned=False)

    monkeypatch.setattr("agentic_fx.plugin.resolve.resolve_indicator_deps", resolve)

    def replay(settings, *, symbol, record_fn, direction_metrics_fn=None, **_kw):
        if direction_metrics_fn:
            direction_metrics_fn({"long": {"trades": 2, "pf": None, "win_rate": 1.0, "avg_r": 0.5, "total_pnl": 10, "evaluable": False, "start": "secret"},
                                  "short": {"trades": 0, "pf": None, "win_rate": None, "avg_r": None, "total_pnl": 0, "evaluable": False}})
        computed.append(symbol)
        record_fn({**_SAVE_KWARGS, "pair": symbol, "metrics": dict(metrics),
                   "inputs_json": "{}", "snapshot_id": 1})
        return dict(metrics)

    monkeypatch.setattr("agentic_fx.loops.improve_loop.holdout.run_in_sample", replay)
    _add(conn, _BAR)
    fixed = eval_input.capture(conn, eval_now=_NOW)
    staging = tmp_path / "staging"
    (staging / "myst").mkdir(parents=True)
    ledger = ImproveRpcLedger(rpc_timeout_sec_by_kind={})
    handlers = loop_min._build_rpc_handlers(ledger, staging_dir=staging, eval_input=fixed)
    yield SimpleNamespace(handlers=handlers, computed=computed, metrics=metrics, deps=deps,
                          staging=staging, ledger=ledger, loop=loop_min, fixed=fixed)
    fixed.release()


def _backtest(env, pair="USDJPY", *, accept=True):
    reply = env.handlers["run_backtest"]({"name": "myst", "pair": pair})
    if accept and "error" not in reply and not reply.get("cached"):
        env.ledger.record(opaque_ref="r", kind="run_backtest", params={},
                          result_summary=reply.save_kwargs, trial_count=1)
    return reply


def test_the_same_candidate_is_computed_once_and_marked(cached_env, monkeypatch):
    env = cached_env
    calls = []
    def measure(*args, **kwargs):
        calls.append(1)
        return {"long": "above", "short": "unknown", "reason": None}
    monkeypatch.setattr("agentic_fx.plugin.strategy_gate.measure_in_sample_excess", measure)
    env.metrics["pf"] = 0.5          # 床に届かない結果も覚える
    first = _backtest(env)
    # 2 回目は再生しないので、本物の控えには提案が 1 件も入らない
    from agentic_fx.loops import improve_loop
    monkeypatch.setattr(improve_loop, "ProposalRecorder", improve_loop.ProposalRecorder.__mro__[1])
    again = _backtest(env)
    assert env.computed == ["USDJPY"]
    assert calls == [1]
    assert first["vs_unconditional"] == again["vs_unconditional"] == {"long": "above", "short": "unknown", "reason": None}
    assert "cached" not in first and again["cached"] is True
    assert again["metrics"] == first["metrics"] and again["trial_count"] == 0
    assert first["by_direction"]["long"]["proposals"] == 10
    assert first["by_direction"]["short"]["proposals"] == 0
    assert first["by_direction"]["long"]["trades"] == 2
    assert again["by_direction"] == first["by_direction"]
    assert set(first["by_direction"]["long"]) == {"proposals", "trades", "pf", "win_rate", "avg_r", "total_pnl", "evaluable"}
    assert "by_direction" not in first.save_kwargs
    assert "by_direction" not in json.loads((Path(first.save_kwargs["archive_tmp"]) / "meta.json").read_text())
    assert again["submission_blocked"] == first["submission_blocked"]
    assert again.save_kwargs["evaluation"].endswith(":1")
    assert env.fixed.db_path.exists()
    env.fixed.release()
    assert not env.fixed.directory.exists()          # 接続は全部閉じている
    assert json.loads(first.save_kwargs["inputs_json"])["evaluation_ref"].endswith(":1")


def test_another_content_pair_or_dependency_is_computed_again(cached_env):
    env = cached_env
    env.loop._settings = env.loop._settings.model_copy(
        update={"pairs": ["USDJPY", "EURUSD"]})
    _backtest(env)
    _backtest(env, "EURUSD")
    (env.staging / "myst" / "plugin.py").write_bytes(b"def evaluate(*args): return 1\n")
    _backtest(env)
    for version, params in (("a" * 64, {}), ("b" * 64, {}), ("b" * 64, {"n": 3})):
        env.deps["items"] = (ResolvedIndicator(
            alias="x", plugin_name="ind", plugin_py=env.staging / "ind.py",
            content_hash=version, params=params, max_bars=10, outputs=("v",),
            pinned=False, timeframe="1h", max_age_seconds=7200),)
        assert "cached" not in _backtest(env)
    assert len(env.computed) == 6
    assert _backtest(env)["cached"] is True


def test_a_timeout_or_a_failure_is_not_remembered(cached_env, monkeypatch):
    env = cached_env

    def fail(*_a, **_kw):
        raise SandboxError("x", code="timeout")

    monkeypatch.setattr("agentic_fx.loops.improve_loop.holdout.run_in_sample", fail)
    assert "error" in _backtest(env) and "error" in _backtest(env)
    assert "cached" not in _backtest(env)


def test_a_hit_returns_the_slot_and_stays_out_of_the_ledger(tmp_path):
    replies = [{"metrics": {}, "trial_count": 1, "started": True},
               {"metrics": {}, "trial_count": 0, "started": True, "cached": True}]
    ledger = ImproveRpcLedger(rpc_timeout_sec_by_kind={})
    counters = MissionToolCounters()
    budget = ImproveToolBudgetSettings(max_backtests_per_candidate=2)
    tools = {t.name: t for t in build_improve_rpc_tooldefs(
        ledger=ledger, run_backtest_handler=lambda args: dict(replies.pop(0)),
        analyze_corr_handler=lambda args: {}, counters=counters, budget=budget)}
    tools["run_backtest"].func(name="myst", pair="USDJPY")
    reply = tools["run_backtest"].func(name="myst", pair="USDJPY")
    assert reply["cached"] is True
    assert reply["remaining_budget"]["backtests_for_candidate"] == 1
    assert counters.backtest_calls["myst"] == 1
    ledger.freeze()
    assert len(ledger.entries()) == 1


def test_a_result_the_ledger_did_not_accept_is_computed_again(cached_env):
    env = cached_env
    _backtest(env, accept=False)
    assert "cached" not in _backtest(env)
    assert len(env.computed) == 2


def test_another_name_or_a_changed_test_file_is_computed_again(cached_env):
    env = cached_env
    _backtest(env)
    (env.staging / "other").mkdir()
    env.handlers["run_backtest"]({"name": "other", "pair": "USDJPY"})
    (env.staging / "myst" / "test_plugin.py").write_bytes(b"def test_candidate(): assert 1\n")
    assert "cached" not in _backtest(env)
    assert len(env.computed) == 3


def test_a_failing_hit_record_still_returns_the_result(cached_env, monkeypatch):
    env = cached_env
    _backtest(env)
    real = env.loop._activity.write

    def write(category, event, *a, **kw):
        if event == "backtest_cache_hit":
            raise OSError("disk full")
        return real(category, event, *a, **kw)

    monkeypatch.setattr(env.loop._activity, "write", write)
    assert _backtest(env)["cached"] is True


def test_a_refused_correlation_request_does_not_copy_the_history(
        loop_min, tmp_path, monkeypatch):
    def capture(*_a, **_kw):
        raise AssertionError("copied")

    monkeypatch.setattr(eval_input, "capture", capture)
    handlers = loop_min._build_rpc_handlers(
        ImproveRpcLedger(rpc_timeout_sec_by_kind={}), staging_dir=tmp_path)
    loop_min._settings = _with_source(loop_min._settings, "dukascopy")
    assert handlers["analyze_corr"]({"kind": "nope"})["error"] == "invalid_request"
    loop_min._settings = _with_source(loop_min._settings, "none")
    assert handlers["analyze_corr"]({"kind": "corr_matrix", "timeframe": "1h"})["error"] == (
        "history_source_unconfigured")


def test_an_input_copied_late_is_closed_with_the_mission(loop_no_seam, clock):
    loop, db_path = loop_no_seam
    loop._settings = _with_source(loop._settings, "none")
    _mission, ctx, _runner = loop.prepare(slot_key=None, now=clock.now())
    assert ctx.eval_input is None
    loop._settings = _with_source(loop._settings, "dukascopy")
    ctx.rpc_handlers["analyze_corr"]({"kind": "corr_matrix", "timeframe": "1h"})
    late = ctx.held_input["input"]
    assert late.directory.exists()
    loop.compensate_launch_failure(ctx=ctx, now=clock.now())
    assert not late.directory.exists()


def test_design_is_private_saved_once_and_not_archived(cached_env, conn):
    env = cached_env
    first = _backtest(env)
    again = _backtest(env)
    assert 'design_json' in first.save_kwargs
    assert 'design_json' not in first and 'design_json' not in again
    assert 'design_json' not in again.save_kwargs
    assert 'design_json' not in json.loads((Path(first.save_kwargs['archive_tmp']) / 'meta.json').read_text())
    env.ledger.freeze()
    env.loop._persist_ledger_rows(conn, ledger_entries=env.ledger.entries(), now=_NOW,
                                  mission_id=1, mission_outcome='approval')
    rows = conn.execute('SELECT design_json, metrics_json FROM backtest_runs').fetchall()
    assert len(rows) == 1
    assert json.loads(rows[0][0])['directions'] == ['long']
    assert 'design_json' not in rows[0][1]


def test_design_measurement_failure_does_not_stop_backtest(cached_env, monkeypatch):
    def broken(*args):
        raise RuntimeError('broken')
    monkeypatch.setattr('agentic_fx.loops.improve_loop.measure_design', broken)
    reply = _backtest(cached_env)
    assert 'error' not in reply
    assert json.loads(reply.save_kwargs['design_json']) == {
        'v': 1, 'directions': None, 'stop_width': None, 'reward_ratio': None, 'base': 'unknown'}


def test_invalid_design_in_ledger_is_replaced(loop_min, conn):
    entry = {"kind": "run_backtest", "params": {}, "trial_count": 1,
             "opaque_ref": "r", "result_summary": {
                 **_SAVE_KWARGS, "design_json": '{"secret": "x"}'}}
    loop_min._persist_ledger_rows(conn, ledger_entries=[entry], now=_NOW,
                                  mission_id=1, mission_outcome="approval")
    assert json.loads(conn.execute("SELECT design_json FROM backtest_runs").fetchone()[0]) == {
        "v": 1, "directions": None, "stop_width": None, "reward_ratio": None}


def test_late_completion_is_not_recorded(cached_env, conn):
    env = cached_env
    env.ledger.freeze()
    reply = _backtest(env, accept=False)
    assert 'error' not in reply
    assert not env.ledger.record(opaque_ref='late', kind='run_backtest', params={},
                                 result_summary=reply.save_kwargs, trial_count=1)
    env.loop._persist_ledger_rows(conn, ledger_entries=env.ledger.entries(), now=_NOW,
                                  mission_id=1, mission_outcome='approval')
    assert conn.execute('SELECT count(*) FROM backtest_runs').fetchone()[0] == 0


def test_gate_rows_have_no_design(loop_min, conn):
    loop_min._persist_gate_rows(conn, gate_rows=[dict(_SAVE_KWARGS)], now=_NOW, mission_id=1,
                                mission_outcome='approval')
    assert conn.execute('SELECT design_json FROM backtest_runs').fetchone()[0] is None


def test_backtest_reply_is_unchanged_by_design():
    from agentic_fx.loops.improve_loop import _backtest_reply_from_save_kwargs

    before = _backtest_reply_from_save_kwargs(dict(_SAVE_KWARGS))
    after = _backtest_reply_from_save_kwargs({**_SAVE_KWARGS, 'design_json': 'private'})
    assert dict(before) == dict(after)


def test_abandon_during_measurement_does_not_record_or_cache(cached_env, monkeypatch):
    from agentic_fx.backtest.excess import MeasureAbandoned
    env = cached_env
    def abandoned(*args, **kwargs):
        raise MeasureAbandoned()
    monkeypatch.setattr('agentic_fx.plugin.strategy_gate.measure_in_sample_excess', abandoned)
    outcomes = []
    monkeypatch.setattr(env.loop, '_write_backtest_cpu',
                        lambda outcome, source, **kw: outcomes.append(outcome))
    assert _backtest(env) == {'error': 'backtest_failed'}
    assert outcomes == ['abandoned']
    assert not (env.loop._root / 'plugins' / '_archive').exists()
    monkeypatch.setattr('agentic_fx.plugin.strategy_gate.measure_in_sample_excess',
                        lambda *a, **kw: {'long': 'unknown', 'short': 'unknown', 'reason': 'timeout'})
    reply = _backtest(env)
    assert reply['vs_unconditional']['reason'] == 'timeout'
    assert len(env.computed) == 2
    env.ledger.freeze()
    assert len(env.ledger.entries()) == 1
    env.fixed.release()
    assert not env.fixed.directory.exists()
