"""改善の 1 回の中で、backtest と最後の検査が同じ固定した入力を読む。"""
from __future__ import annotations

import json
from datetime import timedelta

from agentic_fx.backtest import eval_input
from agentic_fx.core.contracts import FixedClock
from agentic_fx.loops.improve_rpc_ledger import ImproveRpcLedger
from agentic_fx.store import ohlcv

from tests.loops.test_improve_loop_rpc_handlers import (  # noqa: F401
    _NOW, _SAVE_KWARGS, _patch_strategy_lookup)

_BAR = (_NOW - timedelta(days=100)).replace(second=0, microsecond=0)


def _add(conn, at, close=100.0):
    ohlcv.import_history_bars(
        conn, [("USDJPY", "1m", at.isoformat(), close, close, close, close, 1.0, 0.01)],
        source="dukascopy")


def _capturing_replay(monkeypatch, seen):
    def fake(settings, *, history_conn, now, record_fn, **_kw):
        fixed = eval_input.eval_input_of(history_conn)
        count = history_conn.execute("SELECT COUNT(*) FROM ohlcv_history").fetchone()[0]
        seen.append((fixed.snapshot_id, now, count))
        record_fn({**_SAVE_KWARGS, "snapshot_id": fixed.snapshot_id,
                   "inputs_json": '{"settings":"secret"}'})
        return dict(_SAVE_KWARGS["metrics"])

    monkeypatch.setattr("agentic_fx.loops.improve_loop.holdout.run_in_sample", fake)


def test_a_change_between_two_backtests_is_not_seen_and_the_time_is_fixed(
        loop_min, conn, tmp_path, monkeypatch, replayed_proposals):
    _patch_strategy_lookup(monkeypatch)
    seen = []
    _capturing_replay(monkeypatch, seen)
    _add(conn, _BAR)
    fixed = eval_input.capture(conn, eval_now=_NOW)
    staging = tmp_path / "staging" / "myst"
    staging.mkdir(parents=True)
    ledger = ImproveRpcLedger(rpc_timeout_sec_by_kind={})
    handlers = loop_min._build_rpc_handlers(
        ledger, staging_dir=staging.parent, eval_input=fixed)
    handlers["run_backtest"]({"name": "myst", "pair": "USDJPY"})
    _add(conn, _BAR + timedelta(minutes=1))
    loop_min._clock = FixedClock(_NOW + timedelta(hours=3))
    (staging / "plugin.py").write_bytes(b"def evaluate(*args): return 1\n")
    reply = handlers["run_backtest"]({"name": "myst", "pair": "USDJPY"})

    assert seen == [(fixed.snapshot_id, _NOW, 1)] * 2
    # 写しの id と入力は台帳に残り、agent への応答には出ない
    assert reply.save_kwargs["inputs_json"]
    assert "inputs_json" not in reply and "snapshot_id" not in reply
    assert "secret" not in json.dumps(dict(reply))
    fixed.release()


def test_the_ledger_rows_keep_the_snapshot_and_the_inputs(loop_min, conn):
    ledger_entry = {"kind": "run_backtest", "params": {}, "trial_count": 1,
                    "opaque_ref": "r", "result_summary": {
                        **_SAVE_KWARGS, "snapshot_id": 7, "inputs_json": "{}"}}
    loop_min._persist_ledger_rows(
        conn, ledger_entries=[ledger_entry], now=_NOW, mission_id=1,
        mission_outcome="approval")
    row = conn.execute("SELECT snapshot_id, inputs_json FROM backtest_runs").fetchone()
    assert tuple(row) == (7, "{}")


def test_prepare_fixes_the_input_once_and_the_end_of_the_mission_releases_it(
        loop_no_seam, clock):
    loop, db_path = loop_no_seam
    loop._settings = loop._settings.model_copy(update={
        "backtest": loop._settings.backtest.model_copy(update={"eval_source": "dukascopy"})})
    _mission, ctx, _runner = loop.prepare(slot_key=None, now=clock.now())
    fixed = ctx.eval_input
    assert fixed.eval_now == clock.now() and fixed.db_path.exists()
    loop.compensate_launch_failure(ctx=ctx, now=clock.now())
    assert not fixed.directory.exists()
