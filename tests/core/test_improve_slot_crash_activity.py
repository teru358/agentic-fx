"""定期の slot の thread が落ちたとき、activity に原因が残る。"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from agentic_fx.core.improve_supervisor import ImproveSupervisor
from agentic_fx.loops.improve_loop import ImprovePrepareFailed


def test_crash_activity_carries_the_masked_cause():
    secret = "sk" + "-" + "Q" * 40
    supervisor = SimpleNamespace(
        _activity=MagicMock(), _converge_slot=MagicMock())

    def _boom(period_key, k):
        try:
            raise OSError(f"disk full\napi_key={secret}")
        except OSError as exc:
            raise ImprovePrepareFailed(7, (period_key, k)) from exc

    supervisor._launch_slot = _boom

    ImproveSupervisor._run_slot_thread(supervisor, "2026-W40", 1)

    _category, event, summary = supervisor._activity.write.call_args.args
    assert event == "improve_slot_thread_crashed"
    assert summary.startswith("period_key=2026-W40 k=1 error=OSError: disk full")
    assert "Q" * 8 not in summary and "\n" not in summary
    supervisor._converge_slot.assert_called_once_with("2026-W40", 1)
