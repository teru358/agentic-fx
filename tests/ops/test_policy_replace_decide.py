from __future__ import annotations

import json

import pytest

from agentic_fx.ops import change_requests
from agentic_fx.ops.contracts import ErrorCode, Principal
from .test_change_requests import env, _code, _tick  # noqa: F401


def _add(env, text):
    cursor = env.conn.execute("INSERT INTO ops_policies(request_id,directive,created_at) VALUES (?,?,?)",
                              (f"seed-{text[:12]}", text, "old"))
    env.conn.commit()
    return cursor.lastrowid


def _replace(env, identifier, text="新しい方針"):
    return env.create({"kind": "policy_replace", "policy_id": identifier,
                       "text": text, "reason": "変更"})["request"]["id"]


@pytest.mark.parametrize("change", ["changed", "deleted", "duplicate", "undelivered"])
def test_changed_target_is_invalidated(env, change):
    identifier = _add(env, "元の方針")
    request = _replace(env, identifier)
    if change == "changed":
        env.conn.execute("UPDATE ops_policies SET directive='別の方針' WHERE id=?", (identifier,))
    elif change == "deleted":
        env.conn.execute("DELETE FROM ops_policies WHERE id=?", (identifier,))
    else:
        _add(env, "新しい方針" if change == "duplicate" else "後" * 3999)
    env.conn.commit()
    before = [tuple(r) for r in env.conn.execute("SELECT * FROM ops_policies ORDER BY id")]
    assert env.decide(request)["result"] == {"outcome": "target_changed", "status": "invalidated"}
    assert env.row(request)["state"] == "invalidated"
    assert [tuple(r) for r in env.conn.execute("SELECT * FROM ops_policies ORDER BY id")] == before


@pytest.mark.parametrize("finish", ["expired", "rejected"])
def test_finished_request_cannot_be_approved(env, finish):
    identifier = _add(env, "元の方針")
    request = _replace(env, identifier)
    digest = env.view(request)["digest"]
    if finish == "expired":
        env.wall.advance(days=1)
    else:
        assert env.decide(request, "reject", digest)["result"]["status"] == "rejected"
    assert _code(lambda: env.decide(request, digest=digest)) is ErrorCode.ALREADY_DECIDED
    assert env.row(request)["state"] == finish
    assert env.conn.execute("SELECT directive FROM ops_policies WHERE id=?", (identifier,)).fetchone()[0] == "元の方針"


def test_same_missing_count_with_different_ids_changes_digest(env):
    first = _add(env, "a" * 100)
    second = _add(env, "b" * 100)
    target = _add(env, "元")
    _add(env, "c" * 3800)
    request = _replace(env, target, "新")
    old = env.view(request)
    assert old["policies_not_delivered"] == [first]
    env.conn.execute("DELETE FROM ops_policies WHERE id=?", (first,))
    env.conn.execute("UPDATE ops_policies SET directive=? WHERE id=?", ("b" * 200, second))
    env.conn.commit()
    new = env.view(request)
    assert new["policies_not_delivered"] == [second]
    assert new["digest"] != old["digest"]
    assert env.decide(request, digest=old["digest"])["result_code"] == "payload_changed"
    assert env.row(request)["state"] == "waiting"


def test_replace_preserves_rows_and_file_except_one_line(env):
    _add(env, "前の別方針")
    identifier = _add(env, "元の方針")
    _add(env, "後の別方針")
    path = env.env.policy_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("管理外の行\n", encoding="utf-8")
    env.service.regenerate_policy()
    before_file = path.read_text(encoding="utf-8")
    before = [tuple(r) for r in env.conn.execute("SELECT * FROM ops_policies ORDER BY id")]
    request = _replace(env, identifier)
    assert env.decide(request)["result"]["outcome"] == "applied"
    after = [tuple(r) for r in env.conn.execute("SELECT * FROM ops_policies ORDER BY id")]
    assert after == [before[0], (before[1][0], before[1][1], "新しい方針", before[1][3]), before[2]]
    assert path.read_text(encoding="utf-8") == before_file.replace("- 元の方針\n", "- 新しい方針\n")
    assert "policy_replaced" in env.env.activity_path.read_text(encoding="utf-8")
    assert "元の方針" not in json.dumps(env.service.request_list(Principal.SUPERVISOR), ensure_ascii=False)
    view = env.view(request)
    assert {"label": "policy_before", "text": "元の方針"} in view["written"]
    assert view["choices"] == []


