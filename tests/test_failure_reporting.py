from datetime import timedelta
from unittest.mock import MagicMock

import pytest

from agentic_fx.datafeed.outage import EMPTY_REPORT
from agentic_fx.service import _scheduler_tick_once
from tests.test_service_app import _seam_app, FakeRunner


@pytest.mark.parametrize("stage,event", [("prepare", "ingest_prepare_failed"),
    ("commit", "ingest_commit_failed"), ("observe", "outage_observe_failed")])
def test_tick_retries_each_minute_but_reports_failure_with_backoff(tmp_path, caplog, stage, event):
    app = _seam_app(tmp_path, FakeRunner([]))
    try:
        from agentic_fx import service
        service._log.addHandler(caplog.handler)
        app.ingest = MagicMock()
        app.ingest.prepare.return_value = (0, EMPTY_REPORT)
        observe = app.outage.observe
        app.outage.observe = MagicMock(wraps=observe)
        broken = getattr(app.outage if stage == "observe" else app.ingest, stage)
        broken.side_effect = RuntimeError("continuous failure")
        app.scheduler.tick = MagicMock(return_value=[])
        app.activity.write = MagicMock()
        start = app.clock.now()
        for minute in range(9):
            app.clock = type("Clock", (), {"now": lambda self, at=start+timedelta(minutes=minute): at})()
            _scheduler_tick_once(app)
        assert broken.call_count == 9
        assert app.scheduler.tick.call_count == 9
        reports = [c for c in app.activity.write.call_args_list if c.args[1] == event]
        assert len(reports) == 4
        messages = [r for r in caplog.records if r.message.startswith(event + ":")]
        assert len(messages) == 4
        broken.side_effect = None
        broken.return_value = (0, EMPTY_REPORT) if stage == "prepare" else None
        _scheduler_tick_once(app)
        broken.side_effect = RuntimeError("continuous failure")
        _scheduler_tick_once(app)
        assert len([c for c in app.activity.write.call_args_list if c.args[1] == event]) == 5
    finally:
        service._log.removeHandler(caplog.handler)
        app.close()
