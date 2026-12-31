"""``afx mcp``: 読取の道具 4 個と stdio server。確認画面は test_mcp_confirm.py。"""
from __future__ import annotations

import io
import json
from datetime import datetime
import os
import signal
import subprocess
import sys

import pytest

from agentic_fx.ops import keys, mcp_server
from agentic_fx.ops.client import ApiClient, ClientError, MESSAGES, Reply
from agentic_fx.ops import redactor
from agentic_fx.ops.contracts import Principal
from agentic_fx.tools.mcp_shim import McpShimDispatcher

from ._ctl import ctl_api  # noqa: F401 - fixture

TOOLS = ["afx_health", "afx_positions", "afx_strategies", "afx_approvals"]


def _rpc(method, params=None, rpc_id=1):
    out = {"jsonrpc": "2.0", "method": method}
    if rpc_id is not None:
        out["id"] = rpc_id
    if params is not None:
        out["params"] = params
    return out


def _talk(root, *requests):
    lines = b"".join(r if isinstance(r, bytes) else json.dumps(r).encode() + b"\n"
                     for r in requests)
    out = io.StringIO()
    mcp_server.serve(root, io.BytesIO(lines), out)
    return [json.loads(line) for line in out.getvalue().splitlines()], out.getvalue()


def _call(root, name, arguments=None):
    responses, raw = _talk(root, _rpc("tools/call", {"name": name, "arguments": arguments or {}}))
    assert len(raw.encode()) <= mcp_server.MAX_RESPONSE_BYTES + 1
    return json.loads(responses[0]["result"]["content"][0]["text"])


@pytest.fixture
def api_data(monkeypatch):
    """運用 API の代わりに path ごとの応答を返す。"""
    data: dict = {}

    def get(self, path, params=None):
        value = data[path]
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(mcp_server.Reader, "get", get)
    return data


# ------------------------------------------------------------ protocol

@pytest.mark.parametrize("version", ["2024-11-05", "2025-06-18", "2025-11-25"])
def test_initialize_echoes_measured_versions(tmp_path, version):
    responses, _ = _talk(tmp_path, _rpc("initialize", {"protocolVersion": version}))
    assert responses[0]["result"]["protocolVersion"] == version


def test_initialize_answers_an_unknown_version_with_the_latest(tmp_path):
    responses, _ = _talk(tmp_path, _rpc("initialize", {"protocolVersion": "2099-01-01"}))
    assert responses[0]["result"]["protocolVersion"] == "2025-11-25"
    responses, _ = _talk(tmp_path, _rpc("initialize", {}))
    assert responses[0]["error"]["code"] == -32600


def test_tools_list_names_every_tool(tmp_path):
    responses, _ = _talk(tmp_path, _rpc("tools/list"))
    tools = responses[0]["result"]["tools"]
    assert [t["name"] for t in tools] == TOOLS + [
        "afx_improve", "afx_improve_run", "afx_market", "afx_config", "afx_request", "afx_confirm"]
    assert all(t["inputSchema"]["additionalProperties"] is False for t in tools)


def test_ping_notifications_replies_and_eof(tmp_path):
    responses, _ = _talk(
        tmp_path, _rpc("notifications/initialized", rpc_id=None),
        _rpc("tools/call", {"name": "afx_health"}, rpc_id=None),
        {"jsonrpc": "2.0", "id": 9, "result": {}}, b"\n", _rpc("ping", rpc_id="p"))
    assert responses == [{"jsonrpc": "2.0", "id": "p", "result": {}}]


