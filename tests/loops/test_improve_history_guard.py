"""改善 mission の履歴検査: 非提出で終端し、agent 面には固定の `not_submitted` だけを返す。"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from agentic_fx.backtest import history_health as hh
from agentic_fx.loops.improve_context import NOT_SUBMITTED_LAST_RESULT
from tests.loops.test_improve_agent_surface import _render, _strict_settings
from tests.history_support import fill_history
from tests.loops.test_improve_candidate_ledger import (
    NOW, _expect_rows, _fake_holdout_metrics, _fake_in_sample_metrics, _plugin_artifact, _run,
    _strategy, improve_env)

pytestmark = pytest.mark.usefixtures("replayed_proposals")

CANARY = "CANARY-8c41-2026-11-04T05:55"


@pytest.mark.parametrize("verdict", [hh.HISTORY_STALE, hh.HISTORY_GAP, hh.HISTORY_UNAVAILABLE])
def test_a_history_failure_files_nothing_and_the_agent_sees_only_not_submitted(
        improve_env, history_guard_fake, verdict, tmp_path):
    history_guard_fake.verdict = verdict
    app, root = improve_env
    holdout_calls = []
    loop, ctx, seeded = _run(
        app, root, _plugin_artifact("cand", kind="strategy"), files=_strategy(),
        in_sample=_fake_in_sample_metrics(40),
        holdout_fn=lambda *a, **kw: holdout_calls.append(1) or _fake_holdout_metrics()(*a, **kw))
    conn = app.conn_core
    _expect_rows(conn, ctx, seeded, "gate_failed")
    assert holdout_calls == []
    assert conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0
    backlog_id = conn.execute("SELECT backlog_id FROM improvement_runs WHERE id=?",
                              (ctx.run_id,)).fetchone()[0]
    assert conn.execute("SELECT last_result FROM improvement_backlog WHERE id=?",
                        (backlog_id,)).fetchone()[0] == NOT_SUBMITTED_LAST_RESULT
    notice = conn.execute(
        "SELECT result_code, reason_code FROM improve_run_notices WHERE mission_id=?",
        (ctx.mission_id,)).fetchone()
    assert tuple(notice) == ("gate_failed", "history_not_ready")
    rendered, _data = _render(conn, _strict_settings(), root)
    for word in ("history_stale", "history_gap", "history_check_unavailable",
                 "history_not_ready", "history_guard"):
        assert word not in rendered, word
    assert NOT_SUBMITTED_LAST_RESULT in rendered


def test_nothing_of_the_check_reaches_the_agent_surfaces(improve_env, history_guard_fake):
    """検査の詳細 (日時・本数・pair・理由) は人間専用。agent が読める面に出ない。"""
    from tests.history_support import ready_health
    original = history_guard_fake.verdict
    history_guard_fake.verdict = hh.HISTORY_STALE
    app, root = improve_env
    loop, ctx, seeded = _run(
        app, root, _plugin_artifact("cand", kind="strategy"), files=_strategy(),
        in_sample=_fake_in_sample_metrics(40), holdout_fn=_fake_holdout_metrics())
    conn = app.conn_core
    rendered, data = _render(conn, _strict_settings(), root)
    agent_view = rendered + json.dumps(data, default=str)
    backlog = [tuple(r) for r in conn.execute(
        "SELECT last_result, origin_outcome FROM improvement_backlog")]
    index = root / "plugins" / "_archive" / "INDEX.md"
    surfaces = [agent_view, json.dumps(backlog)]
    if index.exists():
        surfaces.append(index.read_text(encoding="utf-8"))
    for text in surfaces:
        assert CANARY not in text and "2026-11" not in text.replace("2026-11-0", "")
        assert "history_stale" not in text and "history_gap" not in text
    assert original == hh.HISTORY_READY


def test_a_submitted_candidate_carries_the_gates_evidence_in_its_payload(
        improve_env, history_guard_fake):
    from agentic_fx.backtest import history_evidence as ev
    from tests.loops.test_improve_candidate_ledger import _payload

    app, root = improve_env
    loop, ctx, seeded = _run(
        app, root, _plugin_artifact("cand", kind="strategy"), files=_strategy(),
        in_sample=_fake_in_sample_metrics(40), holdout_fn=_fake_holdout_metrics())
    _expect_rows(app.conn_core, ctx, seeded, "pending")
    payload = _payload(app.conn_core)
    # 固定した入力の検査と、提出の前の今の履歴の検査
    assert len(history_guard_fake.calls) == 2
    evidence = payload["history_guard"]
    assert evidence["verdict"] == "ready"
    assert history_guard_fake.calls[1]["no_bars_path"] == ev.no_bars_path(root)
    check = ev.verify_evidence(
        evidence, eval_source=payload["eval_source"], base_interval=payload["base_interval"],
        no_bars_path=ev.no_bars_path(root), account_currency="JPY")
    assert check.ok, check


def test_a_repair_during_the_evaluation_files_no_request(
        improve_env, history_guard_fake):
    """審査の後に履歴の修復世代が動いたら、依頼を作らず評価し直しに回す。"""
    from agentic_fx.core.history_epoch import history_epoch

    app, root = improve_env
    conn = app.conn_core
    assert history_epoch(conn) == "none"
    base = _fake_in_sample_metrics(40)

    def in_sample_then_the_epoch_moves(*a, **kw):
        result = base(*a, **kw)
        conn.execute(
            "INSERT INTO history_revisions (kind, source, interval, symbol, bar_time, "
            "history_epoch, conflict_id, actor, created_at, reason_ref) VALUES "
            "('replace_with_incoming','mt5','5m','USDJPY','2026-11-03T13:45:00+00:00','none',1,"
            "'t','2026-11-14T00:00:00+00:00','r')")
        conn.commit()
        return result

    loop, ctx, seeded = _run(
        app, root, _plugin_artifact("cand", kind="strategy"), files=_strategy(),
        in_sample=in_sample_then_the_epoch_moves, holdout_fn=_fake_holdout_metrics())
    _expect_rows(conn, ctx, seeded, "gate_failed")
    assert conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0
    notice = conn.execute(
        "SELECT result_code, reason_code FROM improve_run_notices WHERE mission_id=?",
        (ctx.mission_id,)).fetchone()
    assert tuple(notice) == ("gate_failed", "history_not_ready")
    backlog_id = conn.execute("SELECT backlog_id FROM improvement_runs WHERE id=?",
                              (ctx.run_id,)).fetchone()[0]
    assert conn.execute("SELECT last_result FROM improvement_backlog WHERE id=?",
                        (backlog_id,)).fetchone()[0] == NOT_SUBMITTED_LAST_RESULT
    rendered, data = _render(conn, _strict_settings(), root)
    agent_view = rendered + json.dumps(data, default=str)
    assert "history_repaired" not in agent_view and "history_not_ready" not in agent_view


def test_the_rpc_backtest_and_the_last_gate_end_at_the_same_time(
        improve_env, history_guard_fake, monkeypatch):
    """取込みが半日遅れた銘柄があると、速い銘柄の候補も同じ終端で評価する。"""
    from types import SimpleNamespace

    from agentic_fx.backtest import holdout

    monkeypatch.setattr(holdout, "run_replay",
                        lambda *a, **k: SimpleNamespace(stale_skips=0))
    monkeypatch.setattr(holdout, "compute_metrics", lambda _r: {
        "trades": 40, "pf": 1.5, "avg_r": 0.2, "max_drawdown": 0.0, "win_rate": 0.5,
        "total_pnl": 1.0, "evaluable": True})
    seen = []
    real = holdout.run_in_sample

    def recording(*a, **kw):
        seen.append(kw["now"])
        return real(*a, **kw)

    monkeypatch.setattr(holdout, "run_in_sample", recording)
    app, root = improve_env
    app.settings = app.settings.model_copy(update={"pairs": ["USDJPY", "EURUSD"]})
    dataset = app.settings.backtest.dataset()
    late = NOW - timedelta(hours=12)
    for days in (200, 0):
        for pair, until in (("USDJPY", NOW), ("EURUSD", late)):
            fill_history(app.conn_core, source=dataset.source, pairs=[pair],
                         now=until - timedelta(days=days), interval=dataset.base_interval)

    def call_rpc(loop, ctx):
        ctx.rpc_handlers["run_backtest"]({"name": "cand", "pair": "USDJPY"})
        assert len(seen) == 1

    loop, ctx, seeded = _run(
        app, root, _plugin_artifact("cand", kind="strategy"), files=_strategy(),
        before_commit=call_rpc)
    assert len(seen) >= 2 and len(set(seen)) == 1, seen
    assert seen[0] < NOW - timedelta(hours=11)
    recorded = {json.loads(r[0])["eval_now"] for r in app.conn_core.execute(
        "SELECT inputs_json FROM backtest_runs WHERE inputs_json IS NOT NULL")}
    assert recorded == {seen[0].isoformat()}


def test_the_commit_rows_carry_the_snapshot(improve_env, history_guard_fake, monkeypatch):
    from types import SimpleNamespace

    from agentic_fx.backtest import holdout

    monkeypatch.setattr(holdout, "run_replay",
                        lambda *a, **k: SimpleNamespace(stale_skips=0))
    monkeypatch.setattr(holdout, "compute_metrics", lambda _r: {
        "trades": 40, "pf": 1.5, "avg_r": 0.2, "max_drawdown": 0.0, "win_rate": 0.5,
        "total_pnl": 1.0, "evaluable": True})
    app, root = improve_env
    dataset = app.settings.backtest.dataset()
    for days in (200, 0):
        fill_history(app.conn_core, source=dataset.source, pairs=list(app.settings.pairs),
                     now=NOW - timedelta(days=days), interval=dataset.base_interval)
    loop, ctx, seeded = _run(
        app, root, _plugin_artifact("cand", kind="strategy"), files=_strategy())
    rows = app.conn_core.execute(
        "SELECT snapshot_id, inputs_json FROM backtest_runs WHERE mission_id=?",
        (ctx.mission_id,)).fetchall()
    assert rows and all(r["snapshot_id"] is not None and r["inputs_json"] for r in rows)
