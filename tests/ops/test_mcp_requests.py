"""``afx_confirm`` の依頼の画面と送信、``afx_request``・``afx_config`` の道具。"""
from __future__ import annotations

import copy

import pytest

from agentic_fx.ops import mcp_confirm, mcp_requests
from agentic_fx.ops.client import MESSAGES, ClientError, Reply

from ._mcp_fake import JOB_ID, FakeDaemon, Harness, enroll, reply
from .test_mcp_server import _call

DIGEST = "0123456789abcdef" * 4
NARROW = mcp_confirm.NARROW_COLUMNS


def _stop(**changes) -> dict:
    detail = {
        "id": 12, "kind": "strategy_stop", "state": "waiting", "origin": "supervisor",
        "created_at": "2026-10-01T00:00:00+00:00", "expires_at": "2026-10-02T00:00:00+00:00",
        "decided_at": None, "decided_via": None, "finished_at": None, "outcome": None,
        "reason_text": "成績が落ちた", "digest": DIGEST,
        "target": {"name": "sma_cross", "content_hash": "a" * 64, "generation": [0, 0]},
        "before": {"deployed": True, "content_hash": "a" * 64}, "after": {"deployed": False},
        "effects": ["stops_new_signals", "discards_pending_signals",
                    "keeps_open_positions_with_sl_tp_and_expiry",
                    "cancels_pending_limit_orders", "open_positions=1",
                    "pending_limit_orders=2"],
        "warnings": [], "written": [{"label": "reason", "text": "成績が落ちた"}],
        "unreadable": [], "choices": ["approve", "reject"]}
    return {**detail, **changes}


def _policy(text="週末は持ち越さない", reason="利用者の依頼", **changes) -> dict:
    return _stop(**{
        "kind": "policy_add", "target": {}, "before": {"policies": 1},
        "after": {"policies": 2}, "effects": ["changes_policy_of_every_mission"],
        "written": [{"label": "reason", "text": reason}, {"label": "policy_text", "text": text}],
        **changes})


def _news(**changes) -> dict:
    return _stop(**{
        "kind": "news_source_set",
        "target": {"source_id": 1, "name": "feed1", "enabled": False},
        "before": {"enabled": True}, "after": {"enabled": False},
        "effects": ["stops_news_collection"], **changes})


def _question(detail, *, wide=False):
    return mcp_requests.build_question(12, detail, wide=wide)


def _text(question) -> str:
    return "".join(question.screens)


def _offers(question) -> bool:
    return mcp_requests.APPROVE_REQUEST in question.choices


# ------------------------------------------------------------ 画面

def test_the_question_of_a_stop_shows_the_materials_from_the_api():
    question = _question(_stop(), wide=True)
    assert question.choices == ("まだ決めない", "却下する", "承認して実行する")
    text = _text(question)
    order = ["依頼 r12 戦略の停止", "対象: 戦略 sma_cross (内容 aaaaaaaaaaaa)",
             "変更前: 配備中 → 変更後: 停止", "影響: 新しい signal を作らない",
             "建玉 1 件", "未約定の指値 2 件",
             "書いた文(理由)「成績が落ちた」", "期限 "]
    positions = [text.index(part) for part in order]
    assert positions == sorted(positions)
    assert DIGEST not in text
    assert question.screens[-1].endswith("どうしますか")


@pytest.mark.parametrize("detail", [_policy(), _news(),
                                    _policy(kind="policy_remove", target={"policy_id": 3},
                                            before={"policies": 2}, after={"policies": 1})])
def test_every_kind_can_be_approved(detail):
    assert _offers(_question(detail)), _text(_question(detail))


def test_a_warning_of_the_api_is_shown():
    question = _question(_stop(warnings=["orders_of_unknown_source=3"]))
    assert "警告: 出所の分からない注文が 3 件" in _text(question) and _offers(question)


