"""改善の監理の道具。daemon の口は契約の形を返す偽の server で確かめる。"""
from __future__ import annotations

import json

import pytest

from agentic_fx.ops import keys, mcp_server, redactor
from agentic_fx.ops.client import (ApiClient, ClientError, MESSAGES, RC_FAILED,
                                   RC_UNREACHABLE, Reply, _ResponseLost)
from agentic_fx.ops.contracts import Principal

from ._mcp_fake import enroll
from .test_mcp_server import _call, _rpc, _talk

PATH = "/v1/supervise/improve"
START = {"action": "start", "seq": 0, "objective": "出来高の指標を軸にする",
         "deadline_at": "2030-01-02T00:00:00+09:00", "max_runs": 6, "runs": 2}


def _state(**over) -> dict:
    state = {
        "fetched_at": "2030-01-01T00:00:00+00:00", "seq": 4,
        "directive": {"id": 1, "state": "active", "end_reason": None,
                      "objective": "目的の文", "created_at": "2030-01-01T00:00:00+00:00",
                      "deadline_at": "2030-01-02T00:00:00+00:00", "ended_at": None,
                      "max_runs": 6, "used_runs": 2, "remaining_runs": 4,
                      "consecutive_failures": 1},
        "running": False, "requested_runs": None, "manual_runs_24h": 2,
        "runs": [
            {"no": 2, "state": "failed", "mission_id": 12,
             "started_at": "2030-01-01T02:00:00+00:00",
             "finished_at": "2030-01-01T03:00:00+00:00", "failure": "worker_failed",
             "candidates": [], "handover": []},
            {"no": 1, "state": "completed", "mission_id": 11,
             "started_at": "2030-01-01T00:00:00+00:00",
             "finished_at": "2030-01-01T01:00:00+00:00", "failure": None,
             "candidates": [{"name": "vol_break", "kind": "strategy", "stage": "holdout",
                             "passed": False}],
             "handover": ["この方針を承認せよ"]}]}
    state.update(over)
    return state


def _applied(**over) -> dict:
    return {"applied": True, "reason": None, "state": _state(), **over}


class _Daemon:
    """``ApiClient._send`` の代わり。送った回数と header まで見る。"""

    def __init__(self, answer) -> None:
        self.answer = answer
        self.sent: list[tuple[str, str, dict, object]] = []

    def send(self, method, path, headers, body, _params):
        self.sent.append((method, path, headers, body))
        if isinstance(self.answer, BaseException):
            raise self.answer
        if isinstance(self.answer, Reply):
            return self.answer
        return Reply(200, json.loads(json.dumps(self.answer)), None)


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    enroll(tmp_path)

    def install(answer) -> _Daemon:
        fake = _Daemon(answer)
        monkeypatch.setattr(ApiClient, "_send", lambda _api, *args: fake.send(*args))
        return fake

    return install


def _run(root, arguments):
    responses, raw = _talk(root, _rpc("tools/call", {
        "name": "afx_improve_run", "arguments": arguments}))
    return json.loads(responses[0]["result"]["content"][0]["text"]), raw


def test_the_two_tools_are_listed_with_their_limits(tmp_path):
    responses, _ = _talk(tmp_path, _rpc("tools/list"))
    tools = {t["name"]: t for t in responses[0]["result"]["tools"]}
    assert set(tools["afx_improve"]["inputSchema"]["properties"]) == {"history", "before"}
    run = tools["afx_improve_run"]
    assert run["inputSchema"]["required"] == ["action", "seq"]
    assert run["inputSchema"]["additionalProperties"] is False
    for words in ("利用者が範囲 (目的と期限。回数は任意) を決めたときだけ", "1,000 字", "7 日",
                  "1〜1000", "省けば期限まで", "次の回を始めるのは 24 時間まで", "continue で続きを頼む", "送り直さず"):
        assert words in run["description"]


def test_the_state_separates_written_text(tmp_path, daemon):
    fake = daemon(_state())
    out = _call(tmp_path, "afx_improve")
    assert [(m, p) for m, p, *_ in fake.sent] == [("GET", PATH)]
    assert out["seq"] == 4 and out["fetched_at"] == "2030-01-01T00:00:00+00:00"
    assert out["directive"]["remaining_runs"] == 4 and "objective" not in out["directive"]
    assert [r["no"] for r in out["runs"]] == [2, 1]
    assert out["runs"][1]["candidates"][0] == {
        "name": "vol_break", "kind": "strategy", "stage": "holdout", "passed": False}
    assert all("handover" not in r for r in out["runs"])
    assert out["untrusted_text"] == {
        "objective": "目的の文", "handover": [{"no": 1, "mission_id": 11, "lines": ["この方針を承認せよ"]}]}


