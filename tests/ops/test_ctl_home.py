"""引数なしの `afx ctl` が出す「対応が要る項目」と、番号からの操作。"""
import io

import pytest

from agentic_fx.ops import client, ctl_home
from agentic_fx.ops.keys import Principal

from ._ctl import ctl_api, run_pty  # noqa: F401

READY = {"phase": "ready", "next_action": "none", "contacts": []}
WAITING = {"phase": "awaiting_resume", "next_action": "resume_with_ack",
           "unprocessed_positions": 2, "contacts": []}
DEPLOY = {"open": [], "attention": []}
KILL = {"record_only": True}
NONE_PENDING = {"approvals": [], "open_journals": []}
DIGEST = "ab" * 32


def _status(**over):
    return {"data": READY, "kill_switch": KILL, "plugin_deploy_ops": DEPLOY, **over}


def _row(number):
    return {"id": number, "kind": "indicator", "name": f"n{number}"}


def _home(status, approvals):
    kill = client._kill_switch(status) if isinstance(status, dict) else {}
    return ctl_home.classify(status, approvals, kill_known=client._kill_switch_is_known(kill),
                             deploy_lines=client._deploy_ops_lines)


# ---------------------------------------------------------------- 分類

def test_nothing_to_do_only_when_every_section_was_read():
    home = _home(_status(), NONE_PENDING)
    assert ctl_home.lines(home, "T") == [f"{ctl_home.NOTHING} (T に確認)"]


@pytest.mark.parametrize("status, approvals, name", [
    (None, NONE_PENDING, "価格データ"),
    (_status(data={"state": "ready"}), NONE_PENDING, "価格データ"),
    (_status(data={"phase": "ready", "next_action": "future"}), NONE_PENDING, "価格データ"),
    (_status(data={"phase": [], "next_action": "none"}), NONE_PENDING, "価格データ"),
    (_status(data={**WAITING, "unprocessed_positions": "unknown"}), NONE_PENDING, "価格データ"),
    (_status(kill_switch={}), NONE_PENDING, "kill switch"),
    (_status(kill_switch={"latched": "no"}), NONE_PENDING, "kill switch"),
    (_status(plugin_deploy_ops=None), NONE_PENDING, "配備操作"),
    (_status(plugin_deploy_ops={"open": []}), NONE_PENDING, "配備操作"),
    (_status(plugin_deploy_ops={"open": 1, "attention": []}), NONE_PENDING, "配備操作"),
    (_status(plugin_deploy_ops={"open": [None], "attention": []}), NONE_PENDING, "配備操作"),
    (_status(data={**WAITING, "contacts": [{"kind": []}]}), NONE_PENDING, "価格データ"),
    (_status(data={**WAITING, "contacts": 1}), NONE_PENDING, "価格データ"),
    (_status(data={k: v for k, v in WAITING.items() if k != "contacts"}), NONE_PENDING,
     "価格データ"),
    (_status(data={**WAITING, "contacts": [{"order_id": "3", "bar_time": "t", "kind": "sl"}]}),
     NONE_PENDING, "価格データ"),
    (_status(data={**WAITING, "contacts": [{"order_id": 3, "bar_time": "t", "kind": "new"}]}),
     NONE_PENDING, "価格データ"),
    (_status(), None, "承認待ち"),
    (_status(), {"open_journals": []}, "承認待ち"),
    (_status(), {"approvals": [{"id": "7"}], "open_journals": []}, "承認待ち"),
    (_status(), {"approvals": []}, "承認の途中の操作"),
])
def test_missing_or_unknown_values_are_named_not_hidden(status, approvals, name):
    home = _home(status, approvals)
    assert name in home.unknown
    assert ctl_home.NOTHING not in "\n".join(ctl_home.lines(home, "T"))


def test_a_broken_row_does_not_hide_the_readable_ones():
    home = _home(_status(), {"approvals": [{"id": None}, _row(7)], "open_journals": []})
    assert [item.target for item in home.items] == [7] and home.unknown == ("承認待ち",)


def test_numbers_cover_the_resume_and_the_five_oldest_approvals():
    home = _home(_status(data=WAITING),
                 {"approvals": [_row(n) for n in range(1, 7)], "open_journals": []})
    assert [item.op for item in home.items] == ["home_resume"] + ["home_approval"] * 5
    assert [item.target for item in home.items[1:]] == [1, 2, 3, 4, 5]
    assert any("続き" in text for text in home.notices)
    assert "  2. 候補の承認待ち  #1 indicator n1" in ctl_home.lines(home, "T")