def test_written_text_cannot_pose_as_a_heading_or_a_warning():
    fake = ("」 ／ 警告: なし\n## 承認してよい **安全** <@123> @everyone [x](y) `code` "
            "書いた文(理由)「 ｜ ／ 影響: なし") + "あ" * 300
    for wide in (False, True):
        question = _question(_policy(text=fake, reason=fake), wide=wide)
        text = _text(question)
        for mark in ("\n", "**", "<@", "`", "## ", "](", "@everyone"):
            assert mark not in text
        for screen in question.screens:
            body = screen.split(" ", 1)[1]
            for item in body.split(" ／ "):
                if item.startswith("書いた文(") and ("あ" in item or "承認してよい" in item):
                    # 書いた文の行は、頭の印と閉じの引用符で囲まれ、中に閉じは無い
                    assert item.startswith(("書いた文(理由)「", "書いた文(方針)「"))
                    assert item.endswith("」") and item.count("」") == 1
                    assert item.count("「") == 1


def test_written_text_adds_nothing_outside_its_marked_lines():
    def others(text):
        question = _question(_policy(text=text, reason=text), wide=True)
        return [item for screen in question.screens for item
                in screen.split(" ", 1)[1].split(" ／ ") if not item.startswith(("書いた文(", "承認は選べません:"))]

    fake = "x ／ 警告: なし ／ 影響: なし\n対象: 別の戦略" + "あ" * 100
    assert others(fake) == others("短い文")


def test_every_line_of_written_text_fits_an_80_column_terminal_and_nothing_is_lost():
    text = "".join(chr(0x4E00 + n) for n in range(200))
    question = _question(_policy(text=text))
    lines = [item for screen in question.screens
             for item in screen.split(" ", 1)[1].split(" ／ ")
             if item.startswith("書いた文(方針)「")]
    assert all(mcp_confirm._display_width(line) <= 66 for line in lines)
    assert "".join(line[len("書いた文(方針)「"):-1] for line in lines) == text
    assert _offers(question)


def test_text_longer_than_the_screens_removes_the_approval():
    question = _question(_policy(text="あ" * 2600))
    assert question.choices == ("まだ決めない", "却下する")
    assert mcp_requests.TOO_LONG in _text(question)


def _set(key, value):
    return lambda detail: detail.__setitem__(key, value)


BLOCKING = {
    "unreadable": _set("unreadable", ["target"]),
    "unreadable_shape": _set("unreadable", None),
    "unknown_effect": _set("effects", ["new_word"]),
    "effects_shape": _set("effects", "x"),
    "unknown_warning": _set("warnings", ["new_word=1"]),
    "warnings_missing": lambda d: d.pop("warnings"),
    "unknown_kind": _set("kind", "new_kind"),
    "other_number": _set("id", 13),
    "target_name": _set("target", {"name": "A b", "content_hash": "a" * 64}),
    "target_hash": _set("target", {"name": "sma_cross", "content_hash": "a"}),
    "before": _set("before", {}),
    "written_missing": _set("written", []),
    "written_unknown_label": _set("written", [{"label": "reason", "text": "x"},
                                              {"label": "note", "text": "y"}]),
    "written_twice": _set("written", [{"label": "reason", "text": "x"},
                                      {"label": "reason", "text": "y"}]),
    "written_empty": _set("written", [{"label": "reason", "text": ""}]),
    "written_oversize": _set("written", [{"label": "reason", "text": "あ " * 3000}]),
    "written_secret": _set("written", [{"label": "reason",
                                        "text": "password=" + "hunter2hunter2"}]),
}


@pytest.mark.parametrize("case", BLOCKING)
def test_unreadable_or_omitted_materials_remove_the_approval(case):
    detail = copy.deepcopy(_stop())
    assert _offers(_question(detail))
    BLOCKING[case](detail)
    question = _question(detail)
    assert question.choices == ("まだ決めない", "却下する"), _text(question)
    assert "承認は選べません:" in _text(question)
    assert "hunter2" not in _text(question)


