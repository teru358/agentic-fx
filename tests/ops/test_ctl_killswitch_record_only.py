"""`afx ctl killswitch` の paper (記録のみ) への案内: preflight と server 拒否の写像。

preflight は approver・端末の検査の前に status を 1 回読み、記録のみなら何も送らず固定文を返す。
記録のみでなければ従来の検査と処理へ進む。拒否の写像は detail が厳密に "record_only" のときだけ。"""
from __future__ import annotations

import io
import threading

import httpx
import pytest

from agentic_fx.core.paper_dd import PaperDDHealth
from agentic_fx.ops import client, paper_dd_view
from agentic_fx.ops.contracts import Principal

from ._ctl import ctl_api, run_ctl  # noqa: F401

NOT_SENT = ("paper の DD kill switch は記録のみです。取引は止まらず、"
            "解除や HWM の付け直しの操作は要りません (変更の要求は送っていません)")
UNCHANGED = ("paper の DD kill switch は記録のみです。取引は止まらず、"
             "解除や HWM の付け直しの操作は要りません (何も変えていません)")


class _StubApi:
    def __init__(self, root, replies, principal=Principal.OPERATOR):
        self.root = root
        self.principal = principal
        self.replies = list(replies)
        self.sent = []

    def request(self, method, path, *, body=None, params=None, idempotent=False):
        self.sent.append((method, path, body))
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply


class _Typed:
    def __init__(self, word):
        self.word = word

    def ask(self, _prompt):
        return self.word

    def yes(self, _prompt):
        return True


def _ok(data):
    return client.Reply(200, data, None)


def _status(**kill):
    return _ok({"kill_switch": kill, "equity": 1000})


RECORD_ONLY = _status(latched=False, generation=5, reconcile_required=False, record_only=True)
LATCHED = _status(latched=True, generation=3, latched_at="t", reconcile_required=False)


def _runner(tmp_path, replies, principal=Principal.OPERATOR, stdout=None):
    api = _StubApi(tmp_path, replies, principal)
    out = stdout if stdout is not None else io.StringIO()
    return api, out, client.Runner(api, stdin=io.StringIO(""), stdout=out)


def test_the_fixed_sentences_are_the_ones_the_design_names():
    assert paper_dd_view.RECORD_ONLY_NOT_SENT == NOT_SENT
    assert paper_dd_view.RECORD_ONLY_UNCHANGED == UNCHANGED


# ---------------------------------------------------------------- preflight

@pytest.mark.parametrize("principal", [Principal.OPERATOR, Principal.APPROVER])
def test_show_for_a_record_only_daemon_prints_the_notice_and_returns_ok(tmp_path, principal):
    api, out, runner = _runner(tmp_path, [RECORD_ONLY], principal)
    assert runner.run(client.parse(["killswitch", "reset"])) == client.RC_OK
    assert out.getvalue().strip() == NOT_SENT
    assert api.sent == [("GET", "/v1/status", None)]


@pytest.mark.parametrize("principal", [Principal.OPERATOR, Principal.APPROVER])
@pytest.mark.parametrize("argv", [["killswitch", "reset", "5"], ["killswitch", "reconcile"],
                                  ["killswitch", "reconcile", "confirm"]])
def test_reset_and_reconcile_for_a_record_only_daemon_fail_before_any_check_or_post(
        tmp_path, argv, principal):
    api, out, runner = _runner(tmp_path, [RECORD_ONLY], principal)
    with pytest.raises(client.ClientError) as caught:
        runner.run(client.parse(argv))
    assert caught.value.rc == client.RC_FAILED
    assert caught.value.message == NOT_SENT
    assert "approver" not in caught.value.message and "端末" not in caught.value.message
    assert api.sent == [("GET", "/v1/status", None)]
    assert out.getvalue() == ""


@pytest.mark.parametrize("argv", [["killswitch", "reset", "3"], ["killswitch", "reconcile"]])
def test_a_latch_status_goes_on_to_the_approver_check(tmp_path, argv):
    api, _, runner = _runner(tmp_path, [LATCHED], Principal.OPERATOR)
    with pytest.raises(client.ClientError) as caught:
        runner.run(client.parse(argv))
    assert caught.value.rc == client.RC_UNREACHABLE
    assert "approver の権限が要ります" in caught.value.message
    assert api.sent == [("GET", "/v1/status", None)]


