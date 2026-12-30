"""向きと上乗せの不合格が、改善 agent の面に何を出すか。commit の経路を実物の
ゲートで通し、再生と上乗せの計算だけを偽装する。"""
from __future__ import annotations

import contextlib
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_fx.backtest import excess as excess_module
from agentic_fx.backtest import holdout as holdout_module
from agentic_fx.core.contracts import FixedClock
from agentic_fx.loops.improve_context import build_improve_context
from agentic_fx.loops.improve_loop import ImproveLoop
from agentic_fx.loops.improve_rpc_ledger import ImproveRpcLedger
from agentic_fx.ops import excess_view, supervise_view
from agentic_fx.runners.base import MissionResult
from agentic_fx.runners.fake_runner import FakeRunner
from agentic_fx.service import build_app
from agentic_fx.store.db import connect, connect_readonly
from tests.fixtures.wiring_envs import activity_text
from tests.fixtures.improve_world import (
    FakeImproveWorkerRunner, MIN3_TEST_PY, install, plugin_artifact,
    write_staging_plugin,
)
from tests.loops.test_improve_agent_surface import _Ctx
from tests.loops.test_improve_e2e import (
    NOW, _PASSING_STRATEGY_PY, _build_app_settings, _fake_record_kwargs,
)
from tests.store.test_rag import FakeEmbedding
from tests.test_service_app import _no_real_network

NAME = "edge_candidate"
MARKER = -0.4321
PASS_MARKER = 0.4321
SHARE = 0.1234
_EXCESS_WORDS = ("excess", "上乗せ", "measure_failed", "spread_filled",
                 "tried_versions", "4321", str(SHARE))
_GOOD = {"trades": 40, "pf": 1.5, "avg_r": 0.1, "evaluable": True}
_BAD = {**_GOOD, "pf": 0.5}


def _config(directions="[long]", pairs="[USDJPY]"):
    declared = f"directions: {directions}\n" if directions else ""
    return (f"kind: strategy\npairs: {pairs}\ntimeframe: 1h\n"
            f"exit_mode: levels\nparams: {{}}\n{declared}")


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


@contextlib.contextmanager
def _world(*, holdout_metrics=_GOOD, value=0.1, error=None,
           direction="long", entry_type="market", proposals=12,
           trades_by_pair=None):
    calls = SimpleNamespace(holdout=0, measure=0)

    def replay(scope, metrics):
        def run(settings, *, history_conn, intent_source, record_fn, **kw):
            if scope == "holdout_gate":
                calls.holdout += 1
            for i in range(proposals):
                intent_source(SimpleNamespace(
                    ts=NOW - timedelta(hours=100 - i), interval="1h",
                    close=150.0))
            measured = dict(metrics)
            if trades_by_pair is not None:
                measured["trades"] = trades_by_pair[kw["symbol"]]
                measured["evaluable"] = measured["trades"] >= 30
            row = _fake_record_kwargs(
                settings=settings, trades=measured["trades"], scope=scope,
                pair=kw["symbol"], **kw)
            row["metrics"] = dict(measured)
            record_fn(row)
            return measured
        return run

    def measure(proposals, **kw):
        calls.measure += 1
        if error is not None:
            raise error
        return {"rules": 1, "value": value, "reason": None,
                "interval": [value - 0.1, value + 0.1], "scored": len(proposals) * 10,
                "spread_filled_share": SHARE}

    with patch.object(holdout_module, "run_in_sample",
                      replay("in_sample", _GOOD)), \
         patch.object(holdout_module, "run_holdout_gate",
                      replay("holdout_gate", holdout_metrics)), \
         patch.object(holdout_module, "_oldest_bar_start",
                      lambda *a: NOW - timedelta(days=200)), \
         patch("agentic_fx.plugin.strategy_adapter.build_intent_source",
               lambda meta, **kw: _Source(direction, entry_type)), \
         patch.object(excess_module, "measure_excess", measure):
        yield calls