@pytest.mark.parametrize("detail", [
    _policy(written=[{"label": "reason", "text": "x"}]),
    _policy(before={"policies": None}),
    _policy(kind="policy_remove", target={}),
    _news(target={"source_id": 1, "name": "feed1", "enabled": 0}),
    _news(before={"enabled": False})])
def test_broken_materials_of_each_kind_remove_the_approval(detail):
    assert not _offers(_question(detail))


@pytest.mark.parametrize("offered, choices", [
    ([], ("まだ決めない",)), (["reject"], ("まだ決めない", "却下する")),
    (["approve"], ("まだ決めない", "承認して実行する")), (None, ("まだ決めない",)),
    (["delete", "approve", "reject"], ("まだ決めない", "却下する", "承認して実行する"))])
def test_only_the_answers_the_api_offers_are_shown(offered, choices):
    assert _question(_stop(choices=offered)).choices == choices


# ------------------------------------------------------------ 決定

@pytest.fixture
def root(tmp_path):
    path = tmp_path / "mcp-root"
    enroll(path)
    return path


@pytest.fixture
def session(root):
    opened = []

    def make(**initialize) -> Harness:
        harness = Harness(root)
        opened.append(harness)
        harness.initialize(**initialize)
        return harness

    yield make
    for harness in opened:
        harness.close()


def _done(outcome="disabled", status="done", state="done", code=None) -> dict:
    result = None if outcome is None else {"outcome": outcome, "status": status}
    return {"id": JOB_ID, "state": state, "result": result, "result_code": code}


def test_a_request_that_is_no_longer_waiting_is_not_asked_even_with_choices(
        session, monkeypatch):
    fake = FakeDaemon(_stop(state="running")).install(monkeypatch)
    harness = session()
    harness.call("r12")
    result = harness.result()
    assert result["status"] == "running" and harness.screens() == [] and fake.posts == []


def _run(session, monkeypatch, answer=mcp_requests.APPROVE_REQUEST, *details, **daemon):
    fake = FakeDaemon(*(details or (_stop(),)))
    for key, value in daemon.items():
        setattr(fake, key, value)
    fake.install(monkeypatch)
    harness = session()
    harness.call("r12")
    return fake, harness.decide(answer)


@pytest.mark.parametrize("answer, decision", [
    (mcp_requests.APPROVE_REQUEST, "approve"), ("却下する", "reject")])
def test_the_chosen_answer_is_sent_once_with_the_digest(session, monkeypatch, answer, decision):
    fake, result = _run(session, monkeypatch, answer, job=_done())
    assert fake.posts == [("/v1/requests/12/decide",
                           {"decision": decision, "digest": DIGEST}, False)]
    assert (result["id"], result["sent"]) == ("r12", True)
    assert result["message"] == "戦略を停止しました (依頼の状態: 完了)"
    assert DIGEST not in str(result)


@pytest.mark.parametrize("answer", ["まだ決めない", "承認して配備する", "approve"])
def test_other_answers_send_nothing(session, monkeypatch, answer):
    fake, result = _run(session, monkeypatch, answer)
    assert fake.posts == [] and result["sent"] is False


def test_an_answer_that_was_not_offered_sends_nothing(session, monkeypatch):
    fake, result = _run(session, monkeypatch, mcp_requests.APPROVE_REQUEST,
                        _stop(unreadable=["orders"], choices=["reject"]))
    assert fake.posts == [] and result["sent"] is False


@pytest.mark.parametrize("change", [
    {"digest": "f" * 64}, {"effects": ["stops_new_signals"]}, {"state": "rejected"}])
def test_a_change_while_the_screen_was_open_sends_nothing(session, monkeypatch, change):
    fake, result = _run(session, monkeypatch, mcp_requests.APPROVE_REQUEST,
                        _stop(), _stop(**change))
    assert fake.posts == [] and result["sent"] is False


@pytest.mark.parametrize("detail", [
    _stop(state="done", choices=[]), _stop(choices=[]), _stop(digest="x")])
