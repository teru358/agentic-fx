"""改善の経路が作る承認の依頼は、同じ transaction で書いた評価の行の番号を持ち、
in-sample の提案をその番号に残す。"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from agentic_fx.store import strategy_proposals

NOW = datetime(2026, 8, 22, tzinfo=timezone.utc)
PERIOD = (datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 2, 1, tzinfo=timezone.utc))


def _row(scope: str, *, variant: str | None = None) -> dict:
    row = {"scope": scope, "plugin_ref": "plugins/myst", "content_hash": "h1",
           "kind": "strategy", "pair": "USDJPY", "timeframe": "1h", "source": "dukascopy",
           "base_interval": "1m", "params": {}, "period": PERIOD, "metrics": {"pf": 1.1},
           "settings_hash": "s", "core_commit": "c", "initial_balance": 10000.0, "now": NOW}
    if variant:
        row["variant"] = variant
    return row


def test_finalize_success_binds_the_gate_rows_to_the_payload(
        loop_min, conn, mission_and_run_fixture):
    mission_id, run_id, backlog_id = mission_and_run_fixture
    gate_rows = (_row("in_sample"), _row("holdout_gate"),
                 _row("in_sample", variant="no_strategy"),
                 _row("in_sample", variant="baseline"))
    loop_min._finalize_success(
        conn, mission_id=mission_id, run_id=run_id, backlog_id=backlog_id, slot_key=None,
        approval_payload={"name": "myst", "kind": "strategy", "content_hash": "h1",
                          "artifact_hash": "a1"},
        now=NOW, gate_rows=gate_rows,
        proposals=(("USDJPY", 100, 1), ("USDJPY", 200, -1)))

    payload = json.loads(conn.execute(
        "SELECT payload_json FROM approval_requests ORDER BY id DESC LIMIT 1").fetchone()[0])
    ids = {(r["scope"], r["variant"]): r["id"]
           for r in conn.execute("SELECT id, scope, variant FROM backtest_runs")}
    assert payload["run_ids"] == {
        "in_sample": {"USDJPY": ids[("in_sample", "candidate")]},
        "holdout": {"USDJPY": ids[("holdout_gate", "candidate")]}}
    in_sample_id = ids[("in_sample", "candidate")]
    assert strategy_proposals.load(conn, in_sample_id) == [(100, 1), (200, -1)]
    state = conn.execute("SELECT proposals_state, proposals_count FROM backtest_runs "
                         "WHERE id=?", (in_sample_id,)).fetchone()
    assert tuple(state) == ("recorded", 2)
    assert conn.execute("SELECT count(*) FROM strategy_proposals").fetchone()[0] == 1
