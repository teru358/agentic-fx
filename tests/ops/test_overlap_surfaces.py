"""戦略の重なりの行が、承認の各面と監理・週次の報告に出る。"""
from __future__ import annotations

from datetime import date, datetime, timezone
import hashlib
from pathlib import Path
import re

import pytest

from agentic_fx import overlap_view, weekly_review_report
from agentic_fx.loops import approval_facts
from agentic_fx.ops import client, mcp_confirm, mcp_server, supervise_view
from agentic_fx.ops.contracts import ErrorCode, OpsError
from agentic_fx.store import weekly_review as store

from ._change_fixtures import approval_payload
from .test_excess_surfaces import _detail, _shell
from .test_mcp_confirm import STRATEGY, _strategy
from .test_supervise import _strategies, forward  # noqa: F401

LINES = ["評価の番号: in-sample USDJPY #12", overlap_view.HEADER,
         "  twin: 候補の 45% (18/40 件)、相手の 80% "
         "(32/40 件)、買い/売り 候補 40/0・相手 38/2、幅 前後 4 時間、期間 2026-01-01〜2026-06-30、相手の承認 #7"]


def _strategy_detail(ops_env):
    return _strategy(ops_env, old=STRATEGY,
                     new=STRATEGY.replace("oversold: 30", "oversold: 25"))


def test_every_daemon_surface_shows_the_same_lines(ops_env, monkeypatch):
    monkeypatch.setattr(overlap_view, "approval_lines", lambda *a: list(LINES))
    payload = approval_payload()
    approval_id, detail = _detail(ops_env, payload)
    assert detail["overlap_lines"] == LINES
    for text in (client.format_approval_detail(detail), _shell(ops_env, approval_id)):
        for line in LINES:
            assert line.strip() in text, (line, text)
    view = mcp_server.approval_view(detail)
    assert view["overlap_lines"] == LINES
    assert "overlap_lines" not in view.get("untrusted_text", {})
    stored = ops_env.conn.execute(
        "SELECT payload_json FROM approval_requests WHERE id=?", (approval_id,)).fetchone()[0]
    assert "overlap" not in stored


@pytest.mark.parametrize("name,keyish", [
    ("ema_rsi_pullback_london_breakout_v2_usdjpy_h1", False),
    (hashlib.sha256(b"k").hexdigest()[:40], True),
])
def test_a_redacted_partner_name_keeps_the_numbers_and_its_approval(name, keyish):
    """名前は自由な文の中では厳しい側で伏せる。数と相手の承認の番号は残る。"""
    line = LINES[2].replace("twin", name)
    texts = [client._safe_text(line, approval_facts.CLAIM_DISPLAY_LIMIT),
             mcp_server.approval_view({"overlap_lines": [line]})["overlap_lines"][0],
             mcp_server.clean({"strategies": [{"name": "x", "overlap": line}]})[
                 "strategies"][0]["overlap"]]
    for text in texts:
        assert "候補の 45% (18/40 件)" in text and "相手の承認 #7" in text
        if keyish:
            assert name not in text


def test_an_old_approval_says_the_evaluation_is_not_recorded(ops_env):
    _approval_id, detail = _detail(ops_env, approval_payload())
    assert detail["overlap_lines"][0] == overlap_view.NO_EVALUATION_LINE


def test_the_confirm_screen_keeps_approval(ops_env):
    detail = _strategy_detail(ops_env)
    for lines in (LINES, None):
        detail["overlap_lines"] = lines
        question = mcp_confirm.build_question(3, detail, wide=False)
        assert mcp_confirm.APPROVE in question.choices
        assert "戦略の重なり" in "".join(question.screens)


def test_the_discord_card_and_web_page_show_the_lines_without_changing_approval(
        ops_env, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "afx-ops"))
    from afx_ops import warning_text
    from afx_ops.gate import render
    from afx_ops.web.render import render_approval_view

    assert warning_text.OVERLAP_UNREADABLE == overlap_view.UNREADABLE_LINE
    detail = _strategy_detail(ops_env)
    detail["overlap_lines"] = LINES
    card, incomplete = render._approval_card(3, detail)
    assert not incomplete and len(card) <= render.BODY_CHARS
    assert LINES[2].strip()[:30] in card.replace("\\", "")
    page = render_approval_view(detail).page.decode("utf-8")
    for line in LINES:
        assert line.strip() in page

    # 上限に近いほど長い行でも、ほかの段落と承認の可否は重なりの無いときと同じ
    for count in (5, 20, 60):
        detail["overlap_lines"] = [overlap_view.HEADER] + ["  " + "あ" * 180] * count
        long_card, long_incomplete = render._approval_card(3, detail)
        del detail["overlap_lines"]
        base_card, base_incomplete = render._approval_card(3, detail)
        assert long_incomplete == base_incomplete
        assert len(long_card) <= render.BODY_CHARS
        for paragraph in base_card.split("\n\n"):
            assert paragraph in long_card