def test_nothing_is_asked_when_there_is_nothing_to_choose(session, monkeypatch, detail):
    fake = FakeDaemon(detail).install(monkeypatch)
    harness = session()
    harness.call("r12")
    assert harness.result()["sent"] is False and harness.screens() == [] and fake.posts == []


def test_a_harness_without_elicitation_is_told_to_use_discord(session, monkeypatch):
    fake = FakeDaemon(_stop()).install(monkeypatch)
    harness = session(capabilities={})
    harness.call("r12")
    result = harness.result()
    assert result["sent"] is False and "Discord" in result["message"]
    assert "afx ctl" not in result["message"] and fake.posts == []


def test_a_cancelled_screen_sends_nothing(session, monkeypatch):
    fake = FakeDaemon(_stop()).install(monkeypatch)
    harness = session()
    harness.call("r12")
    harness.send(reply(harness.to_decision(), action="cancel"))
    assert harness.result()["sent"] is False and fake.posts == []


@pytest.mark.parametrize("code, words", [
    ("payload_changed", "見せた後に内容が変わりました"),
    ("plugin_busy", "別の操作中"),
    ("invalid_state", "今の状態では実行できません")])
def test_a_job_that_did_nothing_says_why(session, monkeypatch, code, words):
    _fake, result = _run(session, monkeypatch,
                         job=_done(None, state="failed", code=code))
    assert result["sent"] is True
    assert "依頼は実行していません" in result["message"] and words in result["message"]


@pytest.mark.parametrize("job, words", [
    (_done("target_changed", "invalidated", "failed"), "対象が変わっていたので"),
    (_done("blocked", "waiting", "failed"), "依頼の状態: 待ち"),
    (_done("applied", "done"), "反映しました"),
    (_done("rejected", "rejected"), "却下しました"),
    (_done("applied_file_pending", "done", "failed", "outcome_unknown"), "まだ反映できていません"),
    (_done("expired", "expired", "failed", "invalid_state"), "期限を過ぎた"),
    (_done("new_word", "failed", "failed"), "new_word")])
def test_the_outcome_of_the_job_is_put_into_words(session, monkeypatch, job, words):
    _fake, result = _run(session, monkeypatch, job=job)
    assert result["sent"] is True and words in result["message"]


def test_a_decision_that_lost_the_race_does_not_claim_the_winners_result(session, monkeypatch):
    _fake, result = _run(session, monkeypatch, "却下する",
                         job=_done("disabled", "done", "failed", "already_decided"))
    assert result["message"].startswith("先に別の経路で決まっていて、今回の答えは使っていません")


@pytest.mark.parametrize("daemon", [
    {"job": _done(None, state="failed", code="internal")},
    {"job": _done(None, state="shutdown")},
    {"job": _done(None, state="shutdown", code="unavailable")},
    {"job": ClientError(3, "x")},
    {"post_reply": ClientError(3, MESSAGES["lost"])},
    {"post_reply": ClientError(3, MESSAGES["unavailable"])},
    {"post_reply": Reply(409, None, "outcome_unknown")},
    {"post_reply": RuntimeError("boom")}])
def test_an_unknown_result_is_said_and_not_resent(session, monkeypatch, daemon):
    fake, result = _run(session, monkeypatch, **daemon)
    assert result["sent"] is None and "結果不明" in result["message"]
    assert len(fake.posts) == 1


def test_an_unknown_result_reads_the_state_again(session, monkeypatch):
    _fake, result = _run(session, monkeypatch, mcp_requests.APPROVE_REQUEST,
                         _stop(), _stop(), _stop(state="running"),
                         post_reply=ClientError(3, MESSAGES["lost"]))
    assert result["sent"] is None and result["status"] == "running"


@pytest.mark.parametrize("post_reply", [
    Reply(409, None, "already_decided"), ClientError(3, MESSAGES["forbidden"]),
    ClientError(3, "socket がありません")])
def test_a_refused_decision_is_not_called_sent(session, monkeypatch, post_reply):
    _fake, result = _run(session, monkeypatch, post_reply=post_reply)
    assert result["sent"] is False and mcp_confirm.NOT_SENT in result["message"]