def test_replace_projection_failure_is_retried(env, monkeypatch):
    identifier = _add(env, "元の方針")
    env.service.regenerate_policy()
    request = _replace(env, identifier)
    original = env.service.regenerate_policy
    calls = 0
    def fail_second():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("full")
        return original()
    with monkeypatch.context() as patch:
        patch.setattr(env.service, "regenerate_policy", fail_second)
        assert env.decide(request)["result"]["outcome"] == "applied_file_pending"
    _tick(env)
    assert env.row(request)["outcome"] == "applied"
    assert "新しい方針" in env.env.policy_path.read_text(encoding="utf-8")


def test_zero_updated_rows_rolls_back_request(env):
    identifier = _add(env, "元の方針")
    request = _replace(env, identifier)
    env.conn.execute("CREATE TRIGGER skip_policy BEFORE UPDATE ON ops_policies BEGIN SELECT RAISE(IGNORE); END")
    env.conn.commit()
    assert env.decide(request)["result_code"] == "internal"
    assert env.row(request)["state"] == "waiting"
    assert env.conn.execute("SELECT directive FROM ops_policies WHERE id=?", (identifier,)).fetchone()[0] == "元の方針"


def test_unknown_kind_is_rejected_by_materials_matching_and_apply(env):
    identifier = _add(env, "元の方針")
    request = _replace(env, identifier)
    row = dict(env.row(request))
    row["kind"] = "unknown"
    with pytest.raises(ValueError):
        change_requests.materials(env.conn, env.root, row)
    with pytest.raises(ValueError):
        change_requests.target_matches(env.conn, row)
    with pytest.raises(ValueError):
        change_requests.apply_change(env.conn, row, env.wall())


def test_replace_rejects_text_that_would_not_be_delivered(env):
    target = _add(env, "元")
    _add(env, "後" * 3999)
    reply = env.create({"kind": "policy_replace", "policy_id": target,
                        "text": "新", "reason": "変更"})
    assert (reply["created"], reply["reason"]) == (False, "not_delivered")


@pytest.mark.parametrize("kind,after,digest", [
    ("policy_add", 2, "c15d8699a3ffddce93564e6462b16e1ecfb513f227ab6bb411ac3911b24d3d94"),
    ("policy_remove", 0, "6fe9accdde853a65891d7f09ba68b535e9d834138065b7757974ca91ae03cdd2"),
])
def test_existing_policy_materials_and_digest_are_stable(env, kind, after, digest):
    _add(env, "既存")
    row = {"id": 42, "kind": kind, "target_json": '{"policy_id":7}',
           "reason_text": "理由", "body": "方針", "state": "waiting"}
    assert change_requests.materials(env.conn, env.root, row) == {
        "digest": digest, "target": {"policy_id": 7},
        "before": {"policies": 1}, "after": {"policies": after},
        "effects": ["changes_policy_of_every_mission"], "warnings": [],
        "written": [{"label": "reason", "text": "理由"},
                    {"label": "policy_text", "text": "方針"}],
        "unreadable": [], "choices": ["approve", "reject"]}


def test_request_kind_inventory_and_unknown_creation_or_activity(env):
    from agentic_fx.ops.contracts import OpsError
    from agentic_fx.store import supervise_requests

    kinds = {value for name, value in vars(supervise_requests).items() if name.startswith("KIND_")}
    assert kinds == {"strategy_stop", "policy_add", "policy_remove", "policy_replace",
                     "news_source_set", "news_source_add", "settings_apply"}
    with pytest.raises(OpsError):
        change_requests.parse({"kind": "unknown", "reason": "理由"}, lambda text: False)
    with pytest.raises(ValueError):
        env.service._after_change({"kind": "unknown", "target_json": "{}"}, False)


def test_warning_ids_match_tail_after_approval(env):
    from agentic_fx.policy import Policy

    first = _add(env, "a" * 100)
    target = _add(env, "元")
    text = "b" * 3897
    request = _replace(env, target, text)
    view = env.view(request)
    assert view["policies_not_delivered"] == [first]
    assert "policies_not_delivered=1" in view["warnings"]
    assert env.decide(request, digest=view["digest"])["result"]["status"] == "done"
    tail = Policy(env.env.policy_path).tail()
    rows = env.conn.execute("SELECT id, directive FROM ops_policies ORDER BY id").fetchall()
    assert [row[0] for row in rows if row[1] not in tail] == view["policies_not_delivered"]


