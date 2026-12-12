"""状態ファイルの故障・回復の通知 (`service_health_changed` / `app_state`)。

毎周期の sweep が「観測値」と「app_state の最新の永続 event」を比べ、食い違うときだけ 1 件出す。"""
from __future__ import annotations

import json
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from agentic_fx.core.app_state_health import AppStateHealth
from agentic_fx.core.paper_dd import PaperDDHealth
from agentic_fx.ops import events as events_mod
from agentic_fx.ops import service as service_mod
from agentic_fx.ops.contracts import Principal
from agentic_fx.ops.events import EventStore
from agentic_fx.store.state import AppState, StateStore


@pytest.fixture(autouse=True)
def _fresh_backfill_flag(monkeypatch):
    monkeypatch.setattr(service_mod, "_backfill_skip_logged", False)


@pytest.fixture
def rig(ops_env):
    store = StateStore(ops_env.state._path, must_exist=True)
    store.save(AppState(initialized=True))
    health = AppStateHealth(store)
    service = ops_env.service(state_store=store, app_state_health=health,
                              paper_dd_health=PaperDDHealth(threading.RLock()))
    return SimpleNamespace(env=ops_env, store=store, health=health, service=service,
                           conn=ops_env.conn)


def _sweep(rig, service=None):
    (service or rig.service).emit_pending_notices(improve_enabled=False)


def _codes(conn):
    out = []
    for row in conn.execute("SELECT fields_json FROM ops_events WHERE code='service_health_changed' "
                            "ORDER BY id"):
        fields = json.loads(row["fields_json"])
        if fields["component_code"] == "app_state":
            out.append(fields["health_code"])
    return out


def _break(rig, how="missing"):
    if how == "missing":
        rig.store._path.unlink()
    else:
        rig.store._path.write_text("{", encoding="utf-8")
    rig.health.observe()


def _restore(rig):
    rig.store.save(AppState(initialized=True))
    rig.health.observe()


def test_an_unobserved_health_emits_nothing(rig):
    _sweep(rig)
    assert rig.health.value == "unobserved"
    assert _codes(rig.conn) == []


def test_the_first_ok_observation_emits_nothing(rig):
    rig.health.observe()
    _sweep(rig)
    assert _codes(rig.conn) == []


def test_one_failure_gives_one_failed_and_recovery_gives_one_ok(rig):
    rig.health.observe()
    _break(rig)
    for _ in range(3):
        _sweep(rig)
    assert _codes(rig.conn) == ["failed"]
    _restore(rig)
    for _ in range(3):
        _sweep(rig)
    assert _codes(rig.conn) == ["failed", "ok"]


def test_missing_turning_unreadable_is_not_a_new_failure(rig):
    rig.health.observe()
    _break(rig, "missing")
    _sweep(rig)
    _break(rig, "unreadable")
    _sweep(rig)
    assert rig.health.value == "unreadable"
    assert _codes(rig.conn) == ["failed"]


def test_a_failure_that_comes_back_before_the_next_sweep_emits_nothing(rig):
    rig.health.observe()
    _break(rig)
    _restore(rig)
    _sweep(rig)
    assert _codes(rig.conn) == []


def test_a_relapse_before_the_recovery_event_is_not_a_second_failed(rig):
    rig.health.observe()
    _break(rig)
    _sweep(rig)
    _restore(rig)
    _break(rig)
    _sweep(rig)
    assert _codes(rig.conn) == ["failed"]


def test_the_event_has_the_component_word_and_a_valid_schema(rig):
    rig.health.observe()
    _break(rig)
    _sweep(rig)
    row = rig.conn.execute("SELECT ref,fields_json FROM ops_events "
                           "WHERE code='service_health_changed'").fetchone()
    fields = json.loads(row["fields_json"])
    assert fields == {"component_code": "app_state", "health_code": "failed"}
    events_mod.validate_fields("service_health_changed", fields, row["ref"])


def test_an_insert_failure_is_retried_on_the_next_sweep(rig, monkeypatch):
    rig.health.observe()
    _break(rig)
    real = EventStore.emit_best_effort
    calls = {"n": 0}

    def flaky(self, *args, **kwargs):
        calls["n"] += 1
        return None if calls["n"] == 1 else real(self, *args, **kwargs)

    monkeypatch.setattr(EventStore, "emit_best_effort", flaky)
    _sweep(rig)
    assert _codes(rig.conn) == []
    _sweep(rig)
    assert _codes(rig.conn) == ["failed"]
    _sweep(rig)
    assert _codes(rig.conn) == ["failed"]