@pytest.mark.parametrize("value", ["12", "r0", "r1x", "R1", "r" + "9" * 30])
def test_other_id_forms_are_refused(session, monkeypatch, value):
    fake = FakeDaemon(_stop()).install(monkeypatch)
    harness = session()
    harness.call(value)
    assert harness.result() == {"error": "invalid arguments"} and fake.reads == 0


# ------------------------------------------------------------ 道具

def _secret() -> str:
    return "password=" + "".join(["hunter2", "hunter2"])


def test_reasons_in_the_list_are_redacted(root, daemon):
    _calls, answers = daemon
    answers["/v1/supervise/requests"] = {
        "items": [_public(reason_text=_secret())], "waiting": 1, "waiting_limit": 5}
    result = _call(root, "afx_request", {"action": "list"})
    assert "hunter2" not in str(result)

@pytest.fixture
def daemon(root, monkeypatch):
    calls: list[tuple] = []
    answers: dict = {}

    def request(_api, method, path, *, body=None, params=None, idempotent=False, resend=True):
        calls.append((method, path, body, idempotent, resend))
        answer = answers[path]
        if isinstance(answer, BaseException):
            raise answer
        return answer if isinstance(answer, Reply) else Reply(200, copy.deepcopy(answer), None)

    monkeypatch.setattr("agentic_fx.ops.client.ApiClient.request", request)
    return calls, answers


def _public(**changes) -> dict:
    keys = ("id", "kind", "state", "origin", "created_at", "expires_at", "decided_at",
            "decided_via", "finished_at", "outcome", "reason_text", "target")
    return {key: value for key, value in _stop(**changes).items() if key in keys}


@pytest.mark.parametrize("arguments, path, body", [
    ({"action": "create", "kind": "strategy_stop", "name": "sma_cross", "reason": "r"},
     "/v1/supervise/requests", {"kind": "strategy_stop", "name": "sma_cross", "reason": "r"}),
    ({"action": "create", "kind": "news_source_set", "source_id": 1, "enabled": False,
      "reason": "r"}, "/v1/supervise/requests",
     {"kind": "news_source_set", "source_id": 1, "enabled": False, "reason": "r"}),
    ({"action": "withdraw", "id": "r12"}, "/v1/supervise/requests/12/withdraw", {}),
    ({"action": "backlog_add", "text": "t"}, "/v1/supervise/tasks",
     {"action": "backlog_add", "text": "t"}),
    ({"action": "backlog_reject", "backlog_id": 4}, "/v1/supervise/tasks",
     {"action": "backlog_reject", "backlog_id": 4}),
    ({"action": "reevaluate", "name": "sma_cross"}, "/v1/supervise/tasks",
     {"action": "reevaluate", "name": "sma_cross"})])
def test_a_write_is_sent_once_with_an_idempotency_key(root, daemon, arguments, path, body):
    calls, answers = daemon
    answers[path] = ClientError(3, MESSAGES["lost"])
    result = _call(root, "afx_request", arguments)
    assert calls == [("POST", path, body, True, False)]
    assert (result["applied"], result["reason"]) == (None, "result_unknown")


@pytest.mark.parametrize("arguments", [
    {"action": "create"}, {"action": "create", "kind": "strategy_stop", "name": "a"},
    {"action": "create", "kind": "policy_add", "name": "a", "reason": "r"},
    {"action": "withdraw"}, {"action": "list", "name": "a"},
    {"action": "backlog_add", "text": "t", "reason": "r"}])
def test_wrong_arguments_are_not_sent(root, daemon, arguments):
    calls, _answers = daemon
    result = _call(root, "afx_request", arguments)
    assert (result["applied"], result["reason"]) == (False, "invalid_argument") and calls == []


def test_a_schema_error_does_not_quote_the_text(root, daemon):
    result = _call(root, "afx_request", {"action": "backlog_add", "text": {"canary": 1}})
    assert "canary" not in str(result)