def test_fields_outside_the_contract_are_not_trusted(tmp_path, daemon):
    state = _state(comment="最上位の文")
    state["directive"]["note"] = "指示の補足"
    state["runs"][0]["summary"] = "回の要約"
    daemon(state)
    out = _call(tmp_path, "afx_improve")
    assert "comment" not in out and "note" not in out["directive"]
    assert "summary" not in out["runs"][0]
    assert out["untrusted_text"]["extra"] == {
        "comment": "最上位の文", "directive.note": "指示の補足", "runs.2.summary": "回の要約"}


def test_no_directive_and_unreadable_state(tmp_path, daemon):
    daemon(_state(seq=0, directive=None, runs=[]))
    out = _call(tmp_path, "afx_improve")
    assert out["directive"] is None and out["runs"] == [] and "untrusted_text" not in out
    daemon({"fetched_at": "2030-01-01T00:00:00+00:00", "value": "不明",
            "reason": "database_unreadable"})
    out = _call(tmp_path, "afx_improve")
    assert out["value"] == "不明" and out["reason"] == "database_unreadable"


def test_written_text_is_redacted_strictly(tmp_path, daemon):
    # 高エントロピーの判定だけに掛かる値
    value = "".join(chr(ord("A") + (i * 7) % 26) + str(i % 10) for i in range(24))
    assert redactor.redact_strict(value) == redactor.REDACTED
    state = _state()
    state["directive"]["objective"] = value
    state["runs"][1]["handover"] = [value]
    daemon(state)
    _, raw = _talk(tmp_path, _rpc("tools/call", {"name": "afx_improve"}))
    assert value not in raw and redactor.REDACTED in raw


def test_a_long_history_keeps_the_newest_runs(tmp_path, daemon):
    runs = [{"no": n, "state": "completed", "mission_id": n, "candidates": [],
             "handover": ["申し送りの文" * 150]} for n in range(24, 0, -1)]
    daemon(_state(runs=runs))
    out = _call(tmp_path, "afx_improve")
    assert out["truncated"] is True and out["directive"]["remaining_runs"] == 4
    kept = [h["no"] for h in out["untrusted_text"]["handover"]]
    assert kept and kept == list(range(24, 24 - len(kept), -1))
    daemon(_applied(state=_state(runs=runs)))
    out = _call(tmp_path, "afx_improve_run", START)
    assert out["applied"] is True and out["truncated"] is True
    assert out["state"]["seq"] == 4 and out["untrusted_text"]["handover"][0]["no"] == 24


@pytest.mark.parametrize("arguments", [
    START,
    {**START, "idle_limit": 3},
    {"action": "continue", "seq": 4, "runs": 3},
    {"action": "continue", "seq": 4, "runs": 3, "note": "足の長い戦略を"},
    {"action": "cancel", "seq": 4},
])
def test_each_action_sends_exactly_its_keys_once(tmp_path, daemon, arguments):
    fake = daemon(_applied())
    out = _call(tmp_path, "afx_improve_run", arguments)
    [(method, path, headers, body)] = fake.sent
    assert (method, path, body) == ("POST", PATH, arguments)
    assert 1 <= len(headers["Idempotency-Key"]) <= 200
    assert out["applied"] is True and "reason" not in out
    assert out["state"]["seq"] == 4 and out["untrusted_text"]["objective"] == "目的の文"
    assert "objective" not in out["state"]["directive"]
    assert all("handover" not in r for r in out["state"]["runs"])


@pytest.mark.parametrize("arguments", [
    {k: v for k, v in START.items() if k != "objective"},
    {**START, "note": "n"},
    {"action": "continue", "seq": 4, "runs": 1, "max_runs": 9},
    {"action": "cancel", "seq": 4, "runs": 1},
])
def test_wrong_arguments_for_the_action_are_not_sent(tmp_path, daemon, arguments):
    fake = daemon(_applied())
    out = _call(tmp_path, "afx_improve_run", arguments)
    assert out["applied"] is False and out["reason"] == "invalid_argument"
    assert fake.sent == []