def test_a_recovery_insert_failure_is_also_retried(rig, monkeypatch):
    rig.health.observe()
    _break(rig)
    _sweep(rig)
    _restore(rig)
    real = EventStore.emit_best_effort
    calls = {"n": 0}

    def flaky(self, *args, **kwargs):
        calls["n"] += 1
        return None if calls["n"] == 1 else real(self, *args, **kwargs)

    monkeypatch.setattr(EventStore, "emit_best_effort", flaky)
    _sweep(rig)
    assert _codes(rig.conn) == ["failed"]
    _sweep(rig)
    assert _codes(rig.conn) == ["failed", "ok"]


def test_a_restart_during_the_failure_gives_one_recovery_and_no_second_failed(rig):
    rig.health.observe()
    _break(rig)
    _sweep(rig)
    restarted_health = AppStateHealth(rig.store)
    restarted = rig.env.service(state_store=rig.store, app_state_health=restarted_health)
    restarted_health.observe()
    assert restarted_health.value == "missing"
    _sweep(rig, restarted)
    assert _codes(rig.conn) == ["failed"]
    rig.store.save(AppState(initialized=True))
    restarted_health.observe()
    _sweep(rig, restarted)
    _sweep(rig, restarted)
    assert _codes(rig.conn) == ["failed", "ok"]


def test_an_unreadable_latest_event_skips_the_period_and_does_not_assume_none(rig, monkeypatch):
    rig.health.observe()
    _break(rig)
    monkeypatch.setattr(events_mod, "last_app_state_health",
                        lambda conn: (_ for _ in ()).throw(sqlite3.OperationalError("down")))
    _sweep(rig)
    assert _codes(rig.conn) == []


def test_a_failed_latest_read_does_not_emit_a_duplicate_after_it_recovers(rig, monkeypatch):
    rig.health.observe()
    _break(rig)
    _sweep(rig)
    real = events_mod.last_app_state_health
    monkeypatch.setattr(events_mod, "last_app_state_health",
                        lambda conn: (_ for _ in ()).throw(sqlite3.OperationalError("down")))
    _sweep(rig)
    monkeypatch.setattr(events_mod, "last_app_state_health", real)
    _sweep(rig)
    assert _codes(rig.conn) == ["failed"]


def test_status_reads_and_shell_sweeps_do_not_add_events(rig):
    rig.health.observe()
    _break(rig)
    _sweep(rig)
    for _ in range(3):
        rig.service.status(Principal.OPS_WEB)
        rig.service.emit_pending_guard_notices()
    assert _codes(rig.conn) == ["failed"]
    assert rig.health.value == "missing"


def test_an_ops_service_without_the_health_emits_nothing(rig):
    plain = rig.env.service(state_store=rig.store)
    rig.health.observe()
    _break(rig)
    _sweep(rig, plain)
    assert _codes(rig.conn) == []


def test_the_kill_switch_sweep_is_skipped_while_the_state_is_unavailable(rig, monkeypatch):
    rig.health.observe()
    _break(rig)
    calls = []
    monkeypatch.setattr(type(rig.service), "_guard_notices_in_lane",
                        lambda self, *a, **k: calls.append(1) or 0)
    _sweep(rig)
    assert calls == []
    _restore(rig)
    _sweep(rig)
    assert calls == [1]


def test_the_guard_sweep_runs_while_unobserved_and_ok(rig, monkeypatch):
    calls = []
    monkeypatch.setattr(type(rig.service), "_guard_notices_in_lane",
                        lambda self, *a, **k: calls.append(1) or 0)
    _sweep(rig)
    rig.health.observe()
    _sweep(rig)
    assert calls == [1, 1]


def test_a_failure_in_this_step_does_not_stop_the_other_notice_steps(rig, monkeypatch):
    rig.health.observe()
    _break(rig)
    monkeypatch.setattr(events_mod, "last_app_state_health",
                        lambda conn: (_ for _ in ()).throw(RuntimeError("x")))
    seen = []
    monkeypatch.setattr(type(rig.service), "_paper_dd_health_notices_in_lane",
                        lambda self: seen.append(1))
    _sweep(rig)
    assert seen == [1]
