from datetime import timedelta

import pytest
from agentic_fx.datafeed.outage import unknown_guidance
from tests.datafeed.test_outage_transitions import _rig, _fresh, _report, KEY, NOW


def test_snapshot_never_writes_and_ready_does_not_read_orders(tmp_path, monkeypatch):
    conn, machine = _rig(tmp_path)
    monkeypatch.setattr("agentic_fx.store.orders.list_by_status", lambda *a: pytest.fail("status must not count orders"))
    info = machine.guidance_snapshot(NOW)
    assert info["phase"] == "ready" and info["next_action"] == "none"
    assert conn.execute("SELECT count(*) FROM datafeed_outage_state").fetchone()[0] == 0


@pytest.mark.parametrize("failed,startup,phase", [(False, True, "starting"), (True, False, "stopped"), (True, True, "stopped")])
def test_snapshot_matches_effective_gate(tmp_path, failed, startup, phase):
    conn, machine = _rig(tmp_path, startup_recovery=startup)
    machine._observe_failed = failed
    info = machine.guidance_snapshot(NOW)
    assert info["state"] == "stopped" and info["phase"] == phase
    assert info["next_action"] == "wait_recovery"


def test_snapshot_exposes_current_problems_and_omits_retired_fields(tmp_path):
    conn, machine = _rig(tmp_path)
    _fresh(conn, NOW)
    machine.observe(NOW, _report(empty=(KEY,)))
    info = machine.guidance_snapshot(NOW)
    assert info["problems"] == [{"pair": "USDJPY", "interval": "1m", "reason": "empty"}]
    assert info["stopped_since"] == NOW.isoformat()
    assert not any(k.startswith("resume_") for k in info)
    assert not ({"contacts", "unprocessed_positions", "auto_resume_possible"} & info.keys())


def test_unreadable_row_returns_shared_unknown(tmp_path, monkeypatch):
    conn, machine = _rig(tmp_path)
    monkeypatch.setattr(machine, "_load_row", lambda **kw: (_ for _ in ()).throw(RuntimeError()))
    assert machine.guidance_snapshot(NOW) == unknown_guidance()


def test_the_stop_origin_is_not_shown_once_it_is_ready_again(tmp_path):
    conn, machine = _rig(tmp_path)
    machine.observe(NOW, _report(ok=(), failed=(KEY,)))
    assert machine.guidance_snapshot(NOW)["stopped_since"] == NOW.isoformat()
    later = NOW + timedelta(minutes=1)
    _fresh(conn, later)
    assert machine.observe(later, _report()) == "ready"
    assert machine.guidance_snapshot(later)["stopped_since"] is None
