"""AC-20 / 28 / 53: approver 操作は stdin と /dev/tty の両方が端末のときだけ送る。

端末は実 process + pty で作る。stdin だけ pipe に差し替えた子は /dev/tty を持ったまま
になるので、「/dev/tty があっても stdin が pipe なら送らない」を直接確かめられる。
"""
from __future__ import annotations

import resource
import subprocess
import sys
from pathlib import Path

import pytest

from agentic_fx.ops.kill_switch_marker_view import MARKER_PENDING_NOTICE

from ._ctl import ctl_api, run_ctl, run_pty  # noqa: F401

CRASH_CHILD = Path(__file__).with_name("_reset_crash_child.py")
APPROVER = ["ctl", "--as", "approver"]


def _approve_rows(env):
    return [row for row in env.ops_rows()
            if row["endpoint"] == "POST /v1/approvals/{id}/approve"]


# ---------------------------------------------------------------- AC-20

def test_ac20_approve_with_piped_stdin_is_not_sent_even_with_dev_tty(ctl_api):
    env = ctl_api.env
    approval_id = env.make_plugin_approval()
    result = run_pty(env.root, APPROVER + ["approve", str(approval_id)], [],
                     stdin_pipe=f"{approval_id}\n")
    assert result.rc == 2, result.output
    assert "端末からの確認が要ります" in result.output
    assert env.approval(approval_id)["status"] == "pending"
    assert env.ops_rows() == []


def test_ac20_approve_on_terminal_sends_only_after_the_id_is_retyped(ctl_api):
    env = ctl_api.env
    approval_id = env.make_plugin_approval()
    result = run_pty(env.root, APPROVER + ["approve", str(approval_id)],
                     [("もう一度入力してください", str(approval_id))])
    assert result.rc == 0, result.output
    # 親記録と自己申告を表示してから id を求めた
    shown = result.output.split("もう一度入力してください")[0]
    assert f"approval #{approval_id} kind=plugin status=pending" in shown
    assert "--- 親が受理・記録した内容 ---" in shown
    assert "payload_sha256=" in shown
    assert f"approval #{approval_id} approved" in result.output
    row = env.approval(approval_id)
    assert (row["status"], row["decided_by"]) == ("approved", "api:approver")


def test_ac20_approve_with_wrong_id_is_not_sent(ctl_api):
    env = ctl_api.env
    approval_id = env.make_plugin_approval()
    result = run_pty(env.root, APPROVER + ["approve", str(approval_id)],
                     [("もう一度入力してください", str(approval_id + 1))])
    assert result.rc == 1, result.output
    assert "取り消しました" in result.output
    assert env.approval(approval_id)["status"] == "pending"
    assert _approve_rows(env) == []


@pytest.mark.parametrize("argv", [
    ["reject", "{id}"], ["approval", "retry", "{id}"], ["data", "resume"],
    ["killswitch", "reset", "1"],
    ["jobs", "cancel", "0" * 32]])
def test_ac20_confirmed_operations_refuse_non_terminal_stdin(ctl_api, argv):
    env = ctl_api.env
    approval_id = env.raw_approval()
    env.state.update(kill_switch_latched=True)
    tokens = [a.format(id=approval_id) for a in argv]
    rc, out, err = run_ctl(env.root, ["--as", "approver"] + tokens)
    assert (rc, out) == (2, "")
    assert "端末からの確認が要ります" in err
    assert env.ops_rows() == []
    assert env.approval(approval_id)["status"] == "pending"
    assert env.state.load().kill_switch_latched is True


def test_ac20_reject_on_terminal_asks_yes_no(ctl_api):
    env = ctl_api.env
    approval_id = env.make_plugin_approval()
    declined = run_pty(env.root, APPROVER + ["reject", str(approval_id), "理由"],
                       [("[y/N]", "")])
    assert declined.rc == 1, declined.output
    assert env.approval(approval_id)["status"] == "pending"
    accepted = run_pty(env.root, APPROVER + ["reject", str(approval_id), "理由"],
                       [("[y/N]", "y")])
    assert accepted.rc == 0, accepted.output
    assert f"approval #{approval_id} rejected" in accepted.output
    assert env.approval(approval_id)["status"] == "rejected"