def _commit(root: Path, *, config=None, **world):
    """1 mission を commit し、agent の面と人向けの面を読み出す。"""
    root.mkdir()
    install(root)
    with _no_real_network():
        settings = _build_app_settings(root / "config" / "settings.yaml")
        if "trades_by_pair" in world:
            settings.pairs = list(world["trades_by_pair"])
        app = build_app(
            root, settings=settings,
            runner=FakeRunner([]), clock=FixedClock(NOW),
            embedding_fn=FakeEmbedding())
        try:
            output = plugin_artifact(NAME, kind="strategy")
            output["discoveries"] = [
                {"idea": "次は別の条件を試す", "source": "agent",
                 "evidence": "e", "kind": "task"}]
            result = MissionResult(
                status="completed", output=output, transcript=[])
            loop = ImproveLoop(
                root=root, settings=app.settings, clock=FixedClock(NOW),
                db_write_conn_factory=lambda: connect(
                    root / "data" / "agentic.db"),
                db_readonly_conn_factory=lambda: connect_readonly(
                    root / "data" / "agentic.db"),
                activity=app.activity, rag=app.rag)
            with patch("agentic_fx.runners.worker_runner.WorkerRunner",
                       lambda **kw: FakeImproveWorkerRunner(
                           result=result, **kw)), _world(**world) as calls:
                mission, ctx, worker = loop.prepare(slot_key=None, now=NOW)
                write_staging_plugin(
                    ctx.staging_dir, NAME, _PASSING_STRATEGY_PY,
                    config or _config(), MIN3_TEST_PY)
                loop.commit(mission=mission, ctx=ctx, result=worker.run(mission),
                            now=NOW)
            return _surfaces(app, root, loop, calls)
        finally:
            app.close()


def _surfaces(app, root, loop, calls):
    conn = app.conn_core

    def rows(sql):
        return [dict(r) for r in conn.execute(sql)]

    ctx_data = build_improve_context(
        conn, settings=app.settings, now=NOW, root=root,
        allowed_backlog_ids=None,
        inventory_view={"plugins": [], "pin_broken_strategies": []})
    renderer = ImproveLoop.__new__(ImproveLoop)
    renderer._settings = app.settings
    index = root / "plugins" / "_archive" / "INDEX.md"
    agent = {
        "backlog": rows("SELECT idea,status,last_result,origin_outcome "
                        "FROM improvement_backlog ORDER BY id"),
        "outcomes": rows("SELECT outcome_class FROM candidate_archives"),
        "notices": rows("SELECT result_code,reason_code,observation_text "
                        "FROM improve_run_notices"),
        "index": [line.split("|")[2:4] for line in
                  index.read_text(encoding="utf-8").splitlines()
                  if "| mission " in line] if index.exists() else [],
        "prompt": renderer._render_improve_mission_prompt(
            ctx_data, ctx=_Ctx(Path("/fixed"))),
    }
    reports = "".join(
        p.read_text(encoding="utf-8") for p in
        sorted((root / "data" / "improve_reports").glob("*.md")))
    # 改善の監理 (`afx_improve`) の面
    monitor = {
        "runs": [supervise_view._run_outcome(conn, r["mission_id"]) for r in rows(
            "SELECT mission_id FROM improve_run_notices ORDER BY mission_id")],
        "summaries": rows("SELECT state,summary_json FROM improve_run_summaries"),
        "notices": rows("SELECT * FROM improve_run_notices"),
        "events": rows("SELECT code,fields_json FROM ops_events"),
    }
    return SimpleNamespace(
        agent=agent, report=reports, calls=calls, monitor=monitor,
        payloads=[json.loads(r["payload_json"]) for r in rows(
            "SELECT payload_json FROM approval_requests ORDER BY id")],
        approvals=conn.execute(
            "SELECT COUNT(*) FROM approval_requests").fetchone()[0],
        activity=activity_text(app.activity))


@pytest.fixture
def holdout_floor_failure(tmp_path):
    got = _commit(tmp_path / "floor", holdout_metrics=_BAD)
    assert got.calls.holdout == 1
    assert got.agent["outcomes"] == [{"outcome_class": "unprofitable"}]
    return got


