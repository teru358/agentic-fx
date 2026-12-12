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
        "_settle_kill_switch", "Executor", "_start_trade_events",
        "emit_pending_notices")}
    # init_db の最初の呼出しは conn_core のもの
    order = ["init_db", "PaperBroker", "dd_policy_for", "PaperDDHealth",
             "_settle_kill_switch", "_start_trade_events",
             "emit_pending_notices"]
    lines = [first[n] for n in order]
    assert lines == sorted(lines) and len(set(lines)) == len(lines), first
    assert first["Executor"] > first["_settle_kill_switch"]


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


def test_marker_convergence_lives_only_in_the_latch_branch():
    source = SERVICE_PY.read_text(encoding="utf-8")
    assert "_settle_legacy_kill_switch" not in source
    assert "kill_switch_reconcile_required" not in source
    tree = ast.parse(source)
    settle = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                  and n.name == "_settle_kill_switch")
    branch = next(n for n in settle.body if isinstance(n, ast.If))
    assert _call_lines(ast.Module(body=branch.body, type_ignores=[]),
                       "clear_for_record_only")
    assert not _call_lines(ast.Module(body=branch.body, type_ignores=[]),
                           "confirm_latched")
    latch = ast.Module(body=branch.orelse, type_ignores=[])
    assert not _call_lines(latch, "clear_for_record_only")
    assert len(_call_lines(latch, "confirm_latched")) == 1
    assert "kill_switch_marker_settled" in ast.get_source_segment(
        source, branch.orelse[0])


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
    wrap(service, "_settle_kill_switch", "settle")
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


# ---- LATCH は印をラッチ側で確定する ----

