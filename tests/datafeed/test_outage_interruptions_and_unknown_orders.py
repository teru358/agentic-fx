from __future__ import annotations

from datetime import timedelta, timezone

import pytest

from agentic_fx.datafeed.outage import OutageStateMachine
from tests.datafeed.test_outage_observe_inspect import GRACE, KEY, SRC, WIDTHS, _at, _bars, _contacts, _ok, _order, _rig, _state

UTC = timezone.utc


def _restart(conn, **kw):
    return OutageStateMachine(conn, hard_keys=frozenset({KEY}), interval_widths=WIDTHS,
                              grace=GRACE, storage_source=SRC, **kw)


# ---- 観測の中断: 保存した停滞の起点が無い ready ----------------------------------


@pytest.mark.parametrize("grace", [0, 1800])
@pytest.mark.parametrize("position", [False, True])
def test_a_short_restart_of_a_ready_machine_does_not_stop(tmp_path, grace, position):
    conn, machine = _rig(tmp_path)
    _state(conn, machine, "ready", observed=_at(10, 0), updated=_at(10, 3), epoch=3)
    if position:
        _order(conn)
    _bars(conn, _at(10, 1), _at(10, 2))
    restarted = _restart(conn)
    assert restarted.observe(_at(10, 4), _ok()) == "ready"


# ---- 読めない注文は SQL の絞込みで落とさない ------------------------------------


def test_an_order_with_an_unreadable_time_adds_no_contact_reference(tmp_path):
    conn, machine = _rig(tmp_path)
    _state(conn, machine, "stopped", observed=_at(10, 0), updated=_at(10, 41))
    oid = _order(conn, status="closed", created=_at(10, 0) - timedelta(days=10),
                 closed_at=_at(10, 0) - timedelta(days=9))
    conn.execute("UPDATE orders SET created_at='garbage' WHERE id=?", (oid,))
    conn.commit()
    _bars(conn, _at(10, 1), _at(10, 40))
    machine.observe(_at(10, 42), _ok())
    assert _contacts(conn) == []
    assert machine.state == "ready"


# ---- Q と期限超過の同時成立 -------------------------------------------------------


# ---- 起動待ちの案内 --------------------------------------------------------------


def test_the_snapshot_of_a_waiting_machine_matches_the_gate(tmp_path):
    conn, machine = _rig(tmp_path, startup_recovery=True)
    _state(conn, machine, "ready", epoch=2)
    snap = machine.guidance_snapshot(_at(10, 0), conn=conn)
    assert (snap["state"], snap["phase"]) == ("stopped", "starting")
    assert machine.state == "stopped"
