"""`afx ctl improve` の option 解釈、受理時 rc=0 の表示、停止の表示、対話シェルの引用。"""
from __future__ import annotations

import io
import re

import pytest

from agentic_fx.core.improve_supervisor import RepeatResult
from agentic_fx.ops import client
from agentic_fx.ops.contracts import Principal

from ._ctl import ctl_api, run_ctl  # noqa: F401
from ._improve_repeat_fake import FakeSupervisor

JOB = "b" * 32
DEADLINE = "2026-10-26T14:30:00+00:00"


def _ok(data):
    return client.Reply(200, data, None)


def _refused(code):
    return client.Reply(409, None, code)


class _StubApi:
    def __init__(self, root, replies, principal=Principal.OPERATOR):
        self.root = root
        self.principal = principal
        self.replies = list(replies)
        self.sent = []

    def request(self, method, path, *, body=None, params=None, idempotent=False):
        self.sent.append((method, path, body, idempotent))
        reply = self.replies[0] if len(self.replies) == 1 else self.replies.pop(0)
        return reply(method, path) if callable(reply) else reply


class _Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _progress(runs=0, mission_id=None, state="running", **extra):
    result = {"mission_id": mission_id, "runs": runs, "max_runs": 3,
              "deadline_at": DEADLINE, "phase": "waiting_slot" if runs == 0 else "running",
              "stop_requested": False}
    result.update(extra)
    return _ok({"id": JOB, "kind": "improve", "state": state, "result": result})


def _run(tmp_path, argv, replies):
    clock = _Clock()
    api = _StubApi(tmp_path, replies)
    out = io.StringIO()
    runner = client.Runner(api, stdin=io.StringIO(""), stdout=out, sleep=clock.sleep,
                           monotonic=clock.monotonic)
    rc = runner.run(client.parse(argv))
    return rc, out.getvalue(), api, clock


def _usage_rc(argv):
    with pytest.raises(client.ClientError) as caught:
        client.parse(argv)
    assert caught.value.rc == 2
    return caught.value


# ---- 文法: 期間 ----

@pytest.mark.parametrize("text,seconds", [
    ("2h", 7200), ("45m", 2700), ("1h30m", 5400), ("90m", 5400), ("24h", 86400),
    ("1m", 60)])
def test_duration_forms_are_accepted(text, seconds):
    assert client.parse(["improve", "-t", text]).args == [seconds, None, None]
    assert client.parse(["improve", f"--duration={text}"]).args == [seconds, None, None]
    assert client.parse(["improve", "--duration", text]).args == [seconds, None, None]


@pytest.mark.parametrize("text", ["30", "1.5h", "1d", "1H", "0m", " 1h", "25h", "24h1m",
                                  "", "1h ", "h", "1m1h", "-1h", "1h-1m", "０５m"])
def test_duration_violations_are_usage(text):
    _usage_rc(["improve", "-t", text])
    _usage_rc(["improve", f"--duration={text}"])


@pytest.mark.parametrize("n", range(1, 25))
def test_max_runs_in_range(n):
    assert client.parse(["improve", "-n", str(n)]).args == [None, n, None]


@pytest.mark.parametrize("text", ["0", "1001", "1.5", "abc", "-1", "+1", " 1", "", "１",
                                  "1e1", "0x1"])
def test_max_runs_violations_are_usage(text):
    _usage_rc(["improve", "-n", text])
    _usage_rc(["improve", f"--max-runs={text}"])


def test_the_three_options_combine_in_any_order():
    expected = [5400, 3, "メモ"]
    assert client.parse(["improve", "-t", "1h30m", "-c", "メモ", "-n", "3"]).args == expected
    assert client.parse(["improve", "-n", "3", "-c", "メモ", "-t", "1h30m"]).args == expected
    assert client.parse(["improve", "--comment=メモ", "--max-runs=3",
                         "--duration=1h30m"]).args == expected


@pytest.mark.parametrize("argv", [
    ["improve", "-t", "1h", "-t", "2h"],
    ["improve", "-t", "1h", "--duration", "2h"],
    ["improve", "-n", "1", "-n", "2"],
    ["improve", "-c", "a", "--comment=b"],
    ["improve", "-x"],
    ["improve", "--verbose"],
    ["improve", "-t"],
    ["improve", "-n"],
    ["improve", "-c"],
    ["improve", "--comment"],
    ["improve", "-t1h"],
    ["improve", "-t=1h"],
    ["improve", "foo"],
    ["improve", "-t", "1h", "add", "x"],
    ["improve", "-t", "1h", "add"],
    ["improve", "add"],
    ["improve", "-n", "2", "extra"],
])
def test_duplicates_unknown_missing_values_and_positionals_are_usage(argv):
    _usage_rc(argv)


