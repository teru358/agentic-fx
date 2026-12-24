"""実際の bless・disable の経路が残す行から、決定の通知が 1 回ずつ出る。"""
from __future__ import annotations

from datetime import datetime, timezone

from agentic_fx.ops import decision_notices
from agentic_fx.ops.events import EventStore
from agentic_fx.plugin import deploy_disable, switch
from tests.plugin.test_switch_floor_modes import (  # noqa: F401
    NOW, _fake_pytest_ok, _ok_gate, _write_strategy_candidate, env)


def test_bless_then_disable_with_revoke(env, monkeypatch):
    _root, plugins_dir, conn, settings = env
    _write_strategy_candidate(plugins_dir / "_human" / "st")
    monkeypatch.setattr(switch, "run_gate_pytest", _fake_pytest_ok)
    monkeypatch.setattr(
        "agentic_fx.plugin.strategy_gate.evaluate_strategy_adoption_gate", _ok_gate)
    events = EventStore(conn, wall_clock=lambda: datetime.now(timezone.utc))
    assert decision_notices.sweep(conn, events, NOW) == 0

    approval_id = switch.bless_candidate(
        conn, name="st", human_dir=plugins_dir / "_human" / "st", settings=settings,
        now=NOW, decided_by="human_cli")
    assert decision_notices.sweep(conn, events, NOW) == 1
    assert decision_notices.sweep(conn, events, NOW) == 0

    deploy_disable.disable_plugin(conn, plugins_dir, "st", revoke=True, force=False, now=NOW,
                                  settings=settings)
    assert decision_notices.sweep(conn, events, NOW) == 1
    assert decision_notices.sweep(conn, events, NOW) == 0

    first, second = events.poll(after=0, limit=10).events
    assert (first["ref"], first["fields"]["state"]) == (f"approval:{approval_id}", "approved")
    assert second["code"] == "plugin_deploy_changed"
    assert (second["fields"]["action"], second["fields"]["plugin"],
            second["fields"]["revoked"]) == ("disabled", "st", 1)
