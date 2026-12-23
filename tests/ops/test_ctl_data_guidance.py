"""`afx ctl status` の data: 停止理由と次の操作の 2 行。"""
from __future__ import annotations

import pytest

from agentic_fx.datafeed import guidance_text
from agentic_fx.ops import client


def _feed(**extra):
    base = {"state": "stopped", "phase": "stopped", "next_action": "wait_recovery", "epoch": 3,
            "observe_failed": False, "stopped_since": None, "source": "mt5-live",
            "problems": [{"pair": "USDJPY", "interval": "1m", "reason": "failed"}]}
    return {**base, **extra}


def _lines(data):
    return client.format_status({"data": data}).splitlines()


def test_ctl_shows_the_state_line_then_the_reason_and_the_next_step():
    lines = _lines(_feed())
    i = lines.index("data: stopped")
    assert lines[i + 1].startswith("停止理由: ") and lines[i + 2].startswith("次の操作: ")
    assert lines[i + 1:i + 3] == list(guidance_text.guidance_lines(_feed()))


def test_a_stop_names_the_series_and_asks_for_no_operation():
    text = "\n".join(_lines(_feed()))
    assert "USDJPY/1m: 取得に失敗" in text
    assert "回復すると自動で再開します。操作は不要です" in text and "MT5 と bridge" in text
    assert "afx ctl" not in text
    assert "MT5" not in "\n".join(_lines(_feed(source="yfinance")))


@pytest.mark.parametrize("phase, action", [
    ("awaiting_resume", "resume_with_ack"), ("resume_rejected", "resume"),
    ("restricted", "wait_tick"), ("stopped", "restore_source")])
def test_the_guidance_of_an_older_daemon_is_shown_as_unknown(phase, action):
    text = "\n".join(_lines(_feed(state="degraded", phase=phase, next_action=action,
                                  unprocessed_positions=1, contacts=[{"order_id": 1}])))
    assert "data: degraded" in text and "停止理由: 状態を確認できません" in text
    assert "data resume" not in text


@pytest.mark.parametrize("old", [{"state": "ready"}, {"state": "degraded"}, {"state": "mystery"}])
def test_an_old_api_response_keeps_the_existing_state_line_only(old):
    lines = _lines(old)
    assert lines == [line for line in lines if not line.startswith(("停止理由", "次の操作"))]
    assert f"data: {old['state']}" in lines
    assert not any("不要" in line for line in lines)


@pytest.mark.parametrize("junk", ["<script>", "\x1b[31m", "ready", 5, None, ["ready"]])
def test_a_hostile_or_foreign_phase_never_becomes_ready_or_raw_text(junk):
    text = client.format_status({"data": _feed(phase=junk, next_action=junk)})
    assert "停止理由: 状態を確認できません" in text
    assert "\x1b" not in text and "<script>" not in text
    assert "不要です" not in text


def test_the_second_line_for_every_pair_is_present_in_ctl():
    for phase, action in sorted(guidance_text.PAIRS):
        lines = _lines(_feed(phase=phase, next_action=action))
        assert any(line.startswith("停止理由: ") for line in lines), (phase, action)
        assert any(line.startswith("次の操作: ") for line in lines), (phase, action)
