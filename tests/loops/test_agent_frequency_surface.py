"""評価した日数と月ごとの取引数は agent の面に出さない (期間の長さが分かる)。保存する側には残す。"""
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentic_fx.backtest import holdout
from agentic_fx.backtest.runner import BacktestResult
from agentic_fx.config import load_settings
from agentic_fx.loops import improve_run_summary as rs
from agentic_fx.loops.improve_rpc_ledger import ImproveRpcLedger
from agentic_fx.store import backtest_runs, candidate_archives, ohlcv
from agentic_fx.store.db import connect_readonly
from agentic_fx.tools.improve_rpc_tools import build_improve_rpc_tooldefs
from tests.loops.test_improve_loop_rpc_handlers import _NOW, _patch_strategy_lookup

KEYS = ("eval_days", "month_blocks", "month_blocks_active", "month_blocks_peak")


def _assert_clean(value):
    text = json.dumps(value)
    assert not [key for key in (*KEYS, "eval_bars") if key in text], text


def test_agent_replies_and_records_do_not_carry_the_period_length(
        loop_full, conn, tmp_path, monkeypatch):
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
            [], [(_NOW.isoformat(), 1e6)], kw["start"], kw["end"], "dukascopy", False,
            first_decision_at=kw["end"] - timedelta(days=90), eval_bars=600,
            account_currency="JPY"))
    staging_dir = tmp_path / "staging" / "7"
    (staging_dir / "myst").mkdir(parents=True)
    ledger = ImproveRpcLedger(rpc_timeout_sec_by_kind={"run_backtest": 600.0})
    handlers = loop_full._build_rpc_handlers(ledger, staging_dir=staging_dir)
    tools = {t.name: t for t in build_improve_rpc_tooldefs(
        ledger=ledger, run_backtest_handler=handlers["run_backtest"],
        analyze_corr_handler=handlers["analyze_corr"])}

    out = tools["run_backtest"].func(name="myst", pair="USDJPY")

    assert out["metrics"]["trades"] == 0
    _assert_clean(out)
    ledger.freeze()
    summary = ledger.entries()[0]["result_summary"]
    _assert_clean(json.loads((Path(summary["archive_tmp"]) / "meta.json").read_text())["metrics"])
    # 台帳 (永続化の材料) は持つ
    assert [summary["metrics"][key] for key in KEYS] == [90, 3, 0, 0]

    loop_full._publish_archives(
        conn, ctx=SimpleNamespace(ledger=ledger, mission_id=7), now=_NOW,
        mission_outcome="approval")
    (row,) = candidate_archives.list_by_mission(conn, 7)
    _assert_clean(row["metrics"])


def _metrics():
    return {"trades": 36, "pf": 1.2, "avg_r": 0.1, "max_drawdown": 0.1, "evaluable": True,
            "eval_bars": 600, "eval_days": 90, "month_blocks": 3, "month_blocks_active": 3,
            "month_blocks_peak": 20}


def test_the_stored_views_for_agents_drop_the_period_length():
    shown = backtest_runs._filter_metrics(_metrics())
    assert shown["trades"] == 36
    assert not set(KEYS) & set(shown)


def test_the_improve_run_summary_drops_the_period_length():
    settings = load_settings(Path(__file__).resolve().parents[2]
                             / "config" / "settings.yaml.example")
    floor = rs.floor_material(settings, in_sample={"USDJPY": _metrics()},
                              holdout={"USDJPY": _metrics()})
    items = rs.prepare(rs.SummaryMaterial(floor=floor), rs.PLAN_GATE_FAILED,
                       allowed_pairs=("USDJPY",)).items
    assert items["floor"]
    _assert_clean({key: value for key, value in items.items()})