def test_ac20_killswitch_reset_requires_typing_reset(ctl_api):
    env = ctl_api.env
    generation = env.state.update(kill_switch_latched=True).kill_switch_generation
    argv = APPROVER + ["killswitch", "reset", str(generation)]
    declined = run_pty(env.root, argv, [("reset と入力してください", "y")])
    assert declined.rc == 1, declined.output
    # 世代・発動時刻・equity を表示してから求める
    assert f"gen={generation}" in declined.output and "発動時刻=" in declined.output
    assert "エクイティ=" in declined.output
    assert env.state.load().kill_switch_latched is True
    accepted = run_pty(env.root, argv, [("reset と入力してください", "reset")])
    assert accepted.rc == 0, accepted.output
    assert env.state.load().kill_switch_latched is False


# ---------------------------------------------------------------- AC-28

def test_ac28_interactive_mode_confirms_every_approver_operation(ctl_api):
    env = ctl_api.env
    first = env.make_plugin_approval()
    second = env.make_plugin_approval(name="ema", mission_id=2)
    result = run_pty(env.root, APPROVER, [
        ("afx ctl> ", f"reject {first}"), ("[y/N]", "y"),
        ("afx ctl> ", f"reject {second}"), ("[y/N]", "n"),
        ("afx ctl> ", f"reject {second}"), ("[y/N]", "y"),
        ("afx ctl> ", "exit")])
    assert result.rc == 0, result.output
    assert result.output.count("[y/N]") == 3
    assert env.approval(first)["status"] == "rejected"
    assert env.approval(second)["status"] == "rejected"
    rejects = [row for row in env.ops_rows()
               if row["endpoint"] == "POST /v1/approvals/{id}/reject"
               and row["phase"] == "accepted"]
    assert len(rejects) == 2


def test_ac28_interactive_mode_runs_reads_without_confirmation(ctl_api):
    result = run_pty(ctl_api.env.root, ["ctl"], [
        ("afx ctl> ", "whoami"), ("afx ctl> ", "exit")])
    assert result.rc == 0, result.output
    assert "principal: operator" in result.output
    assert "[y/N]" not in result.output


def test_ac28_no_operation_on_non_terminal_is_usage_rc2(ctl_api):
    rc, out, err = run_ctl(ctl_api.env.root, ["--as", "approver"])
    assert (rc, out) == (2, "")
    assert "usage: afx ctl" in err


# ---------------------------------------------------------------- AC-53

def _crash_reset(env, generation: int) -> None:
    result = subprocess.run(
        [sys.executable, str(CRASH_CHILD), str(env.state._path), str(generation),
         "after_marker"],
        capture_output=True, text=True, timeout=30,
        preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_CORE, (0, 0)))
    assert result.returncode == 17, result.stderr


@pytest.fixture
def marked(ctl_api):
    env = ctl_api.env
    generation = env.state.update(kill_switch_latched=True).kill_switch_generation
    _crash_reset(env, generation)
    assert env.state.reconcile_marker() is not None
    return env, generation


def test_ac53_status_shows_the_restart_notice_for_a_pending_marker(marked):
    env, _ = marked
    rc, out, err = run_ctl(env.root, ["status"])
    assert rc == 0, err
    assert MARKER_PENDING_NOTICE in out
    assert "reconcile" not in out
    assert env.state.reconcile_marker() is not None


@pytest.mark.parametrize("argv", [["killswitch", "reconcile"],
                                  ["killswitch", "reconcile", "confirm"]])
def test_ac53_the_retired_reconcile_is_a_usage_error_and_keeps_the_marker(marked, argv):
    env, _ = marked
    before = env.state._path.read_bytes()
    result = run_pty(env.root, APPROVER + argv, [])
    assert result.rc == 2, result.output
    assert "[y/N]" not in result.output
    assert env.state.reconcile_marker() is not None
    assert env.state._path.read_bytes() == before
    assert env.ops_rows() == []


def test_ac53_reset_with_a_pending_marker_is_refused_with_the_restart_notice(marked):
    env, generation = marked
    result = run_pty(env.root, APPROVER + ["killswitch", "reset", str(generation)],
                     [])
    assert result.rc == 1, result.output
    assert MARKER_PENDING_NOTICE in result.output
    assert "reset と入力" not in result.output
    assert env.ops_rows() == []
    assert env.state.reconcile_marker() is not None
    assert env.state.load().kill_switch_latched is True
