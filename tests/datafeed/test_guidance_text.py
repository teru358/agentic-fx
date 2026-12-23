"""新しい案内と旧 daemon の入力の扱い。"""
import pytest
from agentic_fx.datafeed import guidance_text as gt


@pytest.mark.parametrize("phase,action", [("ready", "none"), ("starting", "wait_recovery"),
                                         ("stopped", "wait_recovery"), ("unknown", "check_status")])
def test_published_guidance(phase, action):
    reason, step = gt.guidance_lines({"phase": phase, "next_action": action})
    assert reason.startswith("停止理由: ")
    assert step.startswith("次の操作: ")
    assert "data resume" not in step


def test_stopped_shows_problems_and_automatic_recovery():
    reason, step = gt.guidance_lines({"phase": "stopped", "next_action": "wait_recovery",
        "source": "mt5-live", "problems": [{"pair": "USDJPY", "interval": "1m", "reason": "empty"}]})
    assert "データの取得が止まっているため、新しい取引を止めています" in reason
    assert "USDJPY/1m" in reason and "空" in reason
    assert "回復すると自動で再開します。操作は不要です" in step
    assert "MT5" in step and "bridge" in step


def test_observe_failure_explains_saving_failure_and_continuing_protection():
    reason, _ = gt.guidance_lines({"phase": "stopped", "next_action": "wait_recovery", "observe_failed": True})
    assert "状態を保存できないため止めています。保護は続けています" in reason


@pytest.mark.parametrize("phase,action", [("awaiting_resume", "resume_with_ack"),
    ("restricted", "wait_tick"), ("degraded", "restore_source"), ([], {}), ("ready", "wait_recovery")])
def test_legacy_and_malformed_guidance_falls_back_without_manual_resume(phase, action):
    reason, step = gt.guidance_lines({"phase": phase, "next_action": action, "contacts": [{"kind": []}]})
    assert "状態を確認" in reason + step
    assert "data resume" not in step


@pytest.mark.parametrize("feed", [None, [], 1, {}, {"state": "restricted"}])
def test_old_api_without_guidance_returns_no_extra_lines(feed):
    assert gt.guidance_lines(feed) is None


@pytest.mark.parametrize("problems", [None, {}, [None], [{"pair": [], "reason": []}]])
def test_malformed_problems_do_not_break_rendering(problems):
    assert gt.guidance_lines({"phase": "stopped", "next_action": "wait_recovery", "problems": problems})
