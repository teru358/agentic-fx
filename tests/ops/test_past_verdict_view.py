"""承認の詳細に出す過去の週次の判定。"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from agentic_fx.ops import past_verdict_view as view
from agentic_fx.store import db as db_store
from agentic_fx.store import weekly_review as store

SAME, OTHER = "a" * 64, "b" * 64
PAYLOAD = {"kind": "strategy", "name": "alpha", "content_hash": SAME}


@pytest.fixture
def conn(tmp_path):
    connection = db_store.connect(tmp_path / "v.db")
    db_store.init_db(connection)
    return connection


def _week(conn, number, *rows):
    """rows は (内容 hash, sign)。"""
    label = date(2026, 9, 4) + timedelta(weeks=number)
    at = datetime(label.year, label.month, label.day, 21, tzinfo=timezone.utc)
    record = store.WeekRecord(
        week=label.isoformat(), window_end=at, finalized_at=at, evaluated_at=at,
        status=store.STATUS_COMPLETED, evaluation=store.EVAL_NORMAL, degraded={},
        inventory_state=store.INVENTORY_NORMAL, inventory_reason=None, stopped=[])
    strategies = [store.StrategyRow(
        name="alpha", content_hash=content, generation_source=0, generation_op_id=index,
        generation_started_at=at, state="ok", state_reason=None, first_decided_at=at,
        n=30 + number, wins=0, losses=0, flats=0, r_profit=0.0, r_loss=0.0, series={},
        holes={}, decisions={}, concentration={}, short_term={}, approval=None, sign=sign)
        for index, (content, sign) in enumerate(rows)]
    assert store.commit_week(conn, record, strategies, []) == store.COMMITTED
    return label.isoformat()


def test_same_version_keeps_the_last_week_and_counts_stop_weeks(conn):
    _week(conn, 0, (SAME, "stop_candidate"))
    last = _week(conn, 1, (SAME, "insufficient"))
    assert view.lines(conn, PAYLOAD) == [
        view.HEADER,
        f"  同じ版: 最後の週 {last} 観測中 (期間か件数が足りない)、採点 31 件、"
        "停止の候補になった週: 1"]


def test_other_versions_are_newest_first_and_the_rest_is_counted(conn):
    for number, content in enumerate(("c" * 64, "d" * 64, "e" * 64, "f" * 64, OTHER)):
        _week(conn, number, (content, "near_zero"))
    out = view.lines(conn, PAYLOAD)
    assert out[1] == "  同じ版: 過去の配備の判定なし"
    assert [line.split(":")[0].strip() for line in out[2:5]] == [
        "別の版 " + "b" * 12, "別の版 " + "f" * 12, "別の版 " + "e" * 12]
    assert out[5:] == ["  ほかの別の版: 2"]


def test_a_week_of_an_older_rule_is_marked(conn, monkeypatch):
    _week(conn, 0, (SAME, "near_zero"))
    monkeypatch.setattr(store, "RULE_VERSION", store.RULE_VERSION + 1)
    assert view.lines(conn, PAYLOAD)[1].endswith("、前の規則の判定")


def test_no_record_and_unreadable_are_different_sentences(conn):
    assert view.lines(conn, PAYLOAD) == [view.NO_RECORD_LINE]
    conn.close()
    assert view.lines(conn, PAYLOAD) == [view.UNREADABLE_LINE]


def test_only_strategy_requests_get_lines(conn):
    assert view.lines(conn, {**PAYLOAD, "kind": "indicator"}) == []
    assert view.lines(conn, {"kind": "strategy", "name": "alpha"}) == [view.UNREADABLE_LINE]


def test_improvement_side_does_not_read_past_verdicts():
    """改善の context と道具を作る package は、判定の表も表示も参照しない。"""
    from pathlib import Path

    import agentic_fx
    root = Path(agentic_fx.__file__).parent
    for package in ("loops", "tools", "runners"):
        for path in (root / package).rglob("*"):
            if path.suffix not in (".py", ".md"):
                continue
            text = path.read_text()
            for word in ("past_verdict", "strategy_review_weekly"):
                assert word not in text, f"{path}: {word}"


def test_past_verdicts_do_not_reach_the_improvement_material(conn):
    """同じ DB に判定があっても、改善の context の材料に判定の語も版も出ない。"""
    import json

    from agentic_fx.loops.improve_context import _improvement_history

    _week(conn, 0, (SAME, "stop_candidate"))
    text = json.dumps(_improvement_history(conn), ensure_ascii=False, default=str)
    for word in ("停止候補", "停止の候補", "stop_candidate", "過去の週次", SAME[:12]):
        assert word not in text