def test_supervise_shows_the_strongest_partner(ops_env, forward):  # noqa: F811
    assert _strategies(ops_env)["strategies"][0]["overlap"].startswith("戦略の重なり:")


def test_the_weekly_report_renders_the_recorded_lines(ops_env):
    label = date(2026, 9, 4)
    moment = datetime(2026, 9, 4, 21, tzinfo=timezone.utc)
    record = store.WeekRecord(
        week=label.isoformat(), window_end=moment, finalized_at=moment, evaluated_at=moment,
        status=store.STATUS_COMPLETED, evaluation=store.EVAL_NORMAL, degraded={},
        inventory_state=store.INVENTORY_NORMAL, inventory_reason=None, stopped=[],
        overlap_json='["- alpha と beta: 件数なし"]')
    store.commit_week(ops_env.conn, record, [], [])
    body = weekly_review_report.render_report(ops_env.conn, label.isoformat())
    assert "## 戦略の重なり" in body and "- alpha と beta: 件数なし" in body
    assert "overlap_json" not in store.latest_week(ops_env.conn)


def test_many_overlap_lines_do_not_block_the_confirm_screen(ops_env):
    detail = _strategy_detail(ops_env)
    detail["overlap_lines"] = [overlap_view.HEADER] + ["  " + "あ" * 180] * 60
    question = mcp_confirm.build_question(3, detail, wide=False)
    assert mcp_confirm.APPROVE in question.choices
    assert len(question.screens) <= mcp_confirm.MAX_MATERIAL_SCREENS + 1
    assert "戦略の重なり" in "".join(question.screens)


def test_omitted_lines_are_counted_on_the_confirm_screen(ops_env):
    detail = _strategy_detail(ops_env)
    detail["overlap_lines"] = [LINES[0], overlap_view.HEADER] + [
        f"  行{i:02d} " + "あ" * 170 for i in range(60)]
    question = mcp_confirm.build_question(3, detail, wide=False)
    shown = "".join(question.screens)
    count = len(set(re.findall(r"行\d\d", shown)))
    assert LINES[0] in shown and mcp_confirm.APPROVE in question.choices
    assert overlap_view.HEADER in shown and f"ほか {60 - count} 行は省略。承認の詳細で確認" in shown


def test_the_confirm_screen_full_of_other_material_still_says_what_is_omitted(
        ops_env, monkeypatch):
    detail = _strategy_detail(ops_env)
    detail["overlap_lines"] = list(LINES)
    monkeypatch.setattr(mcp_confirm, "MAX_MATERIAL_SCREENS", 1)
    with_lines = mcp_confirm.build_question(3, detail, wide=False)
    del detail["overlap_lines"]
    without = mcp_confirm.build_question(3, detail, wide=False)
    assert with_lines.choices == without.choices
    shown = "".join(with_lines.screens)
    assert LINES[0] in shown and "ほか 2 行は省略。承認の詳細で確認" in shown


def test_omitted_lines_are_counted_on_the_discord_card(ops_env, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "afx-ops"))
    from afx_ops import warning_text
    from afx_ops.gate import render

    assert warning_text.overlap_omitted_line(3) == overlap_view.omitted_line(3)
    detail = _strategy_detail(ops_env)
    detail["overlap_lines"] = [LINES[0]] + ["  " + "あ" * 180] * 60
    card, incomplete = render._approval_card(3, detail)
    shown = card.count("あ" * 100)
    assert LINES[0] in card.replace("\\", "") and not incomplete
    assert f"ほか {60 - shown} 行は省略。承認の詳細で確認" in card
    # 本文の上限がぎりぎりでも、省略の 1 行は残り、承認の可否は変わらない
    del detail["overlap_lines"]
    base, base_incomplete = render._approval_card(3, detail)
    detail["overlap_lines"] = [LINES[0]] + ["  " + "あ" * 180] * 3
    for room in (0, 30, 60, 200):
        monkeypatch.setattr(render, "BODY_CHARS", len(base) + room)
        card, incomplete = render._approval_card(3, detail)
        assert incomplete == base_incomplete and len(card) <= render.BODY_CHARS
        if room:
            assert "行は省略。承認の詳細で確認" in card, (room, card)


def test_supervise_passes_an_interrupt_through(ops_env, forward, monkeypatch):  # noqa: F811
    def interrupted(*args, **kwargs):
        raise OpsError(ErrorCode.DATABASE_BUSY)

    monkeypatch.setattr(overlap_view, "live_overlaps", interrupted)
    with pytest.raises(OpsError):
        supervise_view._live_overlaps(ops_env.conn, lambda: None,
                                      ops_env.root / "plugins", datetime.now(timezone.utc))