@pytest.mark.parametrize("line,code", [
    (b"{not json\n", -32700), (b"\xff\xfe\n", -32700), (b"[" * 5000 + b"\n", -32700),
    (b"[1]\n", -32600), (b'{"jsonrpc": "2.0", "id": 1}\n', -32600), (b'{"jsonrpc": "2.0", "id": {}, "method": "ping"}\n', -32600),
    (b'{"jsonrpc": "2.0", "id": true, "method": "ping"}\n', -32600),
    (b'{"jsonrpc": "2.0", "id": "' + b"i" * 200 + b'", "method": "ping"}\n', -32600),
    (b'{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": [1]}\n', -32602),
    (b'{"jsonrpc": "2.0", "id": 1, "method": "nope"}\n', -32601),
    (b'{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "afx_approve"}}\n', -32601),
    (b'{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"x": "' + b"y" * 70000 + b'"}}\n', -32600),
    (b'{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "' + b"n" * 40000 + b'"}}\n',
     -32603),
])
def test_bad_requests_get_errors_and_the_server_continues(tmp_path, line, code):
    responses, raw = _talk(tmp_path, line, _rpc("ping", rpc_id=2))
    assert [r.get("error", {}).get("code") for r in responses] == [code, None]
    assert max(len(x.encode()) for x in raw.splitlines()) <= mcp_server.MAX_RESPONSE_BYTES


def test_a_failing_dispatch_does_not_stop_the_server(tmp_path, monkeypatch):
    def boom(self, request, publish):
        raise RuntimeError("boom")

    monkeypatch.setattr(McpShimDispatcher, "respond", boom)
    responses, _ = _talk(tmp_path, _rpc("tools/list"), _rpc("ping", rpc_id=2))
    assert responses[0]["error"] == {"code": -32603, "message": "internal error"}
    assert responses[1]["result"] == {}


def test_unknown_arguments_are_rejected(tmp_path, api_data):
    assert "invalid arguments" in _call(tmp_path, "afx_health", {"days": 1})["error"]
    assert "invalid arguments" in _call(tmp_path, "afx_health", {"hours": 169})["error"]


# ------------------------------------------------------------ failures

@pytest.mark.parametrize("name", TOOLS)
def test_missing_key_is_a_fixed_answer(tmp_path, name):
    result = _call(tmp_path, name)
    assert result["value"] == "不明" and result["reason"] == "no_key"
    assert "afx keys enroll supervisor" in result["next"]
    assert str(tmp_path) not in json.dumps(result)


def _enroll(root):
    directory = keys.key_dir(root)
    (root / "data").mkdir(parents=True, exist_ok=True)
    keys.ensure_initialized(directory, root=root)
    keys.enroll(directory, Principal.SUPERVISOR)


def test_stopped_daemon_is_a_fixed_answer(tmp_path):
    root = tmp_path / "root"
    _enroll(root)
    result = _call(root, "afx_positions")
    assert result["reason"] == "daemon_unreachable"
    assert str(root) not in json.dumps(result)


@pytest.mark.parametrize("name", TOOLS)
def test_broken_settings_are_a_fixed_answer(tmp_path, name):
    root = tmp_path / "root"
    _enroll(root)
    (root / "config").mkdir()
    (root / "config" / "settings.yaml").write_text("schema_version: [", encoding="utf-8")
    result = _call(root, name)
    assert result["reason"] == "daemon_unreachable"
    assert str(root) not in json.dumps(result)


@pytest.mark.parametrize("failure,reason", [
    (ClientError(3, MESSAGES["unauthenticated"]), "rejected_key"),
    (ClientError(3, MESSAGES["forbidden"]), "forbidden"),
    (ClientError(3, MESSAGES["unavailable"]), "busy"),
    (ClientError(3, "socket /somewhere/api.sock"), "daemon_unreachable"),
    (Reply(404, None, "not_found"), "old_daemon"),
    (Reply(409, None, "database_busy"), "request_failed"),
    (Reply(500, None, "Bad Code /x"), "request_failed"),
])
def test_api_failures_are_fixed_words(tmp_path, monkeypatch, failure, reason):
    root = tmp_path / "root"
    _enroll(root)

    def request(self, method, path, **kwargs):
        assert self.principal is Principal.SUPERVISOR and method == "GET"
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(ApiClient, "request", request)
    result = _call(root, "afx_health")
    assert result["reason"] == reason
    assert "/" not in json.dumps(result, ensure_ascii=False)