@pytest.mark.parametrize("world, reason", [
    ({"value": MARKER}, "excess_not_positive"),
    ({"error": RuntimeError("boom")}, "measure_failed"),
])
def test_excess_failure_looks_like_a_floor_failure_to_the_agent(
        tmp_path, holdout_floor_failure, world, reason):
    got = _commit(tmp_path / "root", **world)

    assert got.approvals == 0
    assert got.calls.holdout == 1
    assert got.agent == holdout_floor_failure.agent
    assert got.monitor["runs"] == holdout_floor_failure.monitor["runs"]
    assert {r["origin_outcome"] for r in got.agent["backlog"]} >= {
        "not_submitted"}
    surface = json.dumps([got.agent, got.monitor], ensure_ascii=False)
    for word in _EXCESS_WORDS:
        assert word not in surface
        assert word not in got.activity
    assert "gate_failed" in got.activity
    assert reason in got.report
    if "value" in world:
        assert str(MARKER) in got.report


def test_positive_excess_is_submitted(tmp_path, caplog):
    got = _commit(tmp_path / "root", value=PASS_MARKER)
    assert got.approvals == 1
    assert got.calls.measure == 1
    (payload,) = got.payloads
    excess = payload["excess"]
    assert (excess["value"], excess["rules"]) == (PASS_MARKER, 1)
    assert excess["declared"] == ["long"]
    assert excess["direction_proposals"] == {"long": 12, "short": 0}
    assert excess["spread_filled_share"] == SHARE
    assert excess["tried_versions"] == {"USDJPY": 1}
    json.dumps(excess, allow_nan=False)
    assert excess_view.lines(payload)[0].startswith("上乗せ +")
    surface = json.dumps([got.agent, got.monitor], ensure_ascii=False)
    for word in _EXCESS_WORDS:
        assert word not in surface, word
        assert word not in got.activity, word
        assert word not in caplog.text, word


@pytest.mark.parametrize("config, world, code", [
    (_config(directions=None), {}, "directions_required"),
    (_config("[short]"), {}, "direction_undeclared:long"),
    (_config("[long, short]"), {}, "direction_missing:short"),
    (_config(), {"entry_type": "limit"}, "limit_not_scorable"),
])
def test_direction_failure_reaches_the_agent_without_touching_holdout(
        tmp_path, config, world, code):
    got = _commit(tmp_path / "root", config=config,
                  holdout_metrics=_BAD, **world)

    assert got.approvals == 0
    assert (got.calls.holdout, got.calls.measure) == (0, 0)
    last = f"observation:gate_failed:{code}"
    assert last in [r["last_result"] for r in got.agent["backlog"]]
    assert last in got.agent["prompt"]
    assert "Direction check detail" in got.report


def test_missing_declaration_is_waived_for_a_relock(tmp_path, monkeypatch):
    monkeypatch.setattr(ImproveLoop, "_is_relock", lambda *a, **kw: True)
    got = _commit(tmp_path / "root", config=_config(directions=None))
    assert got.approvals == 1


# ---- backtest の道具の返答 --------------------------------------------------

def _tool_reply(loop, tmp_path, *, config, proposals=12, **world):
    staging = tmp_path / "staging"
    write_staging_plugin(staging, NAME, _PASSING_STRATEGY_PY, config,
                         MIN3_TEST_PY)
    with _world(proposals=proposals, **world):
        return loop._build_rpc_handlers(
            ImproveRpcLedger(rpc_timeout_sec_by_kind={}),
            staging_dir=staging)["run_backtest"](
                {"name": NAME, "pair": "USDJPY"})


@pytest.mark.parametrize("config, world, blocked", [
    (_config(), {}, None),
    (_config(directions=None), {}, {"reason": "directions_required"}),
    (_config("[short]"), {},
     {"reason": "direction_undeclared", "direction": "long"}),
    (_config("[long, short]"), {},
     {"reason": "direction_missing", "direction": "short"}),
    (_config(), {"entry_type": "limit"}, {"reason": "limit_not_scorable"}),
    (_config(), {"proposals": 9},
     {"reason": "direction_missing", "direction": "long"}),
    # 件数は pair の合計で見るので、1 pair の再生では不足と言わない
    (_config(pairs="[USDJPY, EURUSD]"), {"proposals": 9}, None),
])
def test_backtest_reply_names_the_direction_problem(
        loop_min, tmp_path, config, world, blocked):
    reply = _tool_reply(loop_min, tmp_path, config=config, **world)
    assert reply.get("submission_blocked") == blocked
