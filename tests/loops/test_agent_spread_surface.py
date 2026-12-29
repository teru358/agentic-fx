"""spread の件数・時刻・設定値は agent の面に出さない。保存する側には残す。"""
import json
from pathlib import Path
from types import SimpleNamespace

from agentic_fx.backtest import holdout
from agentic_fx.backtest.runner import BacktestResult
from agentic_fx.loops.improve_rpc_ledger import ImproveRpcLedger
from agentic_fx.store import candidate_archives, ohlcv
from agentic_fx.store.db import connect_readonly
from agentic_fx.tools.improve_rpc_tools import _strip_forbidden, build_improve_rpc_tooldefs
from tests.loops.test_improve_loop_rpc_handlers import _NOW, _patch_strategy_lookup

SPREAD = {
    "spread_fallback_bars": 600, "spread_configured_bars": 1, "spread_observed_bars": 3,
    "spread_fallback_runs": 1, "spread_configured_pips": 1.0,
    "spread_fallback_first_at": "2026-01-03T12:00:00+00:00",
    "spread_fallback_last_at": "2026-01-03T21:59:00+00:00",
}


def _assert_clean(metrics):
    assert metrics["fallback_spread_used"] is True
    assert not [k for k in metrics if k.startswith("spread_")], metrics
    assert "eval_bars" not in metrics


def test_run_backtest_reply_archive_and_candidate_rows_carry_no_spread_details(
        loop_full, conn, tmp_path, monkeypatch):
    # handler は読み取り用の接続を閉じるので、共有の接続と分ける
    monkeypatch.setattr(loop_full, "_db_readonly_conn_factory",
                        lambda: connect_readonly(tmp_path / "t.db"))
    _patch_strategy_lookup(monkeypatch)
    ohlcv.import_history_bars(
        conn, [("USDJPY", "1m", "2025-01-02T00:00:00+00:00", 1, 1, 1, 1, 0, None)],
        source="dukascopy")
    monkeypatch.setattr(holdout, "core_commit", lambda: "test")
    monkeypatch.setattr(
        holdout, "run_replay",
        lambda settings, **kw: BacktestResult(
            [], [(_NOW.isoformat(), 1e6)], kw["start"], kw["end"], "dukascopy", True,
            spread_metrics=dict(SPREAD), eval_bars=600, account_currency="JPY"))
    # 本番と同じく staging の名前は mission id (写しの移動先が同じ親になる)
    staging_dir = tmp_path / "staging" / "7"
    (staging_dir / "myst").mkdir(parents=True)
    ledger = ImproveRpcLedger(rpc_timeout_sec_by_kind={"run_backtest": 600.0})
    handlers = loop_full._build_rpc_handlers(ledger, staging_dir=staging_dir)
    tools = {t.name: t for t in build_improve_rpc_tooldefs(
        ledger=ledger, run_backtest_handler=handlers["run_backtest"],
        analyze_corr_handler=handlers["analyze_corr"])}

    out = tools["run_backtest"].func(name="myst", pair="USDJPY")

    _assert_clean(out["metrics"])
    assert "2026-01-03" not in json.dumps(out)
    ledger.freeze()
    summary = ledger.entries()[0]["result_summary"]
    meta = json.loads((Path(summary["archive_tmp"]) / "meta.json").read_text())
    _assert_clean(meta["metrics"])
    # 台帳 (永続化の材料) は全部を持つ
    for key, value in SPREAD.items():
        assert summary["metrics"][key] == value

    loop_full._publish_archives(
        conn, ctx=SimpleNamespace(ledger=ledger, mission_id=7), now=_NOW,
        mission_outcome="approval")
    (row,) = candidate_archives.list_by_mission(conn, 7)
    _assert_clean(row["metrics"])


def test_the_tool_layer_also_drops_the_fallback_times():
    assert _strip_forbidden({"metrics": dict(SPREAD)})["metrics"].keys() == {
        key for key in SPREAD if not key.endswith("_at")}
