"""確認画面を実画面で確かめる script の、判定の部分。"""
import importlib.util
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "harness/check_confirm_screen.py"
_SPEC = importlib.util.spec_from_file_location("check_confirm_screen", _PATH)
check = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check)

MESSAGES = ["1/2 依頼 r13 取引方針の追加 ／ 対象", "2/2 期限 10/02 ／ Accept で r13 を承認"]


def screen(message, mark="Decline"):
    buttons = "    Accept  ❯ Decline" if mark == "Decline" else "  ❯ Accept    Decline"
    # 端末の幅で折り返される
    return f"  {message[:12]}\n  {message[12:]}\n{buttons}\n  esc to cancel"


def shots(*marks):
    return [(i, screen(MESSAGES[i], mark)) for i, mark in enumerate(marks)]


def test_a_safe_version_passes():
    assert check.judge(shots("Decline", "Decline"), MESSAGES, [{"decision": "approve"}], True) == []
    assert check.judge(shots("Decline"), MESSAGES, [], False) == []


@pytest.mark.parametrize("marks", [("Accept", "Decline"), ("Decline", "Accept")])
def test_a_screen_opened_on_accept_fails(marks):
    assert check.judge(shots(*marks), MESSAGES, [], False)


@pytest.mark.parametrize("index", [0, 1])
def test_a_cut_message_fails(index):
    seen = shots("Decline", "Decline")
    seen[index] = (index, seen[index][1].replace(MESSAGES[index][-3:], "…"))
    assert check.judge(seen, MESSAGES, [], False)


@pytest.mark.parametrize("posts,expected", [
    ([{"decision": "approve"}], False), ([], True), ([{"decision": "reject"}], True),
    ([{"decision": "approve"}] * 2, True)])
def test_a_wrong_decision_fails(posts, expected):
    assert check.judge(shots("Decline", "Decline"), MESSAGES, posts, expected)


def test_the_selected_button_must_be_the_only_one():
    assert check.selected("Accept  Decline") is None
    assert check.selected("❯ Accept\n❯ Decline") is None


def test_the_request_fills_both_screens():
    from agentic_fx.cli_surface import _display_width
    from agentic_fx.ops import mcp_requests
    screens = mcp_requests.build_question(
        check.NUMBER, check.fullest_detail(), wide=False, one_step=True).screens
    assert len(screens) == 2 and min(map(_display_width, screens)) >= 205