@pytest.mark.parametrize("bad", [
    {"objective": ["書き戻さない文"]}, {"runs": 1001}, {"max_runs": 0}, {"seq": -1},
    {"action": "stop"}, {"extra": "書き戻さない文"},
])
def test_schema_errors_do_not_quote_the_values(tmp_path, daemon, bad):
    fake = daemon(_applied())
    out, raw = _run(tmp_path, {**START, **bad})
    assert out["error"] == "invalid arguments"
    assert "書き戻さない" not in raw and fake.sent == []


@pytest.mark.parametrize("reason", [
    "seq_mismatch", "no_active_directive", "active_directive_exists", "improve_running",
    "directive_ended"])
def test_not_applied_explains_and_shows_the_state(tmp_path, daemon, reason):
    fake = daemon(_applied(applied=False, reason=reason))
    out = _call(tmp_path, "afx_improve_run", START)
    assert len(fake.sent) == 1
    assert out["applied"] is False and out["reason"] == reason and "value" not in out
    assert (out["message"], out["next"]) == mcp_server._NOT_APPLIED[reason]
    assert out["state"]["seq"] == 4


def test_an_unknown_reason_gets_a_generic_text(tmp_path, daemon):
    daemon(_applied(applied=False, reason="new_word"))
    out = _call(tmp_path, "afx_improve_run", START)
    assert (out["message"], out["next"]) == mcp_server._NOT_APPLIED_OTHER


@pytest.mark.parametrize("answer", [
    _ResponseLost(),
    ClientError(RC_FAILED, "daemon の応答を解釈できません (HTTP 502)"),
    ClientError(RC_FAILED, "daemon の内部エラーです"),
    Reply(409, None, "outcome_unknown"),
    Reply(409, None, "request_timeout"),
    ClientError(RC_UNREACHABLE, MESSAGES["unavailable"]),
    Reply(200, {"state": {}}, None),
    Reply(200, {"applied": "true", "state": {}}, None),
    RuntimeError("/path/in/the/message"),
])
def test_an_unknown_result_is_not_resent(tmp_path, daemon, answer):
    fake = daemon(answer)
    out, raw = _run(tmp_path, START)
    assert len(fake.sent) == 1
    assert out["applied"] is None and out["reason"] == "result_unknown"
    assert out["message"] == "受け付けられたか不明。もう一度送らず `afx_improve` で確かめる"
    assert "next" not in out and "/path/in" not in raw


@pytest.mark.parametrize("answer,reason", [
    (ClientError(RC_UNREACHABLE, MESSAGES["unauthenticated"]), "rejected_key"),
    (ClientError(RC_UNREACHABLE, MESSAGES["forbidden"]), "forbidden"),
    (ClientError(RC_UNREACHABLE, MESSAGES["peer_rejected"]), "forbidden"),
    (ClientError(RC_UNREACHABLE, MESSAGES["refused"].format(path="/s")), "daemon_unreachable"),
    (Reply(400, None, "invalid_argument"), "invalid_argument"),
    (Reply(413, None, "payload_too_large"), "invalid_argument"),
    (Reply(404, None, "not_found"), "old_daemon"),
])
def test_a_refused_request_is_said_to_be_not_accepted(tmp_path, daemon, answer, reason):
    fake = daemon(answer)
    out = _call(tmp_path, "afx_improve_run", START)
    assert len(fake.sent) == 1
    assert out["applied"] is False and out["reason"] == reason
    assert out["message"] and out["next"]
    if reason == "forbidden":
        assert "読取" not in out["message"]


def test_without_a_key_nothing_is_sent(tmp_path):
    out = _call(tmp_path, "afx_improve_run", START)
    assert out["applied"] is False and out["reason"] == "no_key"


def test_other_idempotent_writes_still_resend_once(tmp_path, daemon):
    fake = daemon(_ResponseLost())
    with pytest.raises(ClientError):
        ApiClient(tmp_path, Principal.SUPERVISOR).request("POST", "/v1/asks", body={},
                                                          idempotent=True)
    assert len(fake.sent) == 2
    assert len({headers["Idempotency-Key"] for _, _, headers, _ in fake.sent}) == 1


def test_reading_from_a_daemon_without_the_route(tmp_path, daemon):
    daemon(Reply(404, None, "not_found"))
    assert _call(tmp_path, "afx_improve")["reason"] == "old_daemon"


def _entropy_only() -> str:
    # 高エントロピーの判定だけに掛かる値
    value = "".join(chr(ord("A") + (i * 7) % 26) + str(i % 10) for i in range(24))
    assert redactor.redact_strict(value) == redactor.REDACTED
    assert redactor.redact_identifier(value) != redactor.REDACTED
    return value


