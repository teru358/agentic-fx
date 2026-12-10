"""build_app の起動順序と、LATCH での旧ラッチ・marker の扱い。"""
from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path

import pytest

from agentic_fx import service
from agentic_fx.activity import ActivityLog
from agentic_fx.core.paper_dd import DDPolicy
from agentic_fx.ops.service import OpsService
from agentic_fx.store.state import StateStore
from tests.test_paper_dd_wiring import _build
from tests.test_service_app import _init

SERVICE_PY = Path(service.__file__)


def _build_app_node() -> ast.FunctionDef:
    tree = ast.parse(SERVICE_PY.read_text(encoding="utf-8"))
    return next(n for n in tree.body
                if isinstance(n, ast.FunctionDef) and n.name == "build_app")


def _call_lines(node, name):
    out = []
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            f = n.func
            fname = f.id if isinstance(f, ast.Name) else (
                f.attr if isinstance(f, ast.Attribute) else None)
            if fname == name:
                out.append(n.lineno)
    return sorted(out)


# ---- 順序 ----

def test_build_app_order_is_broker_policy_settle_events_sweep_statically():
    fn = _build_app_node()
    first = {name: _call_lines(fn, name)[0] for name in (
        "init_db", "PaperBroker", "dd_policy_for", "PaperDDHealth",
        "_settle_legacy_kill_switch", "Executor", "_start_trade_events",
        "emit_pending_notices")}
    # init_db の最初の呼出しは conn_core のもの
    order = ["init_db", "PaperBroker", "dd_policy_for", "PaperDDHealth",
             "_settle_legacy_kill_switch", "_start_trade_events",
             "emit_pending_notices"]
    lines = [first[n] for n in order]
    assert lines == sorted(lines) and len(set(lines)) == len(lines), first
    assert first["Executor"] > first["_settle_legacy_kill_switch"]


def test_core_broker_is_constructed_once_before_policy_and_not_in_place():
    fn = _build_app_node()
    policy_line = _call_lines(fn, "dd_policy_for")[0]
    assigns = [n for n in ast.walk(fn) if isinstance(n, ast.Assign)
               and isinstance(n.value, ast.Call)
               and isinstance(n.value.func, ast.Name)
               and n.value.func.id == "PaperBroker"
               and any(isinstance(t, ast.Name) and t.id == "broker"
                       for t in n.targets)]
    assert len(assigns) == 1 and assigns[0].lineno < policy_line
    # 元の位置 (Executor の直前) に同名の再構築が無い: broker への代入は 1 回だけ
    rebinding = [n for n in ast.walk(fn) if isinstance(n, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id == "broker"
                         for t in n.targets)]
    assert len(rebinding) == 1


def test_reconcile_guidance_lives_only_in_the_latch_branch():
    fn = _build_app_node()
    assert "kill_switch_reconcile_required" not in ast.get_source_segment(
        SERVICE_PY.read_text(encoding="utf-8"), fn)
    tree = ast.parse(SERVICE_PY.read_text(encoding="utf-8"))
    settle = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                  and n.name == "_settle_legacy_kill_switch")
    branch = next(n for n in settle.body if isinstance(n, ast.If))
    assert _call_lines(ast.Module(body=branch.body, type_ignores=[]),
                       "clear_for_record_only")
    assert not _call_lines(ast.Module(body=branch.orelse, type_ignores=[]),
                           "clear_for_record_only")
    text = ast.get_source_segment(SERVICE_PY.read_text(encoding="utf-8"),
                                  branch.orelse[0])
    assert "kill_switch_reconcile_required" in text
    assert "reconcile_marker" in text