@pytest.mark.parametrize("argv", [["killswitch", "reset", "3"], ["killswitch", "reconcile"]])
def test_a_latch_status_goes_on_to_the_terminal_check(tmp_path, argv):
    api, _, runner = _runner(tmp_path, [LATCHED], Principal.APPROVER)
    with pytest.raises(client.ClientError) as caught:
        runner.run(client.parse(argv))
    assert caught.value.rc == client.RC_USAGE
    assert caught.value.message == client.MESSAGES["need_terminal"]
    assert api.sent == [("GET", "/v1/status", None)]


def test_show_for_a_latch_daemon_keeps_its_text_and_reads_status_once(tmp_path):
    api, out, runner = _runner(tmp_path, [LATCHED])
    assert runner.run(client.parse(["killswitch", "reset"])) == client.RC_OK
    assert "kill switch は LATCHED です (gen=3" in out.getvalue()
    assert "killswitch reset 3" in out.getvalue()
    assert api.sent == [("GET", "/v1/status", None)]


def test_show_for_an_unlatched_latch_daemon_keeps_its_text(tmp_path):
    _, out, runner = _runner(tmp_path, [_status(latched=False, generation=2)])
    assert runner.run(client.parse(["killswitch", "reset"])) == client.RC_OK
    assert out.getvalue().strip() == "kill switch はラッチされていません"


@pytest.mark.parametrize("flag", [False, None, "yes", 1])
def test_only_a_true_record_only_flag_counts(tmp_path, flag):
    _, out, runner = _runner(tmp_path, [_status(latched=False, generation=2, record_only=flag)])
    assert runner.run(client.parse(["killswitch", "reset"])) == client.RC_OK
    assert out.getvalue().strip() == "kill switch はラッチされていません"


@pytest.mark.parametrize("argv", [["killswitch", "reset"], ["killswitch", "reset", "3"],
                                  ["killswitch", "reconcile"]])
def test_a_status_failure_is_returned_as_it_is_without_the_approver_guidance(tmp_path, argv):
    api, _, runner = _runner(tmp_path, [client.Reply(409, None, "invalid_state")])
    with pytest.raises(client.ClientError) as caught:
        runner.run(client.parse(argv))
    assert caught.value.rc == client.RC_FAILED
    assert "approver" not in caught.value.message
    assert api.sent == [("GET", "/v1/status", None)]


def test_an_unreachable_daemon_is_returned_as_it_is(tmp_path):
    failure = client.ClientError(client.RC_UNREACHABLE, "daemon に届きません")
    api, _, runner = _runner(tmp_path, [failure])
    with pytest.raises(client.ClientError) as caught:
        runner.run(client.parse(["killswitch", "reconcile"]))
    assert caught.value is failure
    assert api.sent == [("GET", "/v1/status", None)]


@pytest.mark.parametrize("argv", [["data", "resume"], ["approve", "1"], ["reject", "1"],
                                  ["approval", "retry", "1"]])
def test_other_approver_operations_still_refuse_an_operator_without_connecting(tmp_path, argv):
    api, _, runner = _runner(tmp_path, [RECORD_ONLY])
    with pytest.raises(client.ClientError) as caught:
        runner.run(client.parse(argv))
    assert caught.value.rc == client.RC_UNREACHABLE
    assert api.sent == []


# ---------------------------------------------------------------- detail の写像

@pytest.mark.parametrize("detail,mapped", [
    ("record_only", True), (None, False), ("other", False), ("Record_Only", False),
    ("record_only ", False), (True, False), (5, False), (["record_only"], False)])
def test_reset_maps_only_the_exact_record_only_detail(tmp_path, detail, mapped):
    api, _, runner = _runner(tmp_path, [LATCHED, client.Reply(409, None, "invalid_state", detail)],
                             Principal.APPROVER)
    with pytest.raises(client.ClientError) as caught:
        runner._op_killswitch_reset(3, terminal=_Typed("reset"))
    assert caught.value.rc == client.RC_FAILED
    if mapped:
        assert caught.value.message == UNCHANGED
    else:
        assert "状態が不確定です" in caught.value.message


@pytest.mark.parametrize("detail,mapped", [
    ("record_only", True), (None, False), ("other", False), (True, False), (5, False)])
