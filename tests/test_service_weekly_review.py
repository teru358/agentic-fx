"""週次の確定の配線: build_app が scheduler へ登録し、実際の DB・plugins・report 保存先で 1 週を確定する。"""
from __future__ import annotations
from pathlib import Path
from agentic_fx import weekly_review, weekly_review_stops
from agentic_fx.config import load_settings as _build_app_settings

import stat
from datetime import datetime, timezone

import pytest

from agentic_fx.core.contracts import FixedClock
from agentic_fx.core.writer_admission import WriteDeferred
from agentic_fx.runners.fake_runner import FakeRunner
from agentic_fx.service import _scheduler_tick_once, build_app
from agentic_fx.store import alert_state
from agentic_fx.store import weekly_review as store
from tests.store.test_rag import FakeEmbedding
from tests.test_service_app import _init

NOW = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)       # 水曜
LAST_WEEK = "2026-07-17"                                      # 直前の週の印 (金曜)


def _app(tmp_path):
    _init(tmp_path)
    app = build_app(tmp_path, settings=_build_app_settings(Path(tmp_path) / "config" / "settings.yaml"), runner=FakeRunner([]), clock=FixedClock(NOW),
                    embedding_fn=FakeEmbedding())
    app.scheduler.on_improve_tick = None
    return app


def test_build_app_registers_the_weekly_poll_on_the_scheduler(tmp_path):
    app = _app(tmp_path)
    try:
        assert app.weekly_review_tick is not None
        assert app.scheduler._weekly_review == app.weekly_review_tick.poll
    finally:
        app.close()


def test_a_scheduler_tick_finalizes_the_latest_due_week_and_writes_its_report(tmp_path):
    app = _app(tmp_path)
    try:
        _scheduler_tick_once(app)
        assert app.weekly_review_tick.join(30)
        week = store.get_week(app.conn_core, LAST_WEEK)
        assert week is not None and week["status"] == "completed"
        assert week["evaluation"] == "normal"
        saved = alert_state.get(app.conn_core, alert_state.WEEKLY_REVIEW_START_KEY)
        assert LAST_WEEK in saved
        report = tmp_path / "data" / "improve_reports" / "weekly-review" / (
            f"weekly-review-{LAST_WEEK}.md")
        assert report.is_file() and stat.S_IMODE(report.stat().st_mode) == 0o600
        assert LAST_WEEK in report.read_text()
    finally:
        app.close()


def test_the_attempt_is_recorded_as_done(tmp_path):
    import json
    app = _app(tmp_path)
    try:
        _scheduler_tick_once(app)
        assert app.weekly_review_tick.join(30)
        key = alert_state.weekly_review_attempt_key(LAST_WEEK, NOW.date().isoformat())
        record = json.loads(alert_state.get(app.conn_core, key))
        assert record["count"] == 1 and record["attempts"][0]["state"] == "done"
    finally:
        app.close()


def test_the_weekly_write_scope_does_not_raise_the_scheduler_flag(tmp_path):
    app = _app(tmp_path)
    try:
        writer = app.writer_admission
        with app.weekly_review_tick._write_scope():
            assert not writer.requested()
            assert writer.stats().beginning == 1
        assert writer.stats().beginning == 0 and writer.stats().requests == 0
    finally:
        app.close()


def test_the_weekly_write_scope_is_refused_while_the_scheduler_flag_is_up(tmp_path):
    app = _app(tmp_path)
    try:
        app.writer_admission.request()
        try:
            with pytest.raises(WriteDeferred):
                with app.weekly_review_tick._write_scope():
                    raise AssertionError("must not run")
        finally:
            app.writer_admission.release()
    finally:
        app.close()


def test_a_scheduler_tick_also_compares_the_week_for_stop_proposals(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(weekly_review_stops, "propose_stops",
                        lambda conn, **kw: seen.append(kw))
    app = _app(tmp_path)
    try:
        _scheduler_tick_once(app)
        assert app.weekly_review_tick.join(30)
        (kw,) = seen
        assert kw["plugins_root"] == tmp_path / "plugins"
        assert kw["clock"]() == NOW
        assert kw["write_scope"] == app.writer_admission.deferred_write
        assert kw["read_inputs"](app.conn_core).live is not None
    finally:
        app.close()


def test_the_weekly_finalize_keeps_one_history_wait(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(weekly_review, "finalize_week",
                        lambda *args, **kw: seen.append(kw["history_wait"]))
    app = _app(tmp_path)
    try:
        finalize = app.weekly_review_tick._finalize
        for _ in range(2):
            finalize(app.conn_core, None, NOW, NOW)
        assert isinstance(seen[0], weekly_review.HistoryWait) and seen[0] is seen[1]
    finally:
        app.close()


def test_the_wired_cleanup_runs_under_the_weekly_write_scope(tmp_path):
    """配線の引数が合わないと、掃除は警告だけ残して毎回失敗する。"""
    app = _app(tmp_path)
    try:
        app.weekly_review_tick._tidy_records(app.conn_core)
        assert app.weekly_review_tick._tidy_due is False
    finally:
        app.close()