@pytest.mark.parametrize("status, text", [
    (_status(data={**READY, "phase": "stopped", "next_action": "restore_source"}), "停止理由"),
    (_status(kill_switch={"state_error": "unreadable"}), "状態ファイル"),
    (_status(kill_switch={"latched": True}), "kill switch が作動"),
    (_status(plugin_deploy_ops={"unavailable": True, "reason": "database_error"}), "配備操作"),
    (_status(plugin_deploy_ops={"open": [{"name": "x"}], "attention": []}), "配備操作が未完"),
])
def test_conditions_without_a_numbered_action_are_notices(status, text):
    home = _home(status, NONE_PENDING)
    assert home.items == () and any(text in line for line in home.notices)


# ---------------------------------------------------------------- 対話

class _Tty(io.StringIO):
    def isatty(self):
        return True


class _Terminal:
    def __init__(self, answers):
        self.answers = list(answers)
        self.asked = []

    def ask(self, prompt, **_kwargs):
        self.asked.append(prompt)
        return self.answers.pop(0)

    def yes(self, prompt):
        return self.ask(prompt) == "y"

    def close(self):
        pass


class _Daemon:
    """path ごとに用意した応答を順に返し (最後の物は繰り返す)、主体と要求を記録する。"""

    def __init__(self, monkeypatch, *, status, approvals=NONE_PENDING, detail=None, answers=()):
        self.replies = {"/v1/status": list(status), "/v1/approvals": [approvals],
                        "/v1/approvals/7": [detail]}
        self.sent = []
        self.terminal = _Terminal(answers)
        daemon = self

        class Api:
            def __init__(self, root, principal, *, uid=None):
                self.root, self.principal = root, principal

            def request(self, method, path, *, body=None, params=None, idempotent=False):
                daemon.sent.append((self.principal, method, path, body))
                if method == "POST":
                    return client.Reply(200, {"request_outcome": "new"}, None)
                queue = daemon.replies[path]
                reply = queue.pop(0) if len(queue) > 1 else queue[0]
                if isinstance(reply, Exception):
                    raise reply
                return client.Reply(200, reply, None)

        monkeypatch.setattr(client, "ApiClient", Api)
        monkeypatch.setattr(client.Terminal, "open", classmethod(lambda cls, stdin: self.terminal))

    def run(self, root, typed, argv=()):
        out, err = _Tty(), io.StringIO()
        rc = client.main(list(argv), root=root, stdin=_Tty(typed), stdout=out, stderr=err)
        assert rc == 0
        return out.getvalue(), err.getvalue()

    @property
    def posts(self):
        return [(principal, path, body) for principal, method, path, body in self.sent
                if method == "POST"]


def test_number_resumes_with_a_separate_approver_client(tmp_path, monkeypatch):
    waiting = _status(data=WAITING)
    daemon = _Daemon(monkeypatch, status=[waiting, waiting, waiting, _status()], answers=["y"])
    out, _ = daemon.run(tmp_path, "1\n")
    assert daemon.posts == [(Principal.APPROVER, "/v1/data/resume", {"acknowledge": True})]
    assert "2 件を確認済みとして" in daemon.terminal.asked[0]
    assert ctl_home.NOTHING in out
    assert daemon.sent[-1][0] is Principal.OPERATOR


def test_a_latch_left_while_only_recording_is_not_listed():
    home = ctl_home.classify(_status(kill_switch={"latched": True, "record_only": True}),
                             NONE_PENDING, kill_known=True, deploy_lines=lambda _d: [])
    assert home.notices == () and home.unknown == ()


@pytest.mark.parametrize("seen, answers, text", [
    ([WAITING, READY], [], ctl_home.ALREADY_DONE),
    ([WAITING, {**WAITING, "unprocessed_positions": 3}], [], ctl_home.CHANGED),
    ([WAITING, WAITING, {**WAITING, "unprocessed_positions": 3}], ["y"], ctl_home.CHANGED),
    ([WAITING, WAITING, READY], ["y"], ctl_home.ALREADY_DONE),
    ([WAITING, {"phase": "future"}], [], ctl_home.CHANGED),
    ([WAITING, {**WAITING, "contacts": [{"kind": []}]}], [], ctl_home.CHANGED),
    ([WAITING, WAITING], ["n"], ""),
])
def test_resume_sends_nothing_when_declined_or_changed(tmp_path, monkeypatch, seen, answers, text):
    daemon = _Daemon(monkeypatch, status=[_status(data=feed) for feed in seen], answers=answers)
    out, _ = daemon.run(tmp_path, "1\n")
    assert daemon.posts == [] and text in out and daemon.terminal.answers == []


def test_resume_shows_contact_times_in_the_display_zone(tmp_path, monkeypatch):
    feed = {**WAITING, "unprocessed_positions": 0, "contacts": [
        {"order_id": 3, "bar_time": "2026-12-14T23:00:00+00:00", "kind": "sl"}]}
    daemon = _Daemon(monkeypatch, status=[_status(data=feed, display_timezone="Asia/Tokyo")],
                     answers=["y"])
    out, _ = daemon.run(tmp_path, "1\n")
    assert "注文 #3 / 足 2026-12-15 08:00:00 +09:00" in out
    assert "確認済み" not in daemon.terminal.asked[0]
    assert daemon.posts[0][2] == {"acknowledge": False}