def test_build_app_runs_in_the_designed_order(tmp_path, monkeypatch):
    events: list[str] = []

    def wrap(owner, attr, label):
        real = getattr(owner, attr)

        def recorded(*a, **k):
            events.append(label)
            return real(*a, **k)
        monkeypatch.setattr(owner, attr, recorded)

    wrap(service, "PaperBroker", "broker")
    wrap(service, "dd_policy_for", "policy")
    wrap(service, "_settle_legacy_kill_switch", "settle")
    wrap(service, "Executor", "executor")
    wrap(service, "_start_trade_events", "trade_events")
    wrap(OpsService, "emit_pending_notices", "sweep")
    _init(tmp_path)
    app = _build(tmp_path)
    try:
        assert events.count("policy") == events.count("settle") == 1
        before_executor = events[:events.index("executor")]
        # broker の構築は policy の前に 1 回だけ (元の位置での再構築は無い)
        assert before_executor.count("broker") == 1
        assert before_executor.index("broker") < before_executor.index("policy")
        assert (events.index("policy") < events.index("settle")
                < events.index("executor") < events.index("sweep"))
        assert events.index("settle") < events.index("trade_events")
        assert events.index("trade_events") < events.index("sweep")
    finally:
        app.close()


# ---- LATCH では収束しない ----

def _legacy_state(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.update(kill_switch_latched=True)
    gen = store.load().kill_switch_generation
    store._write_marker(gen)
    return store


def _log_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_latch_does_not_converge_and_announces_reconcile(tmp_path, monkeypatch):
    store = _legacy_state(tmp_path)
    before = store.load()
    calls = []
    real = StateStore.clear_for_record_only
    monkeypatch.setattr(
        StateStore, "clear_for_record_only",
        lambda self, *a, **k: calls.append(1) or real(self, *a, **k))
    activity = ActivityLog(tmp_path / "a.log")
    service._settle_legacy_kill_switch(store, activity, DDPolicy.LATCH)
    assert calls == []
    after = store.load()
    assert after.kill_switch_latched is True
    assert after.kill_switch_generation == before.kill_switch_generation
    assert store.reconcile_marker() is not None
    text = _log_text(tmp_path / "a.log")
    assert "kill_switch_reconcile_required" in text
    assert "paper_dd_legacy_latch_cleared" not in text


def test_latch_announces_reconcile_for_an_empty_object_marker(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.update(kill_switch_latched=True)
    store._marker.write_text("{}", encoding="utf-8")
    assert store.reconcile_marker() == {}
    activity = ActivityLog(tmp_path / "a.log")
    service._settle_legacy_kill_switch(store, activity, DDPolicy.LATCH)
    assert store.load().kill_switch_latched is True
    assert store.reconcile_marker() == {}
    assert "kill_switch_reconcile_required" in _log_text(tmp_path / "a.log")


def test_latch_without_marker_is_silent_and_keeps_latch(tmp_path, monkeypatch):
    store = StateStore(tmp_path / "state.json")
    store.update(kill_switch_latched=True)
    monkeypatch.setattr(
        StateStore, "clear_for_record_only",
        lambda self, *a, **k: pytest.fail("LATCH で収束してはならない"))
    activity = ActivityLog(tmp_path / "a.log")
    service._settle_legacy_kill_switch(store, activity, DDPolicy.LATCH)
    assert store.load().kill_switch_latched is True
    assert _log_text(tmp_path / "a.log") == ""


def test_record_only_converges_without_reconcile_guidance(tmp_path):
    store = _legacy_state(tmp_path)
    activity = ActivityLog(tmp_path / "a.log")
    service._settle_legacy_kill_switch(store, activity, DDPolicy.RECORD_ONLY)
    assert store.load().kill_switch_latched is False
    assert store.reconcile_marker() is None
    text = _log_text(tmp_path / "a.log")
    assert "paper_dd_legacy_latch_cleared" in text
    assert "kill_switch_reconcile_required" not in text


@pytest.mark.parametrize("latched,marker,noted", [
    (True, False, True), (False, True, True), (True, True, True),
    (False, False, False)])
def test_record_only_notes_the_cleanup_when_either_leftover_existed(
        tmp_path, latched, marker, noted):
    store = StateStore(tmp_path / "state.json")
    store.update(kill_switch_latched=True)
    gen = store.load().kill_switch_generation
    if marker:
        store._write_marker(gen)
    if not latched:
        store.save(replace(store.load(), kill_switch_latched=False))
    activity = ActivityLog(tmp_path / "a.log")
    service._settle_legacy_kill_switch(store, activity, DDPolicy.RECORD_ONLY)
    text = _log_text(tmp_path / "a.log")
    assert ("paper_dd_legacy_latch_cleared" in text) is noted
    assert store.load().kill_switch_latched is False
    assert store.reconcile_marker() is None
