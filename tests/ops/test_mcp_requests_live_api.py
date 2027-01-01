"""依頼の道具から、本物の運用 API を通して利用者の決定までを通す。"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from agentic_fx.ops import keys, mcp_requests, redactor, supervise_view
from agentic_fx.ops.client import ApiClient
from agentic_fx.ops.contracts import Principal
from agentic_fx.policy_projection import insert_policy
from agentic_fx.store import alert_state, backlog, news_freshness, news_health, news_sources
from agentic_fx.store import supervise_requests as store

from ._api import make_api
from ._mcp_fake import Harness
from .test_mcp_server import _call


@pytest.fixture
def live(ops_env, monkeypatch):
    directory = keys.key_dir(ops_env.root)
    keys.ensure_initialized(directory, root=ops_env.root)
    keys.enroll(directory, Principal.SUPERVISOR)
    # 相手の process の照合は instance.lock が要るので、ここでは行わない
    monkeypatch.setattr(ApiClient, "_verify", lambda _client, _sock: None)
    api = make_api(ops_env)
    yield api
    api.server.stop(5.0)


def _confirm(root, label, answer):
    harness = Harness(root)
    try:
        harness.initialize(name="codex-mcp-client")
        harness.call(label)
        question = harness.to_decision()
        shown = "".join(screen["params"]["message"] for screen in harness.screens())
        harness.send({"jsonrpc": "2.0", "id": question["id"],
                      "result": {"action": "accept", "content": {"decision": answer}}})
        return shown, harness.result()
    finally:
        harness.close()


def test_a_policy_is_requested_and_approved_through_the_tools(live, ops_env):
    root = ops_env.root
    made = _call(root, "afx_request", {"action": "create", "kind": "policy_add",
                                       "text": "週末は持ち越さない", "reason": "利用者の依頼"})
    assert made["applied"] is True, made
    label = made["request"]["id"]
    assert _call(root, "afx_config")["untrusted_text"] == {"policies": [], "backlog": []}
    assert f"1 件: {label} 取引方針の追加" in _call(root, "afx_approvals")["waiting_requests"]

    shown, result = _confirm(root, label, mcp_requests.APPROVE_REQUEST)
    assert "書いた文(方針)「週末は持ち越さない」" in shown, shown
    assert (result["sent"], result["message"]) == (True, "反映しました (依頼の状態: 完了)")

    row = store.get(ops_env.conn, int(label[1:]))
    assert (row["state"], row["decided_via"]) == ("done", "mcp")
    config = _call(root, "afx_config")
    assert [p["text"] for p in config["untrusted_text"]["policies"]] == ["週末は持ち越さない"]
    again = _call(root, "afx_request", {"action": "list"})
    assert again["requests"][0]["state"] == "done"


def test_a_policy_read_from_config_can_be_rewritten_as_it_is(live, ops_env):
    root = ops_env.root
    old = "東京時間（仲値）の前後は見送る。ATR が 0.5 倍を下回るときも見送る。迷ったら見送る。"
    identifier = insert_policy(ops_env.conn, old, request_id="seed", now=ops_env.wall())
    policy, = _call(root, "afx_config")["untrusted_text"]["policies"]
    assert policy["text"] == old
    text = policy["text"].replace("0.5", "0.6")
    made = _call(root, "afx_request", {
        "action": "create", "kind": "policy_replace", "policy_id": identifier, "text": text,
        "reason": "利用者の依頼"})
    assert made["applied"] is True, made
    shown, result = _confirm(root, made["request"]["id"], mcp_requests.APPROVE_REQUEST)
    assert "前の変わる所" in shown and "後の全文" in shown, shown
    assert result["sent"] is True, result
    assert [tuple(row) for row in ops_env.conn.execute(
        "SELECT id, directive FROM ops_policies")] == [(identifier, text)]


@pytest.mark.parametrize("secret", [
    "ｐａｓｓｗｏｒｄ＝hunter2hunter2", "pass\u200bword=hunter2hunter2",
    "見送る。password%3Dhunter2hunter2", "接続先は https://hunter2.example.com/x",
    "接続は bot:hunter2pw@db1:5432", "password:'a b\nhunter2hunter2'"])
def test_config_never_returns_a_secret_in_a_policy_as_written(live, ops_env, secret):
    insert_policy(ops_env.conn, secret, request_id="seed", now=ops_env.wall())
    assert "hunter2" not in json.dumps(
        live.service.supervise_config(Principal.SUPERVISOR), ensure_ascii=False)
    assert "hunter2" not in json.dumps(_call(ops_env.root, "afx_config"), ensure_ascii=False)


def test_config_redacts_what_is_stored(live, ops_env):
    # API は秘密の形の文を受けないので、記録に直接入れる
    secret = "password=" + "".join(["hunter2", "hunter2"])
    news_sources.add(ops_env.conn, name=secret, fetcher="feed",
                     url="https://example.invalid/a", added_by="user", now=ops_env.wall())
    backlog.add(ops_env.conn, secret, "user", ops_env.wall())
    insert_policy(ops_env.conn, secret, request_id="seed", now=ops_env.wall())
    config = live.service.supervise_config(Principal.SUPERVISOR)
    assert config["policies"] and config["backlog"] and config["news_sources"]
    assert "hunter2" not in json.dumps(config)


def test_a_news_source_is_listed_without_its_url_and_a_request_is_rejected(live, ops_env):
    root = ops_env.root
    canary = "".join(["canary", "-userinfo"])
    news_sources.add(ops_env.conn, name="feed1", fetcher="feed",
                     url=f"https://example.invalid/{canary}?k={canary}",
                     added_by="user", now=ops_env.wall(), enabled=True)
    config = _call(root, "afx_config")
    assert config["news_sources"] == [{
        "id": 1, "name": "feed1", "enabled": True, "freshness": "unknown", "newest_at": None,
        "last_fetch_at": None, "last_fetch_outcome": None}]
    assert canary not in json.dumps(config)
    _call(root, "afx_request", {"action": "backlog_add", "text": "別の足を試す"})
    added = _call(root, "afx_config")["untrusted_text"]["backlog"]
    assert [(row["status"], row["text"]) for row in added] == [("open", "別の足を試す")]

    made = _call(root, "afx_request", {"action": "create", "kind": "news_source_set",
                                       "source_id": 1, "enabled": False, "reason": "雑音"})
    _shown, result = _confirm(root, made["request"]["id"], "却下する")
    assert result["message"] == "却下しました (依頼の状態: 却下)"
    assert _call(root, "afx_config")["news_sources"][0]["enabled"] is True


def test_config_shows_the_stored_freshness_beside_the_last_fetch(live, ops_env):
    newest = datetime(2026, 9, 1, 8, 30, 15, 123456, tzinfo=timezone.utc)
    sids = [news_sources.add(ops_env.conn, name=name, fetcher="feed",
                             url=f"https://example.invalid/{name}", added_by="user",
                             now=ops_env.wall(), enabled=enabled)
            for name, enabled in (("feed1", True), ("feed2", False))]
    changed = {row["id"]: row["changed_at"] for row in news_sources.list_all(ops_env.conn)}
    for sid in sids:
        row = news_freshness.Row(changed[sid], "stale", newest, 4 * 86400, None, "stale",
                                 newest)
        alert_state.set(ops_env.conn, news_freshness.key(sid), news_freshness.encode(row),
                        now=newest)
    health = news_health.next_record(None, "ok", newest, count=0)
    news_health.write_if_unchanged(ops_env.conn, "feed1", None, health, newest)
    shown = _call(ops_env.root, "afx_config")["news_sources"]
    assert shown[0]["freshness"] == "stale"
    assert datetime.fromisoformat(shown[0]["newest_at"]) == newest
    assert datetime.fromisoformat(shown[0]["last_fetch_at"]) == newest
    assert shown[0]["last_fetch_outcome"] == "ok"
    assert (shown[1]["freshness"], shown[1]["newest_at"]) == ("unknown", None)


@pytest.mark.parametrize("text", ["1234\n5678\n9012", "接続は bot:hunter2pw@db1:5432",
                                  "pa\u034fssword=hunter2hunter2"])
def test_written_form_masks_what_only_one_check_finds(text):
    assert redactor.written_form(text) == redactor.REDACTED


def _config_view(conn):
    return supervise_view.config(conn, lambda: None, text=lambda v: (v, False),
                                 policy_text=lambda v: (v, False))


def _add_feed(ops_env, name):
    return news_sources.add(ops_env.conn, name=name, fetcher="feed",
                            url=f"https://example.invalid/{name}", added_by="user",
                            now=ops_env.wall(), enabled=True)


def test_config_works_on_a_database_without_changed_at(ops_env):
    _add_feed(ops_env, "feed1")
    backlog.add(ops_env.conn, "課題", "user", ops_env.wall())
    ops_env.conn.execute("ALTER TABLE news_sources DROP COLUMN changed_at")
    ops_env.conn.commit()
    shown = _config_view(ops_env.conn)
    assert [(s["name"], s["freshness"], s["newest_at"]) for s in shown["news_sources"]] == [
        ("feed1", "unknown", None)]
    assert shown["backlog_total"] == 1


@pytest.mark.parametrize("raw", ["{", "[" * 1100 + "]" * 1100, "[" * 100000])
def test_config_marks_only_the_source_with_a_broken_health_record(ops_env, raw):
    for name in ("feed1", "feed2"):
        _add_feed(ops_env, name)
    health = news_health.next_record(None, "ok", ops_env.wall(), count=0)
    news_health.write_if_unchanged(ops_env.conn, "feed2", None, health, ops_env.wall())
    ops_env.conn.execute("INSERT INTO alert_state (key,value,updated_at) VALUES (?,?,?)",
                         ("news_source_health.feed1", raw, "x"))
    ops_env.conn.commit()
    shown = _config_view(ops_env.conn)["news_sources"]
    assert [s["last_fetch_outcome"] for s in shown] == [None, "ok"]