def test_multiple_updated_rows_roll_back_request(env, monkeypatch):
    identifier = _add(env, "元の方針")
    request = _replace(env, identifier)
    original = change_requests.apply_change

    class Connection:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, parameters=()):
            cursor = self.conn.execute(sql, parameters)
            if sql.startswith("UPDATE ops_policies SET directive="):
                return type("Cursor", (), {"rowcount": 2})()
            return cursor

    monkeypatch.setattr(change_requests, "apply_change",
                        lambda conn, row, now: original(Connection(conn), row, now))
    assert env.decide(request)["result_code"] == "internal"
    assert env.row(request)["state"] == "waiting"
    assert env.conn.execute("SELECT directive FROM ops_policies WHERE id=?", (identifier,)).fetchone()[0] == "元の方針"


@pytest.mark.parametrize("policy_id,text,reason", [
    (1, "二つ目の方針", "duplicate_text"), (1, " 一つ目の　方針 ", "no_change"),
    (3, "直した方針", "secret_text"), (9, "直した方針", "target_not_found")])
def test_replace_that_cannot_be_made_is_refused(env, policy_id, text, reason):
    for old in ("一つ目の 方針", "二つ目の方針", "password=hunter2hunter2"):
        _add(env, old)
    made = env.create({"kind": "policy_replace", "policy_id": policy_id, "text": text,
                       "reason": "変更"})
    assert (made["created"], made["reason"]) == (False, reason)
    assert env.conn.execute("SELECT COUNT(*) FROM supervise_requests").fetchone()[0] == 0


@pytest.mark.parametrize("column,label", [("body", "policy_text"), ("old", "policy_before")])
def test_a_secret_in_either_text_is_not_shown(env, column, label):
    request = _replace(env, _add(env, "元の方針"))
    secret = "password=hunter2hunter2"
    if column == "body":
        env.conn.execute("UPDATE supervise_requests SET body=? WHERE id=?", (secret, request))
    else:
        env.conn.execute("UPDATE supervise_requests SET snapshot_json=? WHERE id=?", (
            json.dumps({"text": secret, "text_sha256": change_requests.sha(secret)}), request))
    env.conn.commit()
    view = env.view(request)
    assert view["unreadable"] == [label] and view["choices"] == ["reject"]
    assert "hunter2" not in json.dumps(view)


def test_added_policy_warns_with_the_number_it_will_get(env):
    removed = _add(env, "消した方針")
    first = _add(env, "古い方針")
    env.conn.execute("DELETE FROM ops_policies WHERE id=?", (removed,))
    filler = _add(env, "長" * 3985)
    last = _add(env, "後で消す方針")
    env.conn.execute("DELETE FROM ops_policies WHERE id=?", (last,))
    env.conn.commit()
    request = env.create({"kind": "policy_add", "text": "新しい方針です", "reason": "追加"})
    view = env.view(request["request"]["id"])
    assert view["policies_not_delivered"] == [first]
    assert view["warnings"] == ["policies_not_delivered=1"]
    whole = env.create({"kind": "policy_add", "text": ("see ok " * 600)[:4000], "reason": "追加"})
    view = env.view(whole["request"]["id"])
    assert view["policies_not_delivered"] == [first, filler, last + 1]


def test_replaced_policy_is_recorded_with_its_number(env, monkeypatch):
    lines = []
    monkeypatch.setattr(env.service, "_activity", lambda *line: lines.append(line))
    identifier = _add(env, "元の方針")
    env.decide(_replace(env, identifier))
    assert ("SYSTEM", "policy_replaced", f"id={identifier} text=新しい方針") in lines


@pytest.mark.parametrize("text", ["pa\u034fssword=hunter2hunter2", "置き場は ∕home∕alice∕private"])
def test_a_secret_that_only_shows_on_screen_is_refused(env, text):
    identifier = _add(env, "元の方針")
    for body in ({"kind": "policy_replace", "policy_id": identifier, "text": text},
                 {"kind": "policy_add", "text": text}):
        assert _code(lambda: env.create({**body, "reason": "変更"})) is ErrorCode.INVALID_ARGUMENT
    stored = _add(env, text)
    made = env.create({"kind": "policy_replace", "policy_id": stored, "text": "新", "reason": "変更"})
    assert made["reason"] == "secret_text"
