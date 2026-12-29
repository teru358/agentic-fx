"""換算の銘柄が抜けた証跡は、証跡を照合するどの入口でも通らない。"""
import json
from types import SimpleNamespace

import pytest

from agentic_fx.backtest import history_evidence as ev
from agentic_fx.backtest import history_migration as hm
from agentic_fx.plugin import deploy_rollback, history_audit, switch
from agentic_fx.store import approvals as approvals_store
from tests.backtest.test_history_evidence import (
    DS, NOW, _evidence, _insert_full, world)  # noqa: F401

pytestmark = pytest.mark.real_history_guard


@pytest.fixture
def evidences(world, tmp_path):
    conn, _path = world
    _insert_full(conn, "EURUSD")
    root = tmp_path / "root"
    path = ev.no_bars_path(root)
    return SimpleNamespace(
        conn=conn, root=root, plugins=root / "plugins", path=path,
        full=_evidence(conn, path, ("EURUSD", "USDJPY")),
        short=_evidence(conn, path, ("EURUSD",)))


def _payload(evidence, **extra):
    return {"name": "s", "content_hash": "c", "artifact_hash": "a", "pairs": ["EURUSD"],
            "eval_source": "mt5", "base_interval": "5m", "history_guard": evidence, **extra}


@pytest.mark.parametrize("which,passes", [("full", True), ("short", False)])
def test_approval_and_reevaluation(evidences, which, passes):
    payload = _payload(getattr(evidences, which))
    assert switch._approval_evidence_check(payload, evidences.plugins, "JPY").ok is passes
    assert switch._evidence_check(payload, evidences.path, "JPY").ok is passes


@pytest.mark.parametrize("which,passes", [("full", True), ("short", False)])
def test_rollback(evidences, which, passes):
    approval_id = approvals_store.create(
        evidences.conn, "plugin", _payload(getattr(evidences, which)), NOW)
    evidences.conn.execute(
        "UPDATE approval_requests SET status='approved' WHERE id=?", (approval_id,))
    refusal = deploy_rollback.history_evidence_refusal(
        evidences.conn, evidences.plugins, "s",
        SimpleNamespace(artifact_hash="a", content_hash="c"), account_currency="JPY")
    assert (refusal is None) is passes


@pytest.mark.parametrize("which,passes", [("full", True), ("short", False)])
def test_migration(evidences, which, passes):
    evidence = getattr(evidences, which)
    report = {"axes": {"history": {"evidence": evidence}},
              "evaluation": {"dataset": DS.as_dict(), "pairs": ["EURUSD"]}}
    assert hm.evidence_currently_valid(
        report, no_bars_path=evidences.path, account_currency="JPY").ok is passes
    new_id = approvals_store.create(
        evidences.conn, "plugin",
        _payload(evidence, candidate_origin="reevaluation"), NOW)
    entry = {"old_approval_id": new_id, "new_reevaluation_approval_id": new_id,
             "name": "s", "artifact_hash": "a", "content_hash": "c",
             "human_decision": "pending"}
    problems = hm._verify_entry_v1(entry, evidences.conn, evidences.path, "JPY")
    assert any("no valid history evidence" in p for p in problems) is not passes


@pytest.mark.parametrize("which,passes", [("full", True), ("short", False)])
def test_audit(evidences, which, passes):
    history = {}
    trial = SimpleNamespace(
        outcome=SimpleNamespace(history_guard=getattr(evidences, which), evaluable=False),
        scope_rows={})
    settings = SimpleNamespace(
        account_currency="JPY", backtest=SimpleNamespace(dataset=lambda: DS))
    history_audit._judge_success(
        trial, {}, ["EURUSD"], history, settings, evidences.plugins)
    assert history["evidence_check"] == (ev.CHECK_OK if passes else ev.CHECK_INVALID)
