"""改善 mission の prompt は、実際の注文と取引判断の記録を読まない。

記録の期間は、改善 agent に隠す直近の期間と重なる。
"""
from __future__ import annotations

from datetime import timedelta

from agentic_fx.loops.improve_context import build_improve_context
from agentic_fx.loops.improve_loop import ImproveLoop
from agentic_fx.store.db import connect, init_db

from tests.loops.test_improve_candidate_ledger import NOW
from tests.loops.test_improve_prompt_objective import _Ctx, _settings


def _render(conn, tmp_path) -> bytes:
    settings = _settings()
    ctx_data = build_improve_context(
        conn, settings=settings, now=NOW, root=tmp_path, allowed_backlog_ids=None,
        inventory_view={"plugins": [], "pin_broken_strategies": []})
    loop = ImproveLoop.__new__(ImproveLoop)
    loop._settings = settings
    return loop._render_improve_mission_prompt(
        ctx_data, ctx=_Ctx(tmp_path)).encode("utf-8")


def _add_records(conn) -> None:
    at = (NOW - timedelta(days=1)).isoformat()
    mission = conn.execute(
        "INSERT INTO missions (loop, runner, model, status, started_at, trigger) "
        "VALUES ('trade','local','m','completed',?,'cron')", (at,)).lastrowid
    for pair, pnl in (("USDJPY", 2500.0), ("EURUSD", -1800.5)):
        conn.execute(
            "INSERT INTO orders (pair,direction,entry_type,horizon,status,"
            "realized_pnl,created_at,updated_at) VALUES "
            "(?,'long','market','day','closed',?,?,?)", (pair, pnl, at, at))
    for action, gate, category in (("hold", None, None),
                                   ("open", "rejected", "risk_gate")):
        conn.execute(
            "INSERT INTO trade_intents (mission_id, payload_json, action, "
            "gate_result, reject_category, created_at) VALUES (?,'{}',?,?,?,?)",
            (mission, action, gate, category, at))
    conn.commit()


def test_orders_and_trade_intents_do_not_change_one_byte_of_the_prompt(tmp_path):
    conn = connect(tmp_path / "p.db")
    init_db(conn)
    empty = _render(conn, tmp_path)

    _add_records(conn)
    assert _render(conn, tmp_path) == empty

    conn.execute("UPDATE orders SET pair='GBPJPY', realized_pnl=-9999.0")
    conn.execute("UPDATE trade_intents SET action='open', gate_result='rejected', "
                 "reject_category='execution'")
    conn.commit()
    assert _render(conn, tmp_path) == empty
    conn.close()