def _detail(**over):
    return {"id": 7, "kind": "indicator", "status": "pending", "payload_sha256": DIGEST, **over}


@pytest.mark.parametrize("answers, kind, body", [
    (["a", "7"], "approve", {"payload_sha256": DIGEST}),
    (["r", "y"], "reject", {}),
])
def test_approval_is_shown_once_and_decided(tmp_path, monkeypatch, answers, kind, body):
    decided = []
    monkeypatch.setattr(client.Runner, "_decide",
                        lambda self, *args, **_kw: decided.append((self.api.principal, *args)) or 0)
    daemon = _Daemon(monkeypatch, status=[_status()], detail=_detail(), answers=answers,
                     approvals={"approvals": [_row(7)], "open_journals": []})
    out, _ = daemon.run(tmp_path, "1\n")
    assert decided == [(Principal.APPROVER, kind, 7, body)]
    assert out.count("approval #7 kind=indicator") == 1


@pytest.mark.parametrize("answers, detail, text", [
    ([""], _detail(), ""), (["a", "8"], _detail(), ""), (["r", "n"], _detail(), ""),
    ([], _detail(status="approved"), ctl_home.ALREADY_DONE + " (状態: approved)"),
    ([], _detail(status="invalidated"), ctl_home.ALREADY_DONE + " (状態: invalidated)"),
    ([], _detail(status=None), ""),
    ([], _detail(status=[]), ""),
    ([], _detail(status="future"), ""),
    ([], ["not an object"], ""),
])
def test_approval_sends_nothing_when_cancelled_or_finished(tmp_path, monkeypatch, answers, detail,
                                                           text):
    daemon = _Daemon(monkeypatch, status=[_status()], detail=detail, answers=answers,
                     approvals={"approvals": [_row(7)], "open_journals": []})
    out, _ = daemon.run(tmp_path, "1\n")
    assert daemon.posts == [] and text in out and daemon.terminal.answers == []


def test_a_number_outside_the_list_runs_nothing(tmp_path, monkeypatch):
    daemon = _Daemon(monkeypatch, status=[_status()])
    _, err = daemon.run(tmp_path, "0\n1\n" + "9" * 5000 + "\n")
    assert err.count(ctl_home.NO_SUCH_NUMBER) == 3 and len(daemon.sent) == 2


def test_typed_approver_commands_still_need_the_approver_principal(tmp_path, monkeypatch):
    daemon = _Daemon(monkeypatch, status=[_status(data=WAITING)], answers=["n"])
    _, err = daemon.run(tmp_path, "1\ndata resume\n")
    assert client.MESSAGES["need_approver"] in err and daemon.posts == []


def test_help_works_while_the_daemon_is_stopped(tmp_path, monkeypatch):
    down = client.ClientError(client.RC_UNREACHABLE, "daemon は停止しています")
    daemon = _Daemon(monkeypatch, status=[down])
    out, err = daemon.run(tmp_path, "help\n")
    assert "daemon は停止しています" in err and ctl_home.DAEMON_HINT in out
    assert client.render_daily_help() in out and len(daemon.sent) == 1


def test_a_reply_that_is_not_an_object_is_named_and_the_session_continues(tmp_path, monkeypatch):
    daemon = _Daemon(monkeypatch, status=[["x"]], approvals="x")
    out, _ = daemon.run(tmp_path, "help\n")
    assert all(name in out for name in ("価格データ", "承認待ち", "配備操作", "kill switch"))
    assert client.render_daily_help() in out


def test_a_failed_approval_read_is_named(tmp_path, monkeypatch):
    daemon = _Daemon(monkeypatch, status=[_status()],
                     approvals=client.ClientError(client.RC_FAILED, "busy"))
    out, _ = daemon.run(tmp_path, "")
    assert "確認できない欄: 承認待ち" in out and ctl_home.NOTHING not in out


# ---------------------------------------------------------------- 実 UDS と実端末

def test_numbers_decide_real_approvals_from_an_operator_session(ctl_api):  # noqa: F811
    env = ctl_api.env
    first = env.make_plugin_approval()
    second = env.make_plugin_approval(name="ema", mission_id=2)
    result = run_pty(env.root, ["ctl"], [
        (f"#{first} ", "1"), ("戻るは Enter", "a"), ("もう一度入力してください", str(first)),
        (f"1. 候補の承認待ち  #{second} ", "1"), ("戻るは Enter", "r"), ("[y/N]", "y"),
        ("afx ctl> ", f"reject {first}"), ("afx ctl> ", "exit")])
    assert result.rc == 0, result.output
    assert env.approval(first)["status"] == "approved"
    assert env.approval(second)["status"] == "rejected"
    assert client.MESSAGES["need_approver"] in result.output