@pytest.mark.parametrize("argv", [
    ["improve", "add", "idea", "-n", "3"],
    ["improve", "add", "x", "-t", "1h"],
    ["improve", "add", "-n", "3", "-c", "y"],
    ["improve", "add", "x", "--max-runs=2"],
    ["improve", "add", "x", "--comment", "y"],
    ["improve", "add", "x", "--duration=1h"],
])
def test_add_together_with_a_repeat_option_is_usage(argv):
    _usage_rc(argv)


def test_a_legacy_add_without_a_repeat_option_is_still_an_idea():
    op = client.parse(["improve", "add", "x", "y"])
    assert (op.name, op.args, op.via_alias) == ("backlog_add", ["x y"], "improve add")
    op = client.parse(["improve", "add", "x-n", "-nope", "--t=1"])
    assert (op.name, op.args) == ("backlog_add", ["x-n -nope --t=1"])
    _usage_rc(["improve", "-t", "1h", "add", "x"])


def test_the_value_of_an_option_is_always_the_next_token():
    assert client.parse(["improve", "-c", "-n"]).args == [None, None, "-n"]
    assert client.parse(["improve", "-c", "-n", "-n", "2"]).args == [None, 2, "-n"]
    assert client.parse(["improve", "-c", "--duration"]).args == [None, None, "--duration"]
    assert client.parse(["improve", "-c", "-n 5"]).args == [None, None, "-n 5"]
    assert client.parse(["improve", "--comment=--max-runs=3"]).args == [
        None, None, "--max-runs=3"]


def test_the_long_form_with_an_equals_keeps_later_equals_in_the_value():
    assert client.parse(["improve", "--comment=a=b"]).args == [None, None, "a=b"]


@pytest.mark.parametrize("comment", ["", "   ", "a\x00b", "a\x07b", "a\u00a0b",
                                     "x" * 1001, "a\u200bb"])
def test_comment_violations_are_usage(comment):
    _usage_rc(["improve", "-c", comment])
    _usage_rc(["improve", f"--comment={comment}"])


def test_comment_is_folded_like_the_daemon_does():
    assert client.parse(["improve", "-c", "  a \t b\n c  "]).args == [None, None, "a b c"]
    assert client.parse(["improve", "-c", "x" * 1000]).args[2] == "x" * 1000


def test_bare_improve_keeps_its_parse():
    op = client.parse(["improve"])
    assert op.name == "improve" and op.args == []