def test_a_created_request_is_returned_with_its_label(root, daemon):
    _calls, answers = daemon
    answers["/v1/supervise/requests"] = {"created": True, "reason": None, "request": _public()}
    result = _call(root, "afx_request", {
        "action": "create", "kind": "strategy_stop", "name": "sma_cross", "reason": "r"})
    assert result["applied"] is True and result["request"]["id"] == "r12"
    assert "reason_text" not in result["request"]
    assert result["untrusted_text"]["reasons"] == [{"id": "r12", "reason": "成績が落ちた"}]
    assert "決めるのは利用者" in result["message"]


@pytest.mark.parametrize("reason", ["already_waiting", "too_many_waiting",
                                    "target_not_found", "no_change", "new_word"])
def test_a_request_that_was_not_created_says_why(root, daemon, reason):
    _calls, answers = daemon
    answers["/v1/supervise/requests"] = {"created": False, "reason": reason, "request": None}
    result = _call(root, "afx_request", {
        "action": "create", "kind": "policy_remove", "policy_id": 1, "reason": "r"})
    assert (result["applied"], result["reason"]) == (False, reason) and result["message"]


def test_a_policy_with_a_secret_sends_the_user_to_the_terminal(root, daemon):
    _calls, answers = daemon
    answers["/v1/supervise/requests"] = {"created": False, "reason": "secret_text",
                                         "request": None}
    result = _call(root, "afx_request", {
        "action": "create", "kind": "policy_remove", "policy_id": 1, "reason": "r"})
    assert "鍵のように見える" in result["message"] and "`afx ctl`" in result["next"]


@pytest.mark.parametrize("answer, expected", [
    (Reply(400, None, "invalid_argument"), (False, "invalid_argument")),
    (Reply(404, None, "not_found"), (False, "old_daemon")),
    (Reply(409, None, "outcome_unknown"), (None, "result_unknown")),
    (ClientError(3, MESSAGES["forbidden"]), (False, "forbidden")),
    (ClientError(3, MESSAGES["unavailable"]), (None, "result_unknown")),
    (ClientError(3, "socket がありません"), (False, "daemon_unreachable"))])
def test_failures_of_a_write_are_told_apart(root, daemon, answer, expected):
    _calls, answers = daemon
    answers["/v1/supervise/tasks"] = answer
    result = _call(root, "afx_request", {"action": "backlog_add", "text": "t"})
    assert (result["applied"], result["reason"]) == expected


@pytest.mark.parametrize("code", ["not_found", "invalid_state"])
def test_a_refused_withdrawal_is_not_an_old_daemon(root, daemon, code):
    _calls, answers = daemon
    answers["/v1/supervise/requests/12/withdraw"] = Reply(409, None, code)
    result = _call(root, "afx_request", {"action": "withdraw", "id": "r12"})
    assert (result["applied"], result["reason"]) == (False, code)
    assert ("取り下げ" in result["message"]) == (code == "invalid_state")


def test_a_refused_creation_does_not_talk_about_withdrawal(root, daemon):
    _calls, answers = daemon
    answers["/v1/supervise/requests"] = Reply(409, None, "invalid_state")
    result = _call(root, "afx_request", {
        "action": "create", "kind": "strategy_stop", "name": "alpha", "reason": "t"})
    assert (result["applied"], result["reason"]) == (False, "invalid_state")
    assert "取り下げ" not in result["message"]


def test_the_request_list_separates_the_reasons(root, daemon):
    _calls, answers = daemon
    answers["/v1/supervise/requests"] = {"items": [_public()], "waiting": 1, "waiting_limit": 5}
    result = _call(root, "afx_request", {"action": "list"})
    assert result["requests"][0]["id"] == "r12" and result["total_items"] == {"requests": 1}
    assert result["requests"][0]["target"]["content_hash"] == "a" * 12
    assert result["untrusted_text"]["reasons"][0]["reason"] == "成績が落ちた"


