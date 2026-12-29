"""承認 payload の `excess` を作る関数。"""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone

import numpy as np
import pytest

from agentic_fx.plugin import excess_payload
from agentic_fx.store import backtest_runs
from agentic_fx.store.db import connect, init_db
from tests.excess_support import DIRECTIONS, EXCESS

NOW = datetime(2026, 8, 20, 3, 0, tzinfo=timezone.utc)


def _row(content_hash, *, scope="in_sample", pair="USDJPY", timeframe="1h",
         variant="candidate", kind="strategy", mission_outcome="approval"):
    return dict(
        scope=scope, plugin_ref="plugins/x", content_hash=content_hash, kind=kind,
        pair=pair, timeframe=timeframe, source="mt5", base_interval="5m",
        period=(NOW, NOW), metrics={}, settings_hash="s", core_commit="c",
        initial_balance=1.0, now=NOW, variant=variant,
        mission_outcome=mission_outcome)


@pytest.fixture
def conn(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


def _build(conn, **kw):
    args = dict(excess=EXCESS, directions=DIRECTIONS, pairs=["USDJPY"],
                timeframe="1h", content_hash="me")
    args.update(kw)
    return excess_payload.build(conn, **args)


def test_counts_distinct_in_sample_versions_of_the_same_pair_and_timeframe(conn):
    for row in (
            _row("a"), _row("a"), _row("b", mission_outcome=None),
            _row("holdout", scope="holdout_gate"), _row("other_pair", pair="EURUSD"),
            _row("other_tf", timeframe="15m"), _row("base", variant="baseline"),
            _row("none", variant="no_strategy"), _row("ind", kind="indicator"),
            _row("again", mission_outcome="reevaluation")):
        backtest_runs.save_harness_run(conn, **row)
    built = _build(conn)
    assert built["tried_versions"] == {"USDJPY": 3}   # a, b, 自分


def test_the_count_does_not_depend_on_whether_the_rows_are_written_yet(conn):
    pending = [_row("me"), _row("trial"), _row("h", scope="holdout_gate")]
    before = _build(conn, pending_rows=pending)["tried_versions"]
    for row in pending:
        backtest_runs.save_harness_run(conn, **row)
    assert _build(conn, pending_rows=pending)["tried_versions"] == before
    assert _build(conn)["tried_versions"] == before == {"USDJPY": 2}


def test_carries_the_result_declaration_and_thresholds(conn):
    built = _build(conn)
    assert built["rules"] == 1
    for key in ("value", "interval", "scored", "reason", "by_direction",
                "spread_filled_share"):
        assert built[key] == EXCESS[key], key
    assert EXCESS["limits"].items() <= built["limits"].items()
    assert built["limits"]["max_failing_value"] == 0
    assert built["declared"] == DIRECTIONS["declared"]
    assert built["direction_proposals"] == DIRECTIONS["proposals"]
    assert built["findings"] == DIRECTIONS["findings"]
    assert built["limits"]["min_direction_proposals"] == 10


def test_nothing_measured_gives_no_key(conn):
    assert _build(conn, excess=None, directions=None) is None


def test_numpy_and_non_finite_values_are_made_json_safe(conn):
    built = _build(conn, excess={
        **EXCESS, "value": np.float64(0.25), "scored": np.int64(40),
        "interval": (np.float64(float("nan")), 0.3),
        "unscorable_share": float("inf"), "x": np.bool_(True)})
    json.dumps(built, allow_nan=False)
    assert built["value"] == 0.25 and type(built["value"]) is float
    assert built["interval"] == [None, 0.3]
    assert built["unscorable_share"] is None and built["x"] is True
