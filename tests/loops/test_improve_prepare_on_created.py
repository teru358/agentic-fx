"""`prepare` の `on_created` は mission の作成と同じ transaction で呼ばれる。"""
from __future__ import annotations

import pytest

from agentic_fx.store.db import connect


def test_a_failing_hook_leaves_no_mission(loop_no_seam, clock):
    loop, db_path = loop_no_seam
    seen = []

    def hook(conn, mission_id):
        seen.append((conn.in_transaction, mission_id))
        raise RuntimeError("cannot record the run")

    with pytest.raises(RuntimeError, match="cannot record the run"):
        loop.prepare(slot_key=None, now=clock.now(), on_created=hook)

    conn = connect(db_path)
    assert seen and seen[0][0] is True
    assert conn.execute("SELECT COUNT(*) FROM missions").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM improvement_runs").fetchone()[0] == 0
    conn.close()