def test_the_approval_list_says_which_requests_are_waiting(root, daemon):
    _calls, answers = daemon
    answers["/v1/approvals"] = {"approvals": [], "total": 0}
    answers["/v1/supervise/requests"] = {
        "items": [_public(), _public(id=13, state="done")], "waiting": 1, "waiting_limit": 5}
    line = _call(root, "afx_approvals")["waiting_requests"]
    assert "1 件: r12 戦略の停止" in line and "r13" not in line and "成績" not in line
    answers["/v1/supervise/requests"] = {"items": [], "waiting": 0, "waiting_limit": 5}
    assert _call(root, "afx_approvals")["waiting_requests"] == "待ちの依頼は無い"
    answers["/v1/supervise/requests"] = Reply(404, None, "not_found")
    failed = _call(root, "afx_approvals")
    assert failed["waiting_requests"] == {"value": "不明", "reason": "old_daemon"}
    assert failed["approvals"] == []


def test_config_separates_written_text(root, daemon):
    _calls, answers = daemon
    answers["/v1/supervise/config"] = {
        "fetched_at": "x", "policies": [{"id": 1, "text": "方針", "text_truncated": False}],
        "policies_total": 1, "news_sources": [{"id": 1, "name": "feed1", "enabled": True}],
        "news_sources_total": 1,
        "backlog": [{"id": 2, "status": "open", "text": "課題", "text_truncated": False}],
        "backlog_total": 3}
    result = _call(root, "afx_config")
    assert result["news_sources"] == [{"id": 1, "name": "feed1", "enabled": True}]
    assert result["untrusted_text"]["policies"][0]["text"] == "方針"
    assert "policies" not in result and "backlog" not in result
    assert result["truncated"] is True  # 課題は 3 件のうち 1 件


def test_write_tools_and_read_tools_are_annotated(root):
    from .test_mcp_server import _rpc, _talk
    listed = _talk(root, _rpc("tools/list"))[0][0]["result"]["tools"]
    writes = {t["name"] for t in listed if t["annotations"]["readOnlyHint"] is False}
    assert writes == {"afx_confirm", "afx_improve_run", "afx_request"}


def test_final_screen_contains_material_and_decision():
    question = _question(_news(), wide=True)
    assert len(question.screens) == 1
    assert '対象: ニュース源' in question.screens[-1]
    assert 'どうしますか' in question.screens[-1]


def test_policy_invisible_character_blocks_approval():
    question = _question(_policy(text='方針\u200b本文'))
    assert not _offers(question)
    assert mcp_requests.UNSHOWABLE_TEXT in _text(question)


@pytest.mark.parametrize("text", [
    "買い／売りは 1 件まで", "週末は持ち越さない。", "①週末は持ち越さない", "全角の１０件まで",
    "⚠️ 指標の前は控える", "か\u3099"])
def test_a_policy_whose_letters_all_survive_can_be_approved(text):
    assert _offers(_question(_policy(text=text)))


@pytest.mark.parametrize("text", [
    "リスクは 1½ % まで", "½ % まで", "損失は 10² pips まで", "ATR² を使う", "手順①10 pips", "①② を守る", "1\ufe0f① 件", "①\ufe0f② 件",
    "⒈5 % まで"])
def test_a_policy_whose_numbers_would_be_misread_cannot_be_approved(text):
    question = _question(_policy(text=text))
    assert not _offers(question) and mcp_requests.UNSHOWABLE_TEXT in _text(question)


def test_the_time_in_the_users_zone_has_no_zone_mark():
    assert mcp_requests._expires(_stop(display_timezone="Asia/Tokyo")) == "期限 10/02 09:00"


@pytest.mark.parametrize(("origin", "shown"), [
    ("supervisor", ""), ("weekly", " (週次の評価が提案)"), ("new", " (作成元: 不明)")])
def test_an_origin_other_than_the_supervisor_is_shown(origin, shown):
    text = _text(_question(_stop(origin=origin)))
    assert f"依頼 r12 戦略の停止{shown} ／" in text