def test_reconcile_maps_only_the_exact_record_only_detail(tmp_path, detail, mapped):
    marker = _status(latched=True, generation=3, reconcile_required=True, file_latched=True)
    api, _, runner = _runner(tmp_path, [marker, client.Reply(409, None, "invalid_state", detail)],
                             Principal.APPROVER)
    with pytest.raises(client.ClientError) as caught:
        runner._op_killswitch_reconcile(terminal=_Typed("y"))
    assert caught.value.rc == client.RC_FAILED
    if mapped:
        assert caught.value.message == UNCHANGED
    else:
        assert caught.value.message == client.error_text("invalid_state")


def test_the_mapping_does_not_leak_into_other_operations_or_codes(tmp_path):
    api, _, runner = _runner(tmp_path, [client.Reply(409, None, "invalid_state", "record_only")],
                             Principal.APPROVER)
    with pytest.raises(client.ClientError) as caught:
        runner._op_data_resume(False, terminal=_Typed("y"))
    assert caught.value.message == client.error_text("invalid_state")
    api, _, runner = _runner(tmp_path, [LATCHED, client.Reply(409, None, "generation_mismatch",
                                                              "record_only")], Principal.APPROVER)
    with pytest.raises(client.ClientError) as caught:
        runner._op_killswitch_reset(3, terminal=_Typed("reset"))
    assert UNCHANGED not in caught.value.message


@pytest.mark.parametrize("detail", ["record_only", 7, ["x"], None])
def test_the_reply_keeps_the_error_detail_as_the_server_sent_it(detail):
    error = {"code": "invalid_state"}
    if detail is not None:
        error["detail"] = detail
    reply = client._reply(httpx.Response(409, json={"ok": False, "error": error}))
    assert reply.code == "invalid_state" and reply.data is None
    assert reply.detail == detail


# ---------------------------------------------------------------- 実 server

def _record_only(api):
    api.service._paper_dd_health = PaperDDHealth(threading.RLock())


def test_the_real_daemon_in_record_only_answers_every_form_without_a_request_row(ctl_api):
    _record_only(ctl_api)
    env = ctl_api.env
    rc, out, err = run_ctl(env.root, ["killswitch", "reset"])
    assert (rc, out.strip(), err) == (0, NOT_SENT, "")
    for argv in (["killswitch", "reset", "1"], ["killswitch", "reconcile"]):
        rc, out, err = run_ctl(env.root, argv)
        assert rc == 1 and out == ""
        assert NOT_SENT in err and "approver" not in err
    assert env.ops_rows() == []


def test_the_real_daemon_in_record_only_maps_the_server_refusal(ctl_api):
    """preflight を通った後に daemon が記録のみだった場合 (競合) も、server の拒否は固定文に写る。"""
    _record_only(ctl_api)
    env = ctl_api.env
    http = ctl_api.client(Principal.APPROVER)

    class _Racing(_StubApi):
        def request(self, method, path, *, body=None, params=None, idempotent=False):
            if method == "GET":
                return super().request(method, path, body=body, params=params)
            self.sent.append((method, path, body))
            return client._reply(http.post(path, json=body or {}))

    for operation, call in (
            ("reset", lambda runner: runner._op_killswitch_reset(1, terminal=_Typed("reset"))),
            ("reconcile", lambda runner: runner._op_killswitch_reconcile(terminal=_Typed("y")))):
        marker = _status(latched=True, generation=1, latched_at="t", reconcile_required=True,
                         file_latched=True)
        api = _Racing(env.root, [marker], Principal.APPROVER)
        runner = client.Runner(api, stdin=io.StringIO(""), stdout=io.StringIO())
        with pytest.raises(client.ClientError) as caught:
            call(runner)
        assert caught.value.rc == client.RC_FAILED and caught.value.message == UNCHANGED, operation
        assert [m for m, *_ in api.sent] == ["GET", "POST"]


@pytest.mark.parametrize("argv", [["killswitch", "reset", "1"], ["killswitch", "reconcile"]])
def test_operator_is_refused_the_latch_operations_after_only_the_status_read(ctl_api, argv):
    env = ctl_api.env
    rc, out, err = run_ctl(env.root, argv)
    assert (rc, out) == (3, "")
    assert "approver の権限が要ります" in err
    assert env.ops_rows() == []
