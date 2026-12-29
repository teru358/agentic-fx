"""過去の週次の判定の文が、daemon 側の承認の各面に同じ形で出る。"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from agentic_fx.ops import client, mcp_confirm, mcp_server, past_verdict_view

from ._change_fixtures import approval_payload
from .test_excess_surfaces import _detail, _shell
from .test_mcp_confirm import STRATEGY, _strategy
from .test_past_verdict_view import OTHER


def _record(conn, content, *, name="sma_cross", other=OTHER, sign="stop_candidate"):
    from datetime import date, datetime, timezone
    from agentic_fx.store import weekly_review as store

    label = date(2026, 9, 4)
    at = datetime(2026, 9, 4, 21, tzinfo=timezone.utc)
    record = store.WeekRecord(
        week=label.isoformat(), window_end=at, finalized_at=at, evaluated_at=at,
        status=store.STATUS_COMPLETED, evaluation=store.EVAL_NORMAL, degraded={},
        inventory_state=store.INVENTORY_NORMAL, inventory_reason=None, stopped=[])
    rows = [store.StrategyRow(
        name=name, content_hash=item, generation_source=0, generation_op_id=index,
        generation_started_at=at, state="ok", state_reason=None, first_decided_at=at,
        n=40, wins=0, losses=0, flats=0, r_profit=0.0, r_loss=0.0, series={}, holes={},
        decisions={}, concentration={}, short_term={}, approval=None,
        sign=sign) for index, item in enumerate((content, other))]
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


# 本物の形の版 (伏せ字の判定に掛かりうる高エントロピーの 16 進) と長い戦略名
REAL_HASH = hashlib.sha256(b"deployed").hexdigest()
OTHER_HASH = hashlib.sha256(b"previous").hexdigest()
LONG_NAME = "ema_rsi_pullback_london_breakout_v2_usdjpy_h1"


def test_real_hashes_and_long_names_survive_the_redaction(ops_env):
    conn = ops_env.conn
    _record(conn, REAL_HASH, name=LONG_NAME, other=OTHER_HASH)
    detail = _strategy(ops_env, old=STRATEGY,
                       new=STRATEGY.replace("oversold: 30", "oversold: 25"))
    lines = past_verdict_view.lines(
        conn, {"kind": "strategy", "name": LONG_NAME, "content_hash": REAL_HASH})
    detail["past_verdict_lines"] = lines
    assert OTHER_HASH[:12] in lines[2]
    assert mcp_server.approval_view(detail)["past_verdict_lines"] == lines
    question = mcp_confirm.build_question(3, detail, wide=False)
    assert OTHER_HASH[:12] in "".join(question.screens)
    assert mcp_confirm.APPROVE in question.choices


@pytest.mark.parametrize("name", [LONG_NAME, hashlib.sha256(b"key").hexdigest()[:40]])
def test_version_notes_keep_the_fixed_word_and_redact_the_name_like_the_source(name):
    """戦略名は改善 agent も決められるので、欄の名前で伏せ字を外さない。"""
    data = mcp_server.clean({"positions": [{
        "source": {"strategies": [name]},
        "version_notes": [{"strategy": name, "state": "前の版"}]}]})
    position = data["positions"][0]
    note = position["version_notes"][0]
    assert note["state"] == "前の版"
    assert note["strategy"] == position["source"]["strategies"][0]
    if name != LONG_NAME:
        assert name not in str(data)


@pytest.mark.parametrize("sign", ["stop_candidate", "near_zero"])
def test_the_daemon_detail_reaches_the_discord_card_and_the_web_page(
        ops_env, monkeypatch, sign):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "afx-ops"))
    from afx_ops import warning_text
    from afx_ops.gate import render
    from afx_ops.web.render import render_approval_view

    assert warning_text.PAST_VERDICT_UNREADABLE == past_verdict_view.UNREADABLE_LINE
    payload = approval_payload()
    _record(ops_env.conn, payload["content_hash"], sign=sign)
    detail = _strategy(ops_env, old=STRATEGY,
                       new=STRATEGY.replace("oversold: 30", "oversold: 25"))
    assert len(detail["past_verdict_lines"]) == 3
    assert ("停止の候補になった週" in detail["past_verdict_lines"][1]) == (
        sign == "stop_candidate")
    assert (render._past_stop(detail) is not None) == (sign == "stop_candidate")
    card, incomplete = render._approval_card(3, detail)
    assert not incomplete and len(card) <= render.BODY_CHARS
    plain = card.replace("\\", "")
    assert detail["past_verdict_lines"][1].strip() in plain
    page = render_approval_view(detail).page.decode("utf-8")
    for line in detail["past_verdict_lines"]:
        assert line.strip() in page, line