def test_violations_stop_before_the_key_is_read_or_a_socket_is_opened(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not connect")

    monkeypatch.setattr(client, "ApiClient", boom)
    err = io.StringIO()
    rc = client.main(["improve", "-t", "30"], root=tmp_path, stdin=io.StringIO(""),
                     stdout=io.StringIO(), stderr=err)
    assert rc == 2 and "afx ctl" in err.getvalue()
    for argv in (["improve", "-n", "1001"], ["improve", "-c"], ["improve", "-t", "1h", "-t",
                                                                "1h"]):
        assert client.main(argv, root=tmp_path, stdin=io.StringIO(""), stdout=io.StringIO(),
                           stderr=io.StringIO()) == 2


# ---- 受理で返る (単発・繰り返しとも) ----

ACCEPTED = f"job {JOB} を受理しました。状態は `afx ctl jobs get {JOB}`"


class _NoWait:
    """受理後に待たない: sleep も monotonic も呼ばれない。"""

    def sleep(self, seconds):
        raise AssertionError("improve must not wait after acceptance")

    def monotonic(self):
        raise AssertionError("improve must not wait after acceptance")


def _run_without_waiting(tmp_path, argv, replies):
    guard = _NoWait()
    api = _StubApi(tmp_path, replies)
    out = io.StringIO()
    runner = client.Runner(api, stdin=io.StringIO(""), stdout=out, sleep=guard.sleep,
                           monotonic=guard.monotonic)
    rc = runner.run(client.parse(argv))
    return rc, out.getvalue(), api


def test_bare_improve_returns_on_acceptance_and_never_reads_the_job(tmp_path):
    rc, out, api = _run_without_waiting(tmp_path, ["improve"], [
        _ok({"job_id": JOB, "state": "running"})])
    assert rc == 0
    assert api.sent == [("POST", "/v1/improve/runs", {}, True)]
    assert out.splitlines() == [ACCEPTED]


def test_comment_only_returns_on_acceptance_without_echoing_the_comment(tmp_path):
    rc, out, api = _run_without_waiting(tmp_path, ["improve", "-c", "  慎重に  "], [
        _ok({"job_id": JOB, "state": "running"})])
    assert rc == 0
    assert api.sent == [("POST", "/v1/improve/runs", {"comment": "慎重に"}, True)]
    assert out.splitlines() == [ACCEPTED]
    assert "慎重に" not in out


@pytest.mark.parametrize("argv", [["improve"], ["improve", "-c", "x"], ["improve", "-n", "2"],
                                  ["improve", "-t", "1h"]])
def test_an_unreadable_job_id_is_a_failure_and_nothing_is_read(tmp_path, argv):
    api = _StubApi(tmp_path, [_ok({"job_id": "not-a-job-id", "state": "running"})])
    runner = client.Runner(api, stdin=io.StringIO(""), stdout=io.StringIO())
    with pytest.raises(client.ClientError) as caught:
        runner.run(client.parse(argv))
    assert caught.value.rc == 1 and "job id" in caught.value.message
    assert [m for m, *_ in api.sent] == ["POST"]


def test_repeat_returns_on_acceptance_with_the_heading_from_the_arguments(tmp_path):
    rc, out, api = _run_without_waiting(
        tmp_path, ["improve", "-t", "1h30m", "-n", "3", "-c", "秘密"],
        [_ok({"job_id": JOB, "state": "running"})])
    assert rc == 0
    assert api.sent == [("POST", "/v1/improve/runs",
                         {"duration_sec": 5400, "max_runs": 3, "comment": "秘密"}, True)]
    assert out.splitlines() == [
        ACCEPTED,
        "improve を繰り返します: 期限 1h30m 後、最大 3 回、一時指示あり",
        f"各 mission の開始・終了は通知に出ます。止める: afx ctl jobs cancel {JOB} "
        "(実行中の mission は完走し、次を始めません)",
        "期限は次の mission を始める締切で、実行中の mission は最後まで走ります。",
        "daemon を再起動すると繰り返しは中断します。"]
    assert "秘密" not in out


def test_max_runs_only_shows_the_24h_default_span_and_no_comment_note(tmp_path):
    rc, out, api = _run_without_waiting(tmp_path, ["improve", "-n", "3"], [
        _ok({"job_id": JOB, "state": "running"})])
    assert rc == 0
    assert api.sent[0][2] == {"max_runs": 3}
    assert "期限 24h 後、最大 3 回" in out and "一時指示" not in out


def test_duration_only_sends_no_max_runs_and_shows_no_count_limit(tmp_path):
    rc, out, api = _run_without_waiting(tmp_path, ["improve", "-t", "2h"], [
        _ok({"job_id": JOB, "state": "running"})])
    assert rc == 0
    assert api.sent[0][2] == {"duration_sec": 7200}
    assert "期限 2h 後、回数の上限なし" in out


@pytest.mark.parametrize("argv", [["improve"], ["improve", "-n", "2"]])
@pytest.mark.parametrize("code", ["improve_running", "invalid_argument"])
def test_a_synchronous_refusal_is_rc1_and_creates_nothing(tmp_path, argv, code):
    api = _StubApi(tmp_path, [_refused(code)])
    runner = client.Runner(api, stdin=io.StringIO(""), stdout=io.StringIO())
    with pytest.raises(client.ClientError) as caught:
        runner.run(client.parse(argv))
    assert caught.value.rc == 1
    assert len(api.sent) == 1


def test_approve_reject_and_retry_still_wait_for_the_job(tmp_path):
    """improve 専用の受理処理は共通の待ちを変えない。"""
    for kind in ("approve", "reject", "retry"):
        clock = _Clock()
        api = _StubApi(tmp_path, [
            _ok({"id": JOB, "state": "running"}),
            _ok({"id": JOB, "state": "done", "result": {"outcome": "x"}})])
        runner = client.Runner(api, stdin=io.StringIO(""), stdout=io.StringIO(),
                               sleep=clock.sleep, monotonic=clock.monotonic)
        job = runner._accepted(_ok({"job_id": JOB, "state": "running"}), kind)
        assert job is not None and job["state"] == "done"
        assert [m for m, *_ in api.sent] == ["GET", "GET"]


# ---- jobs cancel / get の表示 ----

class _Yes:
    def yes(self, prompt):
        return True


def test_cancel_of_a_running_repeat_says_the_stop_was_accepted(tmp_path):
    api = _StubApi(tmp_path, [_ok({"id": JOB, "state": "running", "stop_requested": True})])
    out = io.StringIO()
    runner = client.Runner(api, stdin=io.StringIO(""), stdout=out)
    assert runner._op_job_cancel(JOB, terminal=_Yes()) == 0
    assert "停止を受け付けました。実行中の mission の終了後に止まります" in out.getvalue()


def test_cancel_of_a_queued_job_keeps_the_old_line(tmp_path):
    api = _StubApi(tmp_path, [_ok({"id": JOB, "state": "cancelled"})])
    out = io.StringIO()
    runner = client.Runner(api, stdin=io.StringIO(""), stdout=out)
    runner._op_job_cancel(JOB, terminal=_Yes())
    assert out.getvalue().strip() == f"job {JOB}: cancelled"


def test_jobs_get_shows_repeat_progress_without_a_comment(tmp_path):
    api = _StubApi(tmp_path, [_progress(2, 41, stop_requested=True,
                                        elapsed_sec=305, duration_sec=1800)])
    out = io.StringIO()
    runner = client.Runner(api, stdin=io.StringIO(""), stdout=out)
    runner.run(client.parse(["jobs", "get", JOB]))
    assert out.getvalue().strip() == (
        f"job {JOB}: improve の繰り返し: 実行中、実施 2 回 / 最大 3 回、"
        "経過 5m / 30m、残り 25m、実行中 mission #41、停止要求あり")


def test_jobs_get_of_a_finished_repeat_shows_the_last_mission_without_remaining(tmp_path):
    api = _StubApi(tmp_path, [_progress(3, 2498, state="done", phase="finished",
                                        stop_reason="max_runs",
                                        elapsed_sec=245, duration_sec=86400)])
    out = io.StringIO()
    runner = client.Runner(api, stdin=io.StringIO(""), stdout=out)
    runner.run(client.parse(["jobs", "get", JOB]))
    text = out.getvalue().strip()
    assert text.startswith(
        f"job {JOB}: improve の繰り返し: 終了、実施 3 回 / 最大 3 回、"
        "経過 4m / 24h00m、最後の mission #2498、")
    assert "残り" not in text and "実行中 mission" not in text


# ---- 対話シェル ----

def _shell(monkeypatch, text):
    seen = []

    class FakeApi:
        def __init__(self, *a, **k):
            self.principal = Principal.OPERATOR

    monkeypatch.setattr(client, "ApiClient", FakeApi)
    monkeypatch.setattr(client, "_show_home", lambda runner: ())
    monkeypatch.setattr(client.Runner, "run", lambda self, op: seen.append(op) or 0)
    out, err = io.StringIO(), io.StringIO()
    rc = client._interactive(None, Principal.OPERATOR, uid=None, stdin=io.StringIO(text),
                             stdout=out, stderr=err, sleep=lambda s: None)
    return rc, seen, out.getvalue(), err.getvalue()


@pytest.mark.parametrize("line,args", [
    ("improve -c 'a b' -n 2", [None, 2, "a b"]),
    ('improve -c "a b" -n 2', [None, 2, "a b"]),
    ("improve -c a\\ b -t 1h", [3600, None, "a b"]),
    ("improve -c \"it's\"", [None, None, "it's"]),
    ("improve -c 'say \\\"x\\\"'", [None, None, 'say \\"x\\"']),
    ('improve -c "say \\"x\\""', [None, None, 'say "x"']),
    ("improve -c '-n 5' -n 2", [None, 2, "-n 5"]),
    ("improve -c -n", [None, None, "-n"]),
])
def test_the_improve_line_uses_shell_quoting(monkeypatch, line, args):
    rc, seen, out, err = _shell(monkeypatch, line + "\n")
    assert rc == 0 and err == ""
    assert [op.args for op in seen] == [args]


def test_an_empty_comment_is_usage_and_the_shell_continues(monkeypatch):
    rc, seen, out, err = _shell(monkeypatch, "improve -c ''\nwhoami\n")
    assert rc == 0
    assert "usage" in err
    assert [op.name for op in seen] == ["whoami"]


def test_a_quote_mismatch_reports_and_continues(monkeypatch):
    rc, seen, out, err = _shell(monkeypatch, "improve -c 'oops\nwhoami\n")
    assert rc == 0
    assert "引用符が閉じていません" in err
    assert [op.name for op in seen] == ["whoami"]


def test_other_commands_still_split_on_whitespace_only(monkeypatch):
    rc, seen, out, err = _shell(
        monkeypatch, "ask what's up \\ now\nreject 3 it's \\bad\nbacklog add it's fine\n")
    assert rc == 0 and err == ""
    assert [op.args for op in seen] == [
        ["what's up \\ now"], [3, "it's \\bad"], ["it's fine"]]


def test_legacy_improve_add_keeps_whitespace_splitting(monkeypatch):
    rc, seen, out, err = _shell(monkeypatch, "improve add it's fine\n")
    assert rc == 0 and err == ""
    assert [(op.name, op.args) for op in seen] == [("backlog_add", ["it's fine"])]


def test_the_shell_refuses_add_with_a_repeat_option_and_continues(monkeypatch):
    rc, seen, out, err = _shell(monkeypatch, "improve add idea -n 3\nwhoami\n")
    assert rc == 0
    assert err.startswith("afx ctl: ") and "improve" in err
    assert [op.name for op in seen] == ["whoami"]


# ---- 実 server を通す ----

def test_a_repeat_over_the_real_server_returns_on_acceptance_with_the_job_running(ops_env):
    from ._api import make_api
    from agentic_fx.store.instance_lock import acquire_instance_lock
    import threading

    release = threading.Event()

    def repeat(*, on_progress, cancel_event, **kw):
        on_progress({"phase": "running", "runs": 1, "mission_id": 41})
        release.wait(10)
        return RepeatResult("stopped", 1, 41)

    sup = FakeSupervisor(repeat)
    api_env = make_api(ops_env, service_pid=0, service_kwargs={"improve_supervisor": sup})
    lock = acquire_instance_lock(ops_env.root / "data")
    try:
        rc, out, err = run_ctl(ops_env.root, ["improve", "-n", "2", "--idle-limit", "7", "-c", "メモ"])
        assert rc == 0, err
        assert ("improve を繰り返します: 期限 24h 後、最大 2 回、空振り 7 回で停止、一時指示あり"
                in out)
        job_id = re.search(r"job ([0-9a-f]{32}) を受理しました。状態は `afx ctl jobs get \1`",
                           out).group(1)
        assert api_env.service.get_job(Principal.OPERATOR, job_id)["state"] == "running"
        assert sup.repeat_calls[0]["max_runs"] == 2
        assert sup.repeat_calls[0]["idle_limit"] == 7
        assert sup.repeat_calls[0]["comment_holder"] is not None
        # 走行中は 2 本目を受けない。
        rc, _, err = run_ctl(ops_env.root, ["improve"])
        assert rc == 1 and "improve が既に実行中" in err
    finally:
        release.set()
        api_env.server.stop(5.0)
        lock.close()


def test_an_unlimited_repeat_job_is_summarised_without_a_count_limit():
    job = {"kind": "improve", "state": "done", "result": {
        "runs": 30, "max_runs": None, "elapsed_sec": 600, "duration_sec": 3600,
        "stop_reason": "idle_runs"}}
    assert client._repeat_job_summary(job) == (
        "improve の繰り返し: 終了、実施 30 回 (回数の上限なし)、経過 10m / 1h00m、"
        "backtest も提出も無い回が決めた回数続いたため終了しました")


def test_idle_limit_cli_requires_repeat_and_parses_long_option():
    from agentic_fx.ops.client import _parse_improve, ClientError
    assert _parse_improve(["--max-runs", "9", "--idle-limit", "3"]) == [None, 9, None, 3]
    assert _parse_improve(["--max-runs", "9"]) == [None, 9, None]
    for args in (["--idle-limit", "3"], ["-n", "3", "--idle-limit", "0"],
                 ["-n", "3", "--idle-limit", "1001"], ["-n", "3", "--idle-limit", "true"]):
        with pytest.raises(ClientError):
            _parse_improve(args)
