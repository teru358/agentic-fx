"""状態ファイルを読めないときの表示文の純関数: 理由・止める範囲・次の操作・起動の案内。"""
import pytest

from agentic_fx.ops import state_error_view as view
from agentic_fx.store.state import (
    LockUnavailable, StateError, StateLockCancelled, StateLockTimeout, StateMissing)


@pytest.mark.parametrize("value,reason", [
    ("missing", "状態ファイルがありません"), ("unreadable", "状態ファイルが読めません")])
def test_a_known_value_names_the_reason_the_scope_and_the_next_step(value, reason):
    lines = view.lines(value)
    assert lines[0] == f"kill switch: 不明 ({reason})"
    assert "新規発注・指値約定・判断の起動を止めています。建玉の保護は続いています" in lines[1]
    assert "docs/operations/bot-and-killswitch.md の『状態ファイルの復旧』" in lines[2]
    assert "daemon は止めないでください" in lines[2]


@pytest.mark.parametrize("value", ["bogus-value", "MISSING", "", 7, None, ["missing"], {"a": 1}])
def test_an_unknown_value_is_just_unknown_and_never_echoed(value):
    assert view.lines(value) == ["kill switch: 不明"]
    assert view.reason_of(value) is None
    assert "bogus" not in "\n".join(view.lines(value))


@pytest.mark.parametrize("kill,expected", [
    ({"state_error": "missing"}, True), ({"state_error": "zzz"}, True),
    ({"state_error": 3}, True), ({"latched": False}, False), ({"state_error": None}, False),
    ({}, False), (None, False), ("x", False)])
def test_has_state_error_does_not_care_about_the_value(kill, expected):
    assert view.has_state_error(kill) is expected


def test_the_refusal_sentences_say_nothing_was_changed_or_sent():
    assert view.unchanged("missing").endswith("(何も変えていません)")
    assert view.not_sent("unreadable").endswith("(変更の要求は送っていません)")
    assert "不明 (状態ファイルが読めません)" in view.not_sent("unreadable")


@pytest.mark.parametrize("exc,kind", [
    (StateMissing("x"), "missing"), (StateError("x"), "unreadable"),
    (LockUnavailable("x"), "unreadable"), (ValueError("x"), "unreadable"),
    (OSError("x"), "unreadable"), (RecursionError(), "unreadable"),
    (StateLockTimeout("x"), None), (StateLockCancelled("x"), None)])
def test_failure_kind_uses_the_shared_classifier_and_leaves_lock_waits_alone(exc, kind):
    assert view.failure_kind(exc) == kind


def test_a_broken_state_never_recommends_afx_init_at_startup():
    broken = view.startup_message("unreadable")
    assert "afx init" not in broken
    assert "状態ファイルが読めません" in broken and "『状態ファイルの復旧』" in broken


def test_a_missing_state_recommends_afx_init_only_for_a_first_install():
    text = view.startup_message("missing")
    assert "状態ファイルがありません" in text and "『状態ファイルの復旧』" in text
    assert "初めての導入なら `uv run afx init`" in text
