"""実の再生と gate が作る承認に期間と偏りが載ること。改善の監理の読み出しには出さないこと。"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

from agentic_fx.activity import ActivityLog
from agentic_fx.core.contracts import FixedClock
from agentic_fx.commands import Commands
from agentic_fx.core.paper_broker import PaperBroker
from agentic_fx.core.health_latch import HealthLatch
from agentic_fx.ops import client, mcp_confirm, mcp_server
from agentic_fx.plugin import switch
from agentic_fx.store.db import connect
from agentic_fx.store.state import StateStore
from tests.plugin.candidate_try_world import NOW, TWO_PAIR_CONFIG, TryWorld, scaled_py
from tests.plugin.test_switch_floor_modes import _fake_pytest_ok

from .conftest import OPERATOR, MonoClock, OpsEnv, WallClock
from .test_supervise_improve import SUP, _Env

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "afx-ops"))

from afx_ops.gate import render  # noqa: E402
from afx_ops.gate.state import ApprovalRecord  # noqa: E402
from afx_ops.web import render as web  # noqa: E402

KEYS = ("eval_days", "month_blocks", "month_blocks_active", "month_blocks_peak")


def test_a_real_gate_run_carries_the_keys_to_the_approval_detail(tmp_path, monkeypatch):
    monkeypatch.setattr(switch, "run_gate_pytest", _fake_pytest_ok)
    world = TryWorld(tmp_path)
    world.candidate(py=scaled_py(), config=TWO_PAIR_CONFIG)
    approval_id = switch.submit_candidate(
        world.conn, name="cand", staging_dir=world.plugins / "_human",
        candidate_origin="human", mission_id=None, backlog_id=None,
        settings=world.settings, now=NOW)
    payload = json.loads(world.conn.execute(
        "SELECT payload_json FROM approval_requests WHERE id=?", (approval_id,)).fetchone()[0])
    for pair in ("USDJPY", "EURUSD"):
        assert all(type(payload["metrics"][pair][key]) is int for key in KEYS), payload["metrics"]

    ops = OpsEnv(root=world.root, db_path=world.db_path, conn=world.conn,
                 plugins_root=world.plugins, state=StateStore(world.root / "data" / "s.json"),
                 wall=WallClock(), mono=MonoClock(),
                 policy_path=world.root / "policy" / "directives.md",
                 activity_path=world.root / "logs" / "activity.log", settings=world.settings)
    service = ops.service()
    try:
        detail = service.approval_detail(OPERATOR, approval_id)
    finally:
        service.shutdown(join_timeout=2.0)
        world.conn.close()
    assert (detail["eval_timeframe"], detail["base_interval"]) == ("1h", "5m")
    assert all(type(detail["in_sample"][pair][key]) is int
               for pair in ("USDJPY", "EURUSD") for key in (*KEYS, "eval_bars"))
    rows = detail["change"]["performance"]["in_sample"]
    assert [row["pair"] for row in rows] == ["USDJPY", "EURUSD"]
    assert all(type(row[key]) is int for row in rows for key in (*KEYS, "eval_bars"))
    assert detail["change"]["performance"]["holdout"] == []
    _assert_human_surfaces(tmp_path, world, detail, approval_id)


def _assert_human_surfaces(tmp_path, world, detail, approval_id):
    """同じ承認の詳細を、Discord・web・端末・対話シェル・確認画面に通す。"""
    sent = json.loads(json.dumps(detail))
    record = ApprovalRecord(approval_id=approval_id, message_id=101, guild_id=12345678901234567,
                            channel_id=12345678901234568, payload_sha256="a" * 64,
                            display_generation=1, state="fresh")
    card = render.render_approval(record, sent).replace("\\", "")
    assert "成績 (in-sample) 1h 足で判断 (再生は 5m 足):" in card and "月に" in card
    page = web.render_approval(sent, None, "result").decode("utf-8")
    change_page = web.render_approval(
        sent, {"change": sent["change"], "claims": {}, "diff": {"files": [], "omitted_lines": 0}},
        "result").decode("utf-8")
    for body in (page, change_page):
        assert "1h 足で判断 (再生は 5m 足)" in body and "月に" in body and "USDJPY" in body

    terminal = client.format_approval_detail(sent)
    conn = connect(world.db_path)
    shell = Commands(
        conn=conn, state_store=StateStore(tmp_path / "shell.json"),
        broker=PaperBroker(conn, world.settings, FixedClock(NOW)), trade_loop=MagicMock(),
        activity=ActivityLog(tmp_path / "shell.log"), log_dir=tmp_path, clock=FixedClock(NOW),
        health_latch=HealthLatch())._approval_detail(approval_id)
    conn.close()
    question = mcp_confirm.build_question(approval_id, sent, wide=True)
    screens = " ".join(question.screens)
    for body in (terminal, shell, screens):
        assert "1h 足で判断 (再生は 5m 足)" in body
        assert "in_sample USDJPY:" in body and "in_sample EURUSD:" in body and "月に" in body


def test_the_improve_supervision_reads_do_not_carry_the_period_length(ops_env):
    """`afx_improve` が返す指示の状態と履歴。"""
    from agentic_fx import improve_notice_codes as codes

    env = _Env(ops_env, script=[{"notice": codes.NOTICE_OBSERVATION}])
    env.start(max_runs=1, runs=1)
    env.settle()
    conn = ops_env.connect()
    mission_id = conn.execute("SELECT mission_id FROM improve_directive_runs").fetchone()[0]
    columns = {row[1] for row in conn.execute("PRAGMA table_info(backtest_runs)")}
    if "design_json" not in columns:
        conn.execute("ALTER TABLE backtest_runs ADD COLUMN design_json TEXT")
    metrics = {"evaluable": True, "trades": 36, "pf": 1.2, "avg_r": 0.1, "max_drawdown": 0.1,
               "eval_bars": 6257, "eval_days": 365, "month_blocks": 12,
               "month_blocks_active": 9, "month_blocks_peak": 11}
    design = {"v": 1, "directions": ["long"], "stop_width": "constant", "reward_ratio": 1.0}
    conn.execute(
        "INSERT INTO backtest_runs (plugin_ref,content_hash,kind,pair,timeframe,source,"
        "period_start,period_end,scope,issued_by,metrics_json,settings_hash,core_commit,"
        "initial_balance,created_at,mission_id,design_json) VALUES "
        "('alpha','a','strategy','EURUSD','1h','test','a','b','in_sample','harness',?,'x','x',"
        "1,'x',?,?)", (json.dumps(metrics), mission_id, json.dumps(design)))
    conn.commit()
    conn.close()

    state = env.read()
    history = env.service.supervise_improve(SUP, history=True)

    assert state["runs"][0]["trials"]["items"][0]["versions"] == 1
    assert history["history"]["runs"][0]["trials"]["items"]
    for value in (mcp_server.improve_view(state), history):
        text = json.dumps(value, ensure_ascii=False)
        assert not [key for key in (*KEYS, "eval_bars", "6257") if key in text], text