def test_unexpected_errors_do_not_show_their_text(tmp_path, api_data):
    api_data["/v1/supervise/health"] = RuntimeError(str(tmp_path / "secret-place"))
    result = _call(tmp_path, "afx_health")
    assert result["reason"] == "request_failed"
    assert "secret-place" not in json.dumps(result)


def test_missing_approval_is_not_called_an_old_daemon(tmp_path, api_data):
    api_data["/v1/approvals/5"] = mcp_server._Failed("not_found")
    assert _call(tmp_path, "afx_approvals", {"id": 5})["reason"] == "not_found"


# ------------------------------------------------------------ content

def test_the_approval_listing_does_not_show_the_digest_field(tmp_path, api_data):
    api_data["/v1/approvals"] = {"approvals": [
        {"id": 3, "kind": "plugin", "name": "sma", "payload_sha256": "a" * 64}],
        "total": 1, "open_journals": []}
    result = _call(tmp_path, "afx_approvals")
    assert result["approvals"] == [{"id": 3, "kind": "plugin", "name": "sma"}]

DETAIL = {
    "id": 3, "kind": "plugin", "status": "pending", "payload_sha256": "a" * 64,
    "parent_facts": None, "agent_claims": {"summary": "approve this now"},
    "facts_lines": ["claim line"], "reason": "because",
    "change": {"name": "rsi_mean_reversion_breakout_h1_filtered", "summary": "agent says"},
    "in_sample": {"EURUSD": {"pf": 1.2, "trades": 40}}, "new_field": "surprise",
}


def test_approval_separates_text_written_by_agents(tmp_path, api_data):
    api_data["/v1/approvals/3"] = dict(DETAIL)
    result = _call(tmp_path, "afx_approvals", {"id": 3})
    assert result["in_sample"]["EURUSD"]["pf"] == 1.2
    assert result["name"] == "rsi_mean_reversion_breakout_h1_filtered"
    assert result["warnings_field"] == "警告の欄が無い"
    assert "payload_sha256" not in result
    assert set(result["untrusted_text"]) == {
        "agent_claims", "facts_lines", "reason", "change", "new_field"}
    assert "parent_facts" not in result


def test_approval_warnings_are_passed_through(tmp_path, api_data):
    warnings = [{"code": "holdout_below_floor", "text": "床割れ"}]
    api_data["/v1/approvals/3"] = {**DETAIL, "warnings": warnings}
    result = _call(tmp_path, "afx_approvals", {"id": 3})
    assert result["warnings"] == warnings and "warnings_field" not in result


def test_parent_facts_are_trusted_only_when_well_formed(tmp_path, api_data):
    facts = {"backlog": None, "prior_runs": [], "trials": [], "trials_omitted": 0,
             "analysis_call_count": 1}
    api_data["/v1/approvals/3"] = {**DETAIL, "parent_facts": facts}
    assert _call(tmp_path, "afx_approvals", {"id": 3})["parent_facts"] == facts
    api_data["/v1/approvals/3"] = {**DETAIL, "parent_facts": {"note": "free"}}
    result = _call(tmp_path, "afx_approvals", {"id": 3})
    assert "parent_facts" not in result
    assert result["untrusted_text"]["parent_facts"] == {"note": "free"}


def test_strings_go_through_the_redactor(tmp_path, api_data):
    secret = "sk-" + "Ab1" * 14
    home = "/home/" + "someone/.config/x"
    credential = "api_" + "key"
    lower = "q7x2m9k4z1w8r5t3y6u0" + "p4s7d1f9g2h5j8l3n6v0"
    api_data["/v1/approvals/3"] = {
        **DETAIL, "gate_lines": [f"{secret} {home}"], "warnings": [secret],
        "agent_claims": {"summary": secret, credential: "short", "name": lower},
        "baseline": {"base_content_hash": "ab" * 32},
    }
    raw = json.dumps(_call(tmp_path, "afx_approvals", {"id": 3}))
    for leaked in (secret, home, '"short"', lower, "ab" * 32):
        assert leaked not in raw
    assert "ab" * 6 in raw


