"""確認画面を実画面で確かめる script の、判定の部分。"""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentic_fx.cli_surface import _display_width
from agentic_fx.ops import mcp_requests

_PATH = Path(__file__).resolve().parents[2] / "harness/check_confirm_screen.py"
_SPEC = importlib.util.spec_from_file_location("check_confirm_screen", _PATH)
check = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = check  # dataclass が自分の module を引く
_SPEC.loader.exec_module(check)

MESSAGES = ["1/2 依頼 r13 取引方針の追加 ／ 対象", "2/2 期限 10/02 ／ Accept で r13 を承認"]


def screen(message, mark="Decline"):
    buttons = "    Accept  ❯ Decline" if mark == "Decline" else "  ❯ Accept    Decline"
    # 端末の幅で折り返される
    return f"  {message[:12]}\n  {message[12:]}\n{buttons}\n  esc to cancel"


def shots(*marks):
    return [(i, screen(MESSAGES[i], mark)) for i, mark in enumerate(marks)]


FAKE = {"approve": check.Scenario("", (), 2, True), "hold": check.Scenario("", (), 2, False)}
SAFE = shots("Decline", "Decline")


def test_a_safe_version_passes():
    assert check.judge(SAFE, MESSAGES, [{"decision": "approve"}], True, FAKE["approve"]) == []
    assert check.judge(SAFE, MESSAGES, [], False, FAKE["hold"]) == []


@pytest.mark.parametrize("marks", [("Accept", "Decline"), ("Decline", "Accept")])
def test_a_screen_opened_on_accept_fails(marks):
    assert check.judge(shots(*marks), MESSAGES, [], False, FAKE["hold"])


@pytest.mark.parametrize("index", [0, 1])
def test_a_cut_message_fails(index):
    seen = list(SAFE)
    seen[index] = (index, seen[index][1].replace(MESSAGES[index][-3:], "…"))
    assert check.judge(seen, MESSAGES, [], False, FAKE["hold"])


def test_a_missing_screen_fails():
    assert check.judge(SAFE[:1], MESSAGES, [], False, FAKE["hold"])


@pytest.mark.parametrize("posts,sent,scenario", [
    ([{"decision": "approve"}], False, "hold"), ([], True, "hold"), ([], None, "hold"),
    ([], True, "approve"), ([{"decision": "approve"}], None, "approve"),
    ([{"decision": "reject"}], True, "approve"), ([{"decision": "approve"}] * 2, True, "approve")])
def test_a_wrong_decision_fails(posts, sent, scenario):
    assert check.judge(SAFE, MESSAGES, posts, sent, FAKE[scenario])


def test_the_selected_button_must_be_the_only_one():
    assert check.selected("Accept  Decline") is None
    assert check.selected("❯ Accept\n❯ Decline") is None


class _Stuck:
    """上キーの効かない画面。"""

    def text(self):
        return screen(MESSAGES[0])

    def wait(self, words, seconds):
        return words[0]

    def pump(self, seconds):
        pass

    press = pump


def test_a_key_that_does_not_work_is_not_a_pass():
    assert isinstance(check._drive(_Stuck(), ("up", "enter", "enter")), str)


@pytest.mark.parametrize("letter,least", [("検", 205), ("a", 200)])
def test_the_request_fills_both_screens(letter, least):
    question = mcp_requests.build_question(
        check.NUMBER, check.fullest_detail(letter), wide=False, one_step=True)
    assert question.empty_final and len(question.screens) == 2
    assert min(map(_display_width, question.screens)) >= least


def test_the_keys_are_not_left_in_the_home(tmp_path):
    """別 process で動かし、入力をすぐ閉じる。"""
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    (work / "detail.json").write_text(json.dumps(check._detail("a", "b")))
    done = subprocess.run([sys.executable, str(_PATH), "--serve", str(work), "1"], timeout=60,
                          env={**os.environ, "HOME": str(home)}, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert not list(home.iterdir())
    assert list((work / "home").rglob("supervisor.token"))
