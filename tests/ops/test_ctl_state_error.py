"""ctl: kill switch 欄が「状態ファイルを読めない」ときの表示・preflight。

paper は常に record_only: true を伴うので、表示は必ずその組で確かめる。state_error を先に判定する。"""
from __future__ import annotations

import io

import pytest

from agentic_fx.ops import client
from agentic_fx.ops.kill_switch_marker_view import MARKER_PENDING_NOTICE

from .test_ctl_killswitch_record_only import _StubApi, _Typed, _ok  # noqa: F401

MISSING_HEAD = "kill switch: 不明 (状態ファイルがありません)"
UNREADABLE_HEAD = "kill switch: 不明 (状態ファイルが読めません)"
STOPPED = "新規発注・指値約定・判断の起動を止めています。建玉の保護は続いています"


def _data(kill):
    return {"kill_switch": kill, "balance": 1.0, "equity": 2.0, "orders": {"active": 0}}


def _status(kill):
    return _ok(_data(kill))


def _runner(tmp_path, replies, principal=client.Principal.APPROVER):
    api = _StubApi(tmp_path, replies, principal)
    out = io.StringIO()
    return api, out, client.Runner(api, stdin=io.StringIO(""), stdout=out)


PAIRS = [
    ({"state_error": "missing", "record_only": True}, MISSING_HEAD),
    ({"state_error": "unreadable", "record_only": True}, UNREADABLE_HEAD),
    ({"state_error": "missing"}, MISSING_HEAD),
    ({"state_error": "unreadable"}, UNREADABLE_HEAD),
]


@pytest.mark.parametrize("kill,head", PAIRS)
def test_status_shows_unknown_before_record_only(kill, head):
    text = client.format_status(_data(kill))
    lines = text.splitlines()
    assert lines[0] == head
    assert STOPPED in text
    assert "『状態ファイルの復旧』" in text
    assert "記録のみ" not in text
    assert "kill switch: ok" not in text and "LATCHED" not in text
    assert "残高" in text


@pytest.mark.parametrize("kill", [
    {"state_error": "mystery", "record_only": True}, {"state_error": 5},
    {"state_error": {"x": 1}, "latched": False}])
def test_status_with_an_unknown_error_value_is_unknown_only(kill):
    text = client.format_status(_data(kill))
    assert text.splitlines()[0] == "kill switch: 不明"
    assert "mystery" not in text and STOPPED not in text and "記録のみ" not in text


@pytest.mark.parametrize("latched", [None, "yes", 1, 0])
@pytest.mark.parametrize("record_only", [False, None])
def test_status_does_not_say_ok_when_latched_is_not_a_bool(latched, record_only):
    kill = {"latched": latched, "reconcile_required": False}
    if record_only is not None:
        kill["record_only"] = record_only
    first = client.format_status(_data(kill)).splitlines()[0]
    assert first == "kill switch: 不明"


def test_status_keeps_ok_latched_and_record_only_for_a_healthy_dto():
    assert client.format_status(_data(
        {"latched": False, "reconcile_required": False})).splitlines()[0] == "kill switch: ok"
    assert client.format_status(_data(
        {"latched": True, "generation": 2, "latched_at": "t", "reconcile_required": False}
    )).splitlines()[0].startswith("kill switch: LATCHED gen=2")
    assert "記録のみ" in client.format_status(_data({"latched": False, "record_only": True}))


# ---------------------------------------------------------------- preflight

@pytest.mark.parametrize("kill,head", PAIRS)
def test_show_prints_the_unknown_sentence_and_posts_nothing(tmp_path, kill, head):
    api, out, runner = _runner(tmp_path, [_status(kill)])
    assert runner.run(client.parse(["killswitch", "reset"])) == client.RC_OK
    text = out.getvalue()
    assert head in text and "ラッチされていません" not in text
    assert "記録のみです" not in text
    assert api.sent == [("GET", "/v1/status", None)]


@pytest.mark.parametrize("kill,head", PAIRS)
def test_reset_with_a_generation_fails_before_the_approver_check_the_terminal_or_a_post(
        tmp_path, kill, head):
    api, out, runner = _runner(tmp_path, [_status(kill)], client.Principal.OPERATOR)
    with pytest.raises(client.ClientError) as caught:
        runner.run(client.parse(["killswitch", "reset", "3"]))
    assert caught.value.rc == client.RC_FAILED
    assert head in caught.value.message
    assert caught.value.message.endswith("(変更の要求は送っていません)")
    assert "ラッチされていません" not in caught.value.message
    assert api.sent == [("GET", "/v1/status", None)]
    assert out.getvalue() == ""


@pytest.mark.parametrize("latched", [None, "yes"])
def test_show_with_a_non_bool_latched_is_unknown_not_unlatched(tmp_path, latched):
    api, out, runner = _runner(tmp_path, [_status({"latched": latched, "generation": 2})])
    assert runner.run(client.parse(["killswitch", "reset"])) == client.RC_OK
    assert out.getvalue().strip() == "kill switch: 不明 (変更の要求は送っていません)"
    assert api.sent == [("GET", "/v1/status", None)]


@pytest.mark.parametrize("latched", [None, "yes"])
def test_reset_with_a_non_bool_latched_is_unknown_and_never_posts(tmp_path, latched):
    status = _status({"latched": latched, "generation": 2})
    api, out, runner = _runner(tmp_path, [status])
    with pytest.raises(client.ClientError) as caught:
        runner.run(client.parse(["killswitch", "reset", "2"]))
    assert caught.value.rc == client.RC_FAILED
    assert "不明" in caught.value.message
    assert "ラッチされていません" not in caught.value.message
    assert [item[0] for item in api.sent] == ["GET"]


@pytest.mark.parametrize("extra", [{}, {"record_only": True}])
def test_the_marker_notice_is_not_shown_when_the_state_file_is_unreadable(extra):
    kill = {"state_error": "unreadable", "reconcile_required": True, **extra}
    text = client.format_status(_data(kill))
    assert MARKER_PENDING_NOTICE not in text