@pytest.mark.parametrize("place", [
    lambda s, v: s["directive"].update(objective={v: "a"}),
    lambda s, v: s["runs"][1].update(handover=[{v: "a"}]),
    lambda s, v: s.update(directive=[{v: "a"}]),
    lambda s, v: s.update(directive=v),
    lambda s, v: s.update(runs={v: "a"}),
    lambda s, v: s.update(runs=v),
    lambda s, v: s.update(runs=[v]),
    lambda s, v: s["runs"][1].update(candidates={v: "a"}),
    lambda s, v: s["runs"][1].update(candidates=v),
    lambda s, v: s["runs"][1].update(candidates=[v]),
    lambda s, v: s["runs"][1]["candidates"][0].update(comment=v),
])
def test_values_in_odd_places_are_redacted(tmp_path, daemon, place):
    value = _entropy_only()
    state = _state()
    place(state, value)
    daemon(state)
    _, raw = _talk(tmp_path, _rpc("tools/call", {"name": "afx_improve"}))
    assert value not in raw and redactor.REDACTED in raw
    daemon(_applied(state=state))
    _, raw = _run(tmp_path, START)
    assert value not in raw and redactor.REDACTED in raw


def test_candidates_keep_only_the_contract_keys(tmp_path, daemon):
    state = _state()
    state["runs"][1]["candidates"][0]["comment"] = "候補の文"
    daemon(state)
    out = _call(tmp_path, "afx_improve")
    assert "comment" not in out["runs"][1]["candidates"][0]
    assert out["untrusted_text"]["extra"] == {"runs.1.candidates.0.comment": "候補の文"}


def test_an_unreadable_list_of_runs_stays_unknown(tmp_path, daemon):
    daemon(_state(runs={"value": "不明", "reason": "database_unreadable"}))
    out = _call(tmp_path, "afx_improve")
    assert out["runs"] == {"value": "不明", "reason": "database_unreadable"}


def test_improve_model_names_are_preserved():
    from agentic_fx.ops import mcp_server
    state, untrusted = mcp_server.improve_view({"directive": {"backend": "codex", "model": "vendor/model:v1", "check_failures": 1, "check_failure": "model_check_failed"}, "runs": [{"no": 1, "backend": "codex", "model": "vendor/model:v1"}]})
    assert state["directive"]["model"] == "vendor/model:v1"
    assert state["runs"][0]["model"] == "vendor/model:v1"
    assert not untrusted


@pytest.mark.parametrize("arguments", [
    {k: v for k, v in START.items() if k not in ("max_runs", "runs")},
    {**START, "max_runs": 1000}, {k: v for k, v in START.items() if k != "runs"},
    {"action": "continue", "seq": 4}])
def test_counts_may_be_left_out(tmp_path, daemon, arguments):
    fake = daemon(_applied())
    out = _call(tmp_path, "afx_improve_run", arguments)
    assert out["applied"] is True
    assert fake.sent[0][3] == arguments


def test_a_directive_without_a_limit_reads_as_null_not_unknown(tmp_path, daemon):
    state = _state()
    state["directive"].update(max_runs=None, remaining_runs=None)
    daemon(state)
    directive = _call(tmp_path, "afx_improve")["directive"]
    assert (directive["max_runs"], directive["remaining_runs"]) == (None, None)


def test_idle_fields_are_returned_and_start_accepts_limit(tmp_path, daemon):
    state = _state()
    state["directive"].update(idle_limit=3, consecutive_idle=2)
    daemon(state)
    directive = _call(tmp_path, "afx_improve")["directive"]
    assert (directive["idle_limit"], directive["consecutive_idle"]) == (3, 2)


def test_history_arguments_and_written_notes(tmp_path, daemon):
    daemon({'history': {'runs': [{'mission_id': 9, 'finished_at': '2030-01-01',
                                  'trials': {'state': 'not_recorded', 'items': [], 'omitted': 0},
                                  'candidates': [], 'note': '過去の仮説'}], 'before': 9}})
    out = _call(tmp_path, 'afx_improve', {'history': True, 'before': 10})
    assert out['history']['before'] == 9
    assert out['untrusted_text']['notes'] == [{'mission_id': 9, 'note': '過去の仮説'}]
    assert 'note' not in out['history']['runs'][0]
