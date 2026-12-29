"""過去の週次の判定の文が、daemon 側の承認の各面に同じ形で出る。"""
from __future__ import annotations

from agentic_fx.ops import client, mcp_confirm, mcp_server, past_verdict_view

from ._change_fixtures import approval_payload
from .test_excess_surfaces import _detail, _shell
from .test_mcp_confirm import STRATEGY, _strategy
from .test_past_verdict_view import OTHER


def _record(conn, content):
    from datetime import date, datetime, timezone
    from agentic_fx.store import weekly_review as store

    label = date(2026, 9, 4)
    at = datetime(2026, 9, 4, 21, tzinfo=timezone.utc)
    record = store.WeekRecord(
        week=label.isoformat(), window_end=at, finalized_at=at, evaluated_at=at,
        status=store.STATUS_COMPLETED, evaluation=store.EVAL_NORMAL, degraded={},
        inventory_state=store.INVENTORY_NORMAL, inventory_reason=None, stopped=[])
    rows = [store.StrategyRow(
        name="sma_cross", content_hash=item, generation_source=0, generation_op_id=index,
        generation_started_at=at, state="ok", state_reason=None, first_decided_at=at,
        n=40, wins=0, losses=0, flats=0, r_profit=0.0, r_loss=0.0, series={}, holes={},
        decisions={}, concentration={}, short_term={}, approval=None,
        sign="stop_candidate") for index, item in enumerate((content, OTHER))]
    store.commit_week(conn, record, rows, [])


def test_every_daemon_surface_shows_the_same_lines(ops_env):
    payload = approval_payload()
    _record(ops_env.conn, payload["content_hash"])
    before = ops_env.conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0]
    approval_id, detail = _detail(ops_env, payload)
    expected = past_verdict_view.lines(ops_env.conn, payload)
    assert len(expected) == 3 and detail["past_verdict_lines"] == expected
    for text in (client.format_approval_detail(detail), _shell(ops_env, approval_id)):
        for line in expected:
            assert line.strip() in text, (line, text)
    view = mcp_server.approval_view(detail)
    assert view["past_verdict_lines"] == expected
    assert "past_verdict_lines" not in view.get("untrusted_text", {})
    stored = ops_env.conn.execute(
        "SELECT payload_json FROM approval_requests WHERE id=?", (approval_id,)).fetchone()[0]
    assert "past_verdict" not in stored and before + 1 == ops_env.conn.execute(
        "SELECT COUNT(*) FROM approval_requests").fetchone()[0]


def test_the_confirm_screen_shows_the_lines_and_still_offers_approval(ops_env):
    detail = _strategy(ops_env, old=STRATEGY,
                       new=STRATEGY.replace("oversold: 30", "oversold: 25"))
    detail["past_verdict_lines"] = past_verdict_view._lines(
        {key: {"row": {"week": "2026-09-04", "state": "ok", "state_reason": None,
                       "sign": "above_floor", "reasons": [], "n": 123_456,
                       "excess_value": None, "excess_reason": None, "rule_version": 1},
               "stops": {str(i) for i in range(200)}}
         for key in ("a" * 64, "b" * 64, "c" * 64, "d" * 64, "e" * 64)}, "a" * 64)
    question = mcp_confirm.build_question(3, detail, wide=False)
    text = "".join(question.screens)
    assert "停止の候補になった週: 200" in text and "ほかの別の版: 1" in text
    assert mcp_confirm.APPROVE in question.choices, text
    detail["past_verdict_lines"] = None
    question = mcp_confirm.build_question(3, detail, wide=False)
    assert past_verdict_view.UNREADABLE_LINE[:12] in "".join(question.screens)
    assert mcp_confirm.APPROVE in question.choices


def test_an_approval_without_records_says_so(ops_env):
    _approval_id, detail = _detail(ops_env, approval_payload())
    assert detail["past_verdict_lines"] == [past_verdict_view.NO_RECORD_LINE]