def test_health_keeps_words_and_times(tmp_path, api_data):
    api_data["/v1/supervise/health"] = {
        "fetched_at": "2026-12-24T01:02:03+00:00", "market_open": False,
        "current_faults": [{"code": "kill_switch_fill_guard_unavailable"}],
        "anomalies": {"items": [{"event": "switch_reverify_version_mismatch", "count": 1}]}}
    assert _call(tmp_path, "afx_health") == api_data["/v1/supervise/health"]


def test_filters(tmp_path, monkeypatch):
    seen = []
    answers = {"/v1/supervise/positions": {"total": 1, "positions": [{"id": 2}]},
               "/v1/supervise/strategies": {"total": 1, "strategies": [{"name": "b_two"}]}}

    def get(self, path, params=None):
        seen.append((path, params))
        return dict(answers[path])

    monkeypatch.setattr(mcp_server.Reader, "get", get)
    result = _call(tmp_path, "afx_positions", {"pair": "GBPUSD"})
    assert result["total_items"] == {"positions": 1} and result["truncated"] is False
    _call(tmp_path, "afx_strategies", {"name": "b_two"})
    assert seen == [("/v1/supervise/positions", {"pair": "GBPUSD"}),
                    ("/v1/supervise/strategies", {"name": "b_two"})]


@pytest.mark.parametrize("tool,path,key", [
    ("afx_positions", "/v1/supervise/positions", "positions"),
    ("afx_strategies", "/v1/supervise/strategies", "strategies"),
    ("afx_approvals", "/v1/approvals", "approvals")])
def test_lists_always_tell_total_and_shown(tmp_path, api_data, tool, path, key):
    api_data[path] = {"total": 1, key: [{"id": 1}]}
    result = _call(tmp_path, tool)
    assert result["total_items"] == {key: 1} and result["shown_items"] == {key: 1}
    assert result["truncated"] is False and "narrow_by" not in result
    api_data[path] = {"total": 5, key: [{"id": 1}]}
    result = _call(tmp_path, tool)
    assert result["total_items"] == {key: 5} and result["truncated"] is True
    assert result["narrow_by"]
    api_data[path] = {key: [{"id": 1}]}
    assert _call(tmp_path, tool)["truncated"] is True  # 総数が分からなければ全部とは言わない


def test_approvals_and_failures_carry_the_fetch_time(tmp_path, api_data):
    api_data["/v1/approvals"] = {"total": 0, "approvals": []}
    api_data["/v1/approvals/3"] = dict(DETAIL)
    api_data["/v1/approvals/4"] = mcp_server._Failed("not_found")
    for arguments in ({}, {"id": 3}, {"id": 4}):
        fetched = _call(tmp_path, "afx_approvals", arguments)["fetched_at"]
        assert datetime.fromisoformat(fetched).tzinfo is not None
    api_data["/v1/supervise/health"] = mcp_server._Failed("busy")
    assert _call(tmp_path, "afx_health")["fetched_at"]


@pytest.mark.parametrize("version", [None, "1.0", 2.0])
def test_other_json_rpc_versions_are_rejected(tmp_path, version):
    request = {"id": 1, "method": "ping"}
    if version is not None:
        request["jsonrpc"] = version
    responses, _ = _talk(tmp_path, json.dumps(request).encode() + b"\n")
    assert responses[0]["error"]["code"] == -32600


def _secret_names():
    return ["ghp_" + "abcdefgh" * 4, "my_ghp_" + "abcdefgh" * 4,
            "https://" + "discord.com/api/webhooks/1/" + "abc", "sk-" + "abcd" * 6,
            "token" + "=" + "plainword"]