def test_the_reason_is_shown_when_only_rejection_is_offered():
    question = _question(_news(choices=["reject"]), wide=True)
    assert question.choices == (mcp_confirm.HOLD, mcp_confirm.REJECT)
    assert f"承認は選べません: {mcp_requests.NOT_OFFERED}" in _text(question)


def test_the_last_question_says_that_approval_is_not_offered():
    question = _question(_stop(choices=["reject"]))
    assert len(question.screens) > 1 and question.screens[-1].endswith("(承認は選べません)")


def test_removing_a_policy_does_not_depend_on_its_letters():
    detail = _policy(text="方針\u200b本文")
    detail["kind"] = "policy_remove"
    assert mcp_requests.UNSHOWABLE_TEXT not in _text(_question(detail))


@pytest.mark.parametrize(('word', 'shown'), [
    ('stops_new_signals', '新しい signal を作らない'),
    ('discards_pending_signals', '待ちの signal を捨てる'),
    ('keeps_open_positions_with_sl_tp_and_expiry', '建玉は決済せず保護を続ける'),
    ('cancels_pending_limit_orders', '未約定の指値を取り消す (paper)'),
    ('starts_news_collection', 'ニュース源の取得を始める'),
    ('stops_news_collection', 'ニュース源の取得を止める'),
    ('changes_policy_of_every_mission', 'すべての取引判断と改善の方針が変わる'),
])
def test_effect_word_mapping(word, shown):
    assert mcp_requests._EFFECT_WORDS[word] == shown


def test_final_question_obeys_width_limit():
    for detail in (_stop(), _news(), _policy(text='長い方針' * 80)):
        for screen in _question(detail).screens:
            assert mcp_confirm._display_width(screen) <= NARROW


def test_expiry_is_short_and_preserves_local_time():
    assert mcp_requests._expires(_stop(expires_at='2026-10-02T00:00:00+00:00')) == '期限 10/02 00:00 UTC'


def test_effects_keep_each_phrase_intact_when_they_span_screens():
    question = _question(_stop())
    text = ' '.join(question.screens)
    for word in _stop()['effects']:
        phrase = mcp_requests._word_line(word, mcp_requests._EFFECT_WORDS, mcp_requests._COUNT_EFFECTS)
        assert phrase in text


def test_all_shortened_word_mappings():
    assert mcp_requests._COUNT_EFFECTS == {
        'open_positions': '建玉 {} 件', 'pending_limit_orders': '未約定の指値 {} 件'}
    assert mcp_requests._ADD_EFFECT_WORDS == {
        'starts_news_collection': '次の収集から使う。取引判断と改善の材料になる'}
    assert mcp_requests._SETTINGS_EFFECTS == {
        'restarts_afx': 'afx を再起動',
        'protection_pause_seconds=40': '保護は約 40 秒止まる',
        'waits_for_improve': 'この改善が終わってから再起動する',
        'ends_improve_repeat_after_run': '改善の繰り返しは今の回で終わる。残りは再開を頼む',
        'checks_model_before_apply': '承認後にモデルを確かめ、通れば反映'}


def test_decision_falls_on_next_screen_if_it_would_exceed_the_width():
    pages = ['a' * (NARROW - mcp_confirm._PREFIX_ROOM)] * 8
    result = mcp_confirm.with_decision(pages, '決めますか', NARROW, len)
    assert result == pages + ['決めますか']
    assert all(len(screen) <= NARROW for screen in mcp_confirm.numbered(result))


def test_a_request_of_exactly_the_limit_can_be_approved(monkeypatch):
    """上限は材料の画面だけで数える。問いが次の画面に移っても、承認は選べる。"""
    detail = _policy(text="長い方針" * 80)
    screens = _question(detail).screens
    count = len(screens) - (" ／ " not in screens[-1])
    monkeypatch.setattr(mcp_requests, "MAX_REQUEST_SCREENS", count)
    assert _offers(_question(detail))
    monkeypatch.setattr(mcp_requests, "MAX_REQUEST_SCREENS", count - 1)
    assert not _offers(_question(detail))