def _legacy_state(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.update(kill_switch_latched=True)
    gen = store.load().kill_switch_generation
    store._write_marker(gen)
    return store


def _log_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _file_value(store):
    return store._load_unlocked()


def test_latch_confirms_the_marker_on_the_latched_side(tmp_path, monkeypatch):
    store = _legacy_state(tmp_path)
    before = _file_value(store)
    calls = []
    real = StateStore.clear_for_record_only
    monkeypatch.setattr(
        StateStore, "clear_for_record_only",
        lambda self, *a, **k: calls.append(1) or real(self, *a, **k))
    activity = ActivityLog(tmp_path / "a.log")
    service._settle_kill_switch(store, activity, DDPolicy.LATCH)
    assert calls == []
    after = store.load()
    assert after.kill_switch_latched is True
    assert after.kill_switch_generation == before.kill_switch_generation
    assert store.reconcile_marker() is None
    text = _log_text(tmp_path / "a.log")
    assert "kill_switch_marker_settled" in text
    assert "kill_switch_reconcile" not in text
    assert "paper_dd_legacy_latch_cleared" not in text


def test_latch_with_a_marker_over_a_cleared_file_latches_one_generation_up(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.update(kill_switch_latched=True)
    generation = store.load().kill_switch_generation
    store._write_marker(generation)
    store.save(replace(_file_value(store), kill_switch_latched=False))
    assert _file_value(store).kill_switch_latched is False
    service._settle_kill_switch(store, ActivityLog(tmp_path / "a.log"), DDPolicy.LATCH)
    after = store.load()
    assert after.kill_switch_latched is True
    assert after.kill_switch_generation == generation + 1
    assert store.reconcile_marker() is None


def test_latch_settles_an_empty_object_marker(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.update(kill_switch_latched=True)
    store._marker.write_text("{}", encoding="utf-8")
    assert store.reconcile_marker() == {}
    service._settle_kill_switch(store, ActivityLog(tmp_path / "a.log"), DDPolicy.LATCH)
    assert store.load().kill_switch_latched is True
    assert store.reconcile_marker() is None
    assert "kill_switch_marker_settled" in _log_text(tmp_path / "a.log")


def test_latch_settles_an_unreadable_marker(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.update(kill_switch_latched=True)
    store._marker.write_text("not json", encoding="utf-8")
    service._settle_kill_switch(store, ActivityLog(tmp_path / "a.log"), DDPolicy.LATCH)
    assert store.reconcile_marker() is None
    assert store.load().kill_switch_latched is True


def test_latch_settling_twice_does_not_raise_the_generation_again(tmp_path):
    store = StateStore(tmp_path / "state.json")
    store.update(kill_switch_latched=True)
    store._write_marker(store.load().kill_switch_generation)
    store.save(replace(_file_value(store), kill_switch_latched=False))
    activity = ActivityLog(tmp_path / "a.log")
    service._settle_kill_switch(store, activity, DDPolicy.LATCH)
    first = store.load()
    service._settle_kill_switch(store, activity, DDPolicy.LATCH)
    assert store.load() == first


def test_latch_without_marker_is_silent_and_writes_nothing(tmp_path, monkeypatch):
    store = StateStore(tmp_path / "state.json")
    store.update(kill_switch_latched=True)
    raw = (tmp_path / "state.json").read_bytes()
    monkeypatch.setattr(
        StateStore, "clear_for_record_only",
        lambda self, *a, **k: pytest.fail("LATCH で記録のみの収束をしてはならない"))
    monkeypatch.setattr(
        StateStore, "confirm_latched",
        lambda self, *a, **k: pytest.fail("印が無ければ確定しない"))
    activity = ActivityLog(tmp_path / "a.log")
    service._settle_kill_switch(store, activity, DDPolicy.LATCH)
    assert store.load().kill_switch_latched is True
    assert (tmp_path / "state.json").read_bytes() == raw
    assert _log_text(tmp_path / "a.log") == ""


def test_latch_save_failure_fails_the_startup_and_keeps_the_marker(tmp_path, monkeypatch):
    store = _legacy_state(tmp_path)
    store.save(replace(_file_value(store), kill_switch_latched=False))
    monkeypatch.setattr(StateStore, "save",
                        lambda self, *a, **k: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        service._settle_kill_switch(store, ActivityLog(tmp_path / "a.log"), DDPolicy.LATCH)
    assert store.reconcile_marker() is not None
    assert store.load().kill_switch_latched is True
    assert "kill_switch_marker_settled" not in _log_text(tmp_path / "a.log")


def test_latch_marker_unlink_failure_fails_the_startup(tmp_path, monkeypatch):
    store = _legacy_state(tmp_path)
    original = Path.unlink

    def failing(self, *a, **k):
        if str(self).endswith(".reset-in-progress"):
            raise PermissionError("read-only")
        return original(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", failing)
    with pytest.raises(OSError):
        service._settle_kill_switch(store, ActivityLog(tmp_path / "a.log"), DDPolicy.LATCH)
    monkeypatch.setattr(Path, "unlink", original)
    assert store.reconcile_marker() is not None
    assert store.load().kill_switch_latched is True


def test_latch_directory_fsync_failure_after_unlink_is_tolerated(tmp_path, monkeypatch):
    store = _legacy_state(tmp_path)
    real = StateStore._fsync_dir

    def failing_after_unlink(self):
        if self.reconcile_marker() is None:
            raise OSError("fsync")
        return real(self)

    monkeypatch.setattr(StateStore, "_fsync_dir", failing_after_unlink)
    service._settle_kill_switch(store, ActivityLog(tmp_path / "a.log"), DDPolicy.LATCH)
    assert store.reconcile_marker() is None
    assert store.load().kill_switch_latched is True


@pytest.mark.parametrize("damage", ["missing", "broken"])
def test_latch_with_an_unusable_state_file_fails_the_startup(tmp_path, damage):
    seed = StateStore(tmp_path / "state.json")
    seed.update(kill_switch_latched=True)
    seed._write_marker(seed.load().kill_switch_generation)
    store = StateStore(tmp_path / "state.json", must_exist=True)
    path = tmp_path / "state.json"
    if damage == "missing":
        path.unlink()
    else:
        path.write_text("{broken", encoding="utf-8")
    with pytest.raises(Exception):
        service._settle_kill_switch(store, ActivityLog(tmp_path / "a.log"), DDPolicy.LATCH)
    assert store.reconcile_marker() is not None
    assert "kill_switch_marker_settled" not in _log_text(tmp_path / "a.log")
    if damage == "missing":
        assert not path.exists()


def test_latch_activity_failure_is_best_effort(tmp_path):
    store = _legacy_state(tmp_path)

    class _Broken:
        def write(self, *a, **k):
            raise OSError("log full")

    service._settle_kill_switch(store, _Broken(), DDPolicy.LATCH)
    assert store.reconcile_marker() is None
    assert store.load().kill_switch_latched is True


def test_record_only_converges_without_marker_activity(tmp_path):
    store = _legacy_state(tmp_path)
    activity = ActivityLog(tmp_path / "a.log")
    service._settle_kill_switch(store, activity, DDPolicy.RECORD_ONLY)
    assert store.load().kill_switch_latched is False
    assert store.reconcile_marker() is None
    text = _log_text(tmp_path / "a.log")
    assert "paper_dd_legacy_latch_cleared" in text
    assert "kill_switch_marker_settled" not in text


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
    service._settle_kill_switch(store, activity, DDPolicy.RECORD_ONLY)
    text = _log_text(tmp_path / "a.log")
    assert ("paper_dd_legacy_latch_cleared" in text) is noted
    assert store.load().kill_switch_latched is False
    assert store.reconcile_marker() is None