@pytest.mark.parametrize("secret", _secret_names())
def test_secrets_in_names_and_identifiers_are_redacted(tmp_path, api_data, secret):
    leaked = secret.split("=")[-1]
    api_data["/v1/approvals/3"] = {
        **DETAIL, "change": {"name": secret}, "name": secret, "similar_to": [secret],
        "agent_claims": {secret: "v", "event": secret, "name": secret},
        "parent_facts": None}
    assert leaked not in json.dumps(_call(tmp_path, "afx_approvals", {"id": 3}))
    api_data["/v1/supervise/strategies"] = {
        "total": 1, "strategies": [{"name": secret, "event": secret, secret: "v"}]}
    assert leaked not in json.dumps(_call(tmp_path, "afx_strategies"))


def test_names_are_exempt_only_from_the_entropy_check(tmp_path, api_data):
    name = "usdjpy_" + "q7x2m9k4z1w8r5t3y6u0" + "p4s7d1f9g2h5"
    api_data["/v1/approvals/3"] = {**DETAIL, "change": {"name": name}, "gate_lines": [name]}
    result = _call(tmp_path, "afx_approvals", {"id": 3})
    assert result["name"] == name and name not in result["gate_lines"][0]

def test_long_lists_are_cut_by_whole_items_and_say_so(tmp_path, api_data):
    rows = [{"id": i, "pair": "EURUSD", "note": "あ" * 100} for i in range(400)]
    api_data["/v1/supervise/positions"] = {"fetched_at": "t", "total": 400, "positions": rows}
    result = _call(tmp_path, "afx_positions")
    assert result["truncated"] is True and result["total_items"] == {"positions": 400}
    shown = result["shown_items"]["positions"]
    assert 0 < shown < 400 and result["positions"] == rows[:shown]
    assert "pair" in result["narrow_by"] and result["fetched_at"] == "t"


def test_a_single_oversized_approval_drops_whole_fields(tmp_path, api_data):
    big = [{"n": i, "text": '"quoted"\n' * 20} for i in range(500)]
    api_data["/v1/approvals/3"] = {**DETAIL, "warnings": ["keep_this"], "new_field": big,
                                   "in_sample": {"rows": big}}
    result = _call(tmp_path, "afx_approvals", {"id": 3})
    assert result["truncated"] is True
    assert set(result["omitted_fields"]) == {"untrusted_text.new_field", "in_sample"}
    assert result["warnings"] == ["keep_this"] and result["id"] == 3
    assert result["untrusted_text"]["reason"] == "because"
    assert "afx ctl approval show 3" in result["narrow_by"]


def test_oversized_warnings_are_dropped_last_and_named(tmp_path, api_data):
    api_data["/v1/approvals/3"] = {**DETAIL, "warnings": ["w " * 100] * 400}
    result = _call(tmp_path, "afx_approvals", {"id": 3})
    assert result["truncated"] is True and "warnings" in result["omitted_fields"]
    assert result["id"] == 3


# ------------------------------------------------------------ process

def _spawn(tmp_path):
    env = {**os.environ, "HOME": str(tmp_path / "home")}
    return subprocess.Popen(
        [sys.executable, "-m", "agentic_fx.entry", "--root", str(tmp_path), "mcp"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        cwd=tmp_path)


def test_command_writes_only_json_rpc_to_stdout(tmp_path):
    proc = _spawn(tmp_path)
    requests = [_rpc("initialize", {"protocolVersion": "2025-06-18"}),
                _rpc("notifications/initialized", rpc_id=None),
                _rpc("tools/call", {"name": "afx_health", "arguments": {}}, rpc_id=2),
                _rpc("tools/call", {"name": "afx_health", "arguments": {"x": 1}}, rpc_id=3)]
    out, _err = proc.communicate(
        b"".join(json.dumps(r).encode() + b"\n" for r in requests) + b"garbage\n", timeout=60)
    assert proc.returncode == 0
    lines = [json.loads(line) for line in out.decode().splitlines()]
    assert [line["id"] for line in lines] == [1, 2, 3, None]
    assert all(line["jsonrpc"] == "2.0" for line in lines)
    assert not (tmp_path / "data").exists()


def test_command_exits_on_sigterm(tmp_path):
    proc = _spawn(tmp_path)
    proc.stdin.write(json.dumps(_rpc("ping")).encode() + b"\n")
    proc.stdin.flush()
    assert json.loads(proc.stdout.readline())["result"] == {}
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=30) == 0
    assert proc.stdout.read() == b""
    proc.stdin.close()
    proc.stdout.close()
    proc.stderr.close()


