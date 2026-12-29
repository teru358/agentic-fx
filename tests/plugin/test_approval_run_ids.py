"""人の経路と再評価の承認の依頼は、使った評価の行の番号を持つ。"""
from __future__ import annotations

import json

import pytest

from agentic_fx import overlap_view
from agentic_fx.plugin import strategy_gate, switch
from agentic_fx.store import approvals as approvals_store
from agentic_fx.store import strategy_proposals
from tests.excess_support import DIRECTIONS, EXCESS
from tests.history_support import gate_evidence
from tests.plugin import test_approval_payload_common_contract as contract
from tests.plugin.reevaluation_world import STARTED, FakeGate, RealWorld


def _recording_gate(conn, meta, *, settings, now, record_fn=None, **_unused):
    def row(scope, **extra):
        return {"scope": scope, "plugin_ref": f"plugins/{meta.name}",
                "content_hash": meta.content_hash, "kind": "strategy", "pair": "USDJPY",
                "timeframe": "24h", "source": "mt5", "base_interval": "5m", "params": {},
                "period": (contract.NOW, contract.NOW), "metrics": {"trades": 40},
                "settings_hash": "s", "core_commit": "c", "initial_balance": 1e6,
                "now": contract.NOW, **extra}

    for item in (row("in_sample"), row("holdout_gate"),
                 row("in_sample", variant="no_strategy")):
        record_fn(item)
    return strategy_gate.StrategyGateVerdict(
        history_guard=gate_evidence(settings, now), evaluable=True,
        baseline_variant="no_strategy",
        baseline_row={"plugin_ref": "no_strategy:x", "variant": "no_strategy"},
        candidate_metrics={"USDJPY": {"trades": 40, "pf": 1.2}},
        excess=EXCESS, directions=DIRECTIONS, proposals=(("USDJPY", 100, 1),))


def _assert_bound(conn, payload: dict, content_hash: str) -> None:
    for key, scope in (("in_sample", "in_sample"), ("holdout", "holdout_gate")):
        run_id = payload["run_ids"][key]["USDJPY"]
        row = conn.execute("SELECT scope, pair, content_hash, variant FROM backtest_runs "
                           "WHERE id=?", (run_id,)).fetchone()
        assert tuple(row) == (scope, "USDJPY", content_hash, "candidate")


@pytest.mark.parametrize("route", ["submit", "bless", "bless_plain"])
def test_human_routes_bind_the_evaluation(tmp_path, monkeypatch, route):
    monkeypatch.setattr(strategy_gate, "evaluate_strategy_adoption_gate", _recording_gate)
    monkeypatch.setattr("agentic_fx.plugin.switch.run_gate_pytest", contract._fake_pytest_ok)
    plugins = tmp_path / "plugins"
    (plugins / ".locks").mkdir(parents=True)
    conn = contract._conn(tmp_path)
    if route == "submit":
        staging = plugins / "_staging" / "1"
        contract._write_plugin(staging, "sx", kind="strategy")
        approval_id = switch.submit_candidate(
            conn, name="sx", staging_dir=staging, candidate_origin="staging", mission_id=1,
            backlog_id=None, settings=contract.SETTINGS, now=contract.NOW)
    else:
        if route == "bless_plain":
            contract._write_plugin(plugins, "sx", kind="strategy")
        contract._write_plugin(plugins / "_human", "sx", kind="strategy")
        approval_id = switch.bless_candidate(
            conn, name="sx", human_dir=plugins / "_human" / "sx", settings=contract.SETTINGS,
            now=contract.NOW, decided_by="human_cli")
    payload = json.loads(conn.execute(
        "SELECT payload_json FROM approval_requests WHERE id=?", (approval_id,)).fetchone()[0])
    _assert_bound(conn, payload, payload["content_hash"])
    run_id = payload["run_ids"]["in_sample"]["USDJPY"]
    assert strategy_proposals.load(conn, run_id) == [(100, 1)]


def test_two_evaluations_of_one_candidate_stay_apart(tmp_path, monkeypatch):
    monkeypatch.setattr(strategy_gate, "evaluate_strategy_adoption_gate", _recording_gate)
    monkeypatch.setattr("agentic_fx.plugin.switch.run_gate_pytest", contract._fake_pytest_ok)
    plugins = tmp_path / "plugins"
    (plugins / ".locks").mkdir(parents=True)
    conn = contract._conn(tmp_path)
    staging = plugins / "_staging" / "1"
    contract._write_plugin(staging, "sx", kind="strategy")
    used = []
    for _ in range(2):
        approval_id = switch.submit_candidate(
            conn, name="sx", staging_dir=staging, candidate_origin="staging", mission_id=1,
            backlog_id=None, settings=contract.SETTINGS, now=contract.NOW)
        payload = json.loads(conn.execute(
            "SELECT payload_json FROM approval_requests WHERE id=?",
            (approval_id,)).fetchone()[0])
        used.append(payload["run_ids"]["in_sample"]["USDJPY"])
    assert used[0] != used[1]
    assert all(strategy_proposals.load(conn, run_id) == [(100, 1)] for run_id in used)


def test_reevaluation_keeps_the_proposals_of_its_own_rows(tmp_path):
    world = RealWorld(tmp_path, history=False)
    version = world.strategy("a", contract.STRATEGY_PY)
    world.bless_like(version, 1)
    fake = FakeGate(excess=EXCESS, directions=DIRECTIONS)

    def gate(conn, snapshot, **kwargs):
        from dataclasses import replace
        return replace(fake(conn, snapshot, **kwargs), proposals=(("USDJPY", 100, -1),))

    result = switch.reevaluate_deployed(
        world.conn, name="sma", plugins_root=world.root, settings=contract.SETTINGS,
        now=STARTED, gate_fn=gate)
    assert result.status == "created", result
    payload = json.loads(world.conn.execute(
        "SELECT payload_json FROM approval_requests WHERE id=?",
        (result.approval_id,)).fetchone()[0])
    _assert_bound(world.conn, payload, payload["content_hash"])
    run_id = payload["run_ids"]["in_sample"]["USDJPY"]
    assert strategy_proposals.load(world.conn, run_id) == [(100, -1)]

    approvals_store.apply_decision(world.conn, result.approval_id, "approved",
                                   decided_by="human", now=STARTED)
    candidate = {"name": "other", "kind": "strategy", "run_ids": payload["run_ids"]}
    text = overlap_view.approval_lines(world.conn, candidate, world.root, STARTED)
    assert any(line.startswith("  sma: ") and line.endswith(f"相手の承認 #{result.approval_id}")
               for line in text), text

