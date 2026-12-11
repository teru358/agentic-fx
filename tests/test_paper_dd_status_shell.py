"""shell の status: paper の DD 記録専用の表示 (LATCH は従来のまま)。"""
from __future__ import annotations

from types import SimpleNamespace

from tests.test_commands import _commands

BLOCK = {"record_only": True,
         "account_record": {"state": "failed", "since": "2026-11-19T12:00:00+00:00",
                            "failures": 2, "last_reason": None},
         "trips": {"count": 1, "rate_sum": 10.0, "last_id": 7,
                   "tripped_at": "2026-11-19T11:00:00+00:00", "last_rate": 10.0},
         "manual_rebases": {"count": 0, "rate_sum": 0.0},
         "cumulative": {"rate_sum": 10.0, "limit_pct": 30.0, "warning": False}}


def test_shell_status_shows_record_only_and_the_account_record(tmp_path):
    _, _, _, cmds = _commands(tmp_path)
    cmds.ops_service = SimpleNamespace(record_only=True, paper_dd_status=lambda: BLOCK)
    out = cmds.dispatch("status")
    assert "kill switch: 記録のみ (paper)" in out
    assert "口座記録: 故障" in out and "回数 2" in out
    assert "直近 #7" in out and "killswitch reset" not in out


def test_shell_status_for_live_is_unchanged(tmp_path):
    _, _, _, cmds = _commands(tmp_path)
    cmds.ops_service = SimpleNamespace(record_only=False, paper_dd_status=lambda: None)
    out = cmds.dispatch("status")
    assert "kill switch: ok" in out and "口座記録" not in out



def test_shell_status_for_record_only_shows_a_leftover_latch_only_as_a_diagnostic(tmp_path):
    _, state, _, cmds = _commands(tmp_path)
    state.update(kill_switch_latched=True)
    cmds.ops_service = SimpleNamespace(record_only=True, paper_dd_status=lambda: BLOCK)
    out = cmds.dispatch("status")
    assert out.splitlines()[1] == "kill switch: 記録のみ (paper)"
    assert "旧ラッチの残り" in out and "LATCHED" not in out


def test_shell_status_names_the_residual_cause(tmp_path):
    _, _, _, cmds = _commands(tmp_path)
    block = {**BLOCK, "account_record": {**BLOCK["account_record"], "cause": "residual"}}
    cmds.ops_service = SimpleNamespace(record_only=True, paper_dd_status=lambda: block)
    out = cmds.dispatch("status")
    assert "未確定の書込みが接続に残ったことがあります" in out
    assert "止まっていた可能性" in out and "残っている" not in out
    plain = SimpleNamespace(record_only=True, paper_dd_status=lambda: BLOCK)
    cmds.ops_service = plain
    assert "未確定" not in cmds.dispatch("status")
