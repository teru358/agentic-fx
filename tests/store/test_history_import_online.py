"""取込の間も、別 process の書き手 (取引 event・待たない接続・5 秒待つ接続) が落ちない (小さな規模)。"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.store.db import connect, init_db
from agentic_fx.store.history_import import MANUAL_WRITE_KW, SeriesSpec, run_series

UTC = timezone.utc
T0 = datetime(2026, 12, 7, tzinfo=UTC)
ROWS = 60_000


def _rows(n, start=0):
    out = []
    for i in range(start, start + n):
        base = 100.0 + (i % 97) * 0.01
        out.append(("USDJPY", "5m", (T0 + timedelta(minutes=5 * i)).isoformat(),
                    base, base + 0.05, base - 0.05, base + 0.02, 1.0, None))
    return out


def _spec(rows):
    first = datetime.fromisoformat(rows[0][2])
    end = datetime.fromisoformat(rows[-1][2]) + timedelta(minutes=5)
    return SeriesSpec("mt5", "5m", "USDJPY", first, end, end, lambda: rows)


@pytest.mark.parametrize("preloaded", [False, True], ids=["new rows", "unchanged rows"])
def test_writers_in_another_process_lose_no_event_and_the_waiting_one_never_fails(
        tmp_path, preloaded):
    db = tmp_path / "t.db"
    conn = connect(db)
    init_db(conn)
    rows = _rows(ROWS)
    if preloaded:
        run_series(conn, _spec(rows), origin="import")
    stop, out = tmp_path / "stop", tmp_path / "out.json"
    child = subprocess.Popen(
        [sys.executable, "-m", "tests.store.online_writers_child", str(db), str(stop), str(out)],
        stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "ready"
        time.sleep(0.3)
        held = {}
        started = time.monotonic()
        outcome = run_series(conn, _spec(rows), origin="import", **MANUAL_WRITE_KW)
        held["total"] = time.monotonic() - started
        time.sleep(0.3)
    finally:
        stop.write_text("1")
        assert child.wait(timeout=60) == 0
    result = json.loads(out.read_text())
    assert outcome.status == "ok" and held["total"] < MANUAL_WRITE_KW["lease_budget"]
    assert (outcome.inserted, outcome.unchanged) == ((0, ROWS) if preloaded else (ROWS, 0))
    events = result["events"]
    assert events["submitted"] > 0 and events["stored"] == events["submitted"]
    assert all(v == 0 for v in events["counters"].values())
    assert result["wait5"]["failures"] == 0 and result["wait5"]["longest"] < 5.0
    assert result["nowait"]["attempts"] > 0
    conn.close()