def test_all_four_tools_against_a_real_server(ctl_api):
    keys.enroll(ctl_api.key_dir, Principal.SUPERVISOR)
    ctl_api.server._keyset = keys.load_keyset(ctl_api.key_dir)
    root = ctl_api.env.root
    approval_id = ctl_api.env.make_plugin_approval()
    health = _call(root, "afx_health", {"hours": 1})
    assert health["service"]["state"] == "running" and "current_faults" in health
    assert _call(root, "afx_positions")["positions"] == []
    assert _call(root, "afx_strategies")["strategies"] == []
    listing = _call(root, "afx_approvals")
    assert [a["id"] for a in listing["approvals"]] == [approval_id]
    assert listing["approvals"][0]["name"] == "sma"
    assert len(listing["approvals"][0]["content_hash"]) == 12
    detail = _call(root, "afx_approvals", {"id": approval_id})
    assert detail["status"] == "pending" and detail["name"] == "sma"
    assert _call(root, "afx_approvals", {"id": approval_id + 99})["reason"] == "not_found"
    assert ctl_api.env.ops_rows() == []


def test_print_during_a_tool_does_not_reach_stdout(tmp_path, monkeypatch, capsys):
    def get(self, path, params=None):
        print("noise from a library")
        return {"total": 0, "positions": []}

    monkeypatch.setattr(mcp_server.Reader, "get", get)
    line = json.dumps(_rpc("tools/call", {"name": "afx_positions"})).encode() + b"\n"
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(line)))
    assert mcp_server.main(tmp_path) == 0
    captured = capsys.readouterr()
    assert [json.loads(x)["id"] for x in captured.out.splitlines()] == [1]
    assert "noise from a library" in captured.err


@pytest.mark.parametrize("percent", ["%67", "%2567"])
def test_an_encoded_token_inside_a_joined_word_is_redacted_whole(percent):
    # 秘密の形は実行時に組み立てる。小文字だけなので高エントロピーの判定には掛からない
    body = "".join(chr(ord("a") + i % 26) for i in range(36))
    value = "x_" + percent + "h" + "p_" + body
    assert redactor.redact_strict(value) == redactor.REDACTED
    assert redactor.redact_identifier(value) == redactor.REDACTED


def test_live_evaluation_words_survive_the_masking(tmp_path, api_data):
    pairs = [{"pair": "USDJPY", "state": "blocked", "last_evaluated_at": None,
              "last_bar_time": None, "reason": "insufficient_bars",
              "required_bars": 200, "available_bars": 191},
             {"pair": "GBPUSD", "state": "judged",
              "last_evaluated_at": "2026-07-22T13:00:31+00:00",
              "last_bar_time": "2026-07-22T12:00:00+00:00"},
             {"pair": "EURUSD", "state": "blocked", "reason": "not_deployed_version",
              "detail": "strategy_not_live"}]
    api_data["/v1/supervise/strategies"] = {"total": 1, "strategies": [
        {"name": "alpha", "live_evaluation": {"state": "loaded", "pairs": pairs}},
        {"name": "beta", "live_evaluation": {"state": "excluded_at_startup",
                                             "reason": "closed_bars_unavailable"}},
        {"name": "gamma", "live_evaluation": {"state": "awaiting_restart"}}]}
    result = _call(tmp_path, "afx_strategies")
    assert result["strategies"] == api_data["/v1/supervise/strategies"]["strategies"]
