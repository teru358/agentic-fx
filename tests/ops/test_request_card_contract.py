"""依頼のカードと daemon の契約: 本物の材料・決定・job を、bot の gate に通す。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from agentic_fx.ops.contracts import OpsError

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "afx-ops"))

from afx_ops.api_client import Decision, DecisionJob, Reply  # noqa: E402
from afx_ops.gate.request_card import (blocks, read, render_card,  # noqa: E402
                                       request_terminal)
from afx_ops.gate.service import GateService  # noqa: E402
from afx_ops.gate.state import ApprovalRecord, BotState  # noqa: E402
from afx_ops.gate.types import Interaction, encode_custom_id  # noqa: E402

from ._change_fixtures import (approval_payload, insert_approval, make_live,  # noqa: E402
                               make_staging, make_version)
from .conftest import OPERATOR, wait_job  # noqa: E402
from .test_change_requests import BOT, env  # noqa: E402,F401
from .test_reevaluation_decision_lane import fx  # noqa: E402,F401
from .test_reevaluation_display import _with_comparison  # noqa: E402

USER = 12345678901234567
GUILD = 22345678901234567
CHANNEL = 32345678901234567


class _Daemon:
    """bot の client の形で、本物の OpsService を呼ぶ。"""

    def __init__(self, env) -> None:
        self.env = env

    def supervise_request(self, request_id, *, timeout=None):
        try:
            return Reply(200, self.env.service.request_get(BOT, request_id), None)
        except OpsError as exc:
            return Reply(404, None, exc.code.value)

    def decide_request(self, actor, request_id, decision, *, digest):
        try:
            accepted = self.env.service.request_decide(BOT, request_id, decision, digest,
                                                       asserted_actor=actor.value)
        except OpsError as exc:
            return Decision(Reply(409, None, exc.code.value), None)
        wait_job(self.env.service, accepted["job_id"], timeout=30)
        return Decision(Reply(202, accepted, None), DecisionJob(accepted["job_id"], actor))

    def poll(self, job):
        return Reply(200, wait_job(self.env.service, job.job_id), None)


def _create(env, kind):
    if kind == "strategy_stop":
        env.strategy()
        return env.stop()["request"]["id"]
    if kind == "policy_add":
        return env.policy()["request"]["id"]
    if kind in ("policy_remove", "policy_replace"):
        added = env.policy()["request"]["id"]
        env.decide(added)
        policy_id = env.conn.execute("SELECT id FROM ops_policies").fetchone()[0]
        body = {"kind": kind, "policy_id": policy_id, "reason": "古い"}
        if kind == "policy_replace":
            body["text"] = "新しい方針"
        return env.create(body)["request"]["id"]
    env.add_source()
    return env.news()["request"]["id"]


KINDS = ("strategy_stop", "policy_add", "policy_remove", "policy_replace", "news_source_set")


def _record(env, request_id):
    data = read(_Daemon(env), -request_id).data
    return ApprovalRecord(approval_id=-request_id, message_id=101, guild_id=GUILD,
                          channel_id=CHANNEL, payload_sha256=data["payload_sha256"],
                          display_generation=1, state="fresh"), data


@pytest.mark.parametrize("kind", KINDS)
def test_the_real_materials_of_every_kind_render_without_unreadable_lines(env, kind):
    request_id = _create(env, kind)
    record, data = _record(env, request_id)
    text = render_card(record, data)
    assert blocks(-request_id, data) == (False, False), text
    assert "読めない" not in text and "【書いた文】" in text
    assert text.startswith(f"[依頼]\n#r{request_id} ")


@pytest.mark.parametrize("decision,state", [("approve", "done"), ("reject", "rejected")])
@pytest.mark.parametrize("kind", KINDS)
def test_a_press_on_the_card_decides_the_real_request(env, kind, decision, state):
    request_id = _create(env, kind)
    record, _data = _record(env, request_id)
    gate = GateService(BotState.empty().with_record(record), guild_id=GUILD,
                       channel_id=CHANNEL, allowlist_user_ids=(USER,), client=_Daemon(env))

    def press(action, message_id):
        return gate.handle(Interaction(encode_custom_id(action, -request_id), GUILD, CHANNEL,
                                       USER, message_id, 1), now=1)

    claimed = press("claim" if decision == "approve" else "reject", 101)
    assert claimed.confirm_view is not None
    assert gate.bind_confirm(-request_id, 201)
    result = gate.perform(press("confirm", 201).decision)
    assert env.row(request_id)["state"] == state
    assert env.row(request_id)["decided_via"] == "discord"
    assert gate.state.record(-request_id).state == "done", result.text
    assert f"依頼 r{request_id}" in result.text and "経路: Discord" in result.text


def test_a_card_for_a_new_source_shows_the_check_and_offers_only_a_reject(env, monkeypatch):
    from . import _news_fake
    _news_fake.install(monkeypatch)
    reply = env.create({"kind": "news_source_add", "name": "example", "fetcher": "feed",
                        "url": "https://news.example.com/private-path/feed", "reason": "依頼"})
    request_id = wait_job(env.service, reply["job_id"])["result"]["request_id"]
    record, data = _record(env, request_id)

    text = render_card(record, data)

    assert blocks(-request_id, data) == (True, False), text
    assert "host: news.example.com" in text and "記事: 3 件 (本文あり: 2 件)" in text
    assert "afx_confirm" in text
    assert "private-path" not in text and "見出し 1" not in text

    gate = GateService(BotState.empty().with_record(record), guild_id=GUILD,
                       channel_id=CHANNEL, allowlist_user_ids=(USER,), client=_Daemon(env))
    # ボタンは出ないが、信号を直接送られても登録しない
    gate.handle(Interaction(encode_custom_id("claim", -request_id), GUILD, CHANNEL,
                            USER, 101, 1), now=1)
    if gate.bind_confirm(-request_id, 201):
        forged = gate.handle(Interaction(encode_custom_id("confirm", -request_id), GUILD, CHANNEL,
                                         USER, 201, 1), now=1)
        gate.perform(forged.decision)
    assert env.row(request_id)["state"] == "waiting"
    assert env.conn.execute("SELECT COUNT(*) FROM news_sources").fetchone()[0] == 0

    gate = GateService(BotState.empty().with_record(record), guild_id=GUILD,
                       channel_id=CHANNEL, allowlist_user_ids=(USER,), client=_Daemon(env))
    asked = gate.handle(Interaction(encode_custom_id("reject", -request_id), GUILD, CHANNEL,
                                    USER, 101, 1), now=1)
    assert asked.confirm_view is not None and gate.bind_confirm(-request_id, 201)
    pressed = gate.handle(Interaction(encode_custom_id("confirm", -request_id), GUILD, CHANNEL,
                                      USER, 201, 1), now=1)
    gate.perform(pressed.decision)
    assert env.row(request_id)["state"] == "rejected"


def test_a_stale_card_after_another_route_decided_applies_nothing(env):
    request_id = _create(env, "policy_add")
    record, _data = _record(env, request_id)
    gate = GateService(BotState.empty().with_record(record), guild_id=GUILD,
                       channel_id=CHANNEL, allowlist_user_ids=(USER,), client=_Daemon(env))
    asked = gate.handle(Interaction(encode_custom_id("claim", -request_id), GUILD, CHANNEL,
                                    USER, 101, 1), now=1)
    assert asked.confirm_view is not None and gate.bind_confirm(-request_id, 201)
    env.decide(request_id, "reject")

    pressed = gate.handle(Interaction(encode_custom_id("confirm", -request_id), GUILD, CHANNEL,
                                      USER, 201, 1), now=1)
    result = gate.perform(pressed.decision)

    assert env.row(request_id)["state"] == "rejected"
    assert env.conn.execute("SELECT COUNT(*) FROM ops_policies").fetchone()[0] == 0
    assert "却下" in result.text and "経路: MCP" in result.text


def _decide_by_card(env, request_id):
    record, data = _record(env, request_id)
    gate = GateService(BotState.empty().with_record(record), guild_id=GUILD,
                       channel_id=CHANNEL, allowlist_user_ids=(USER,), client=_Daemon(env))
    gate.handle(Interaction(encode_custom_id("claim", -request_id), GUILD, CHANNEL,
                            USER, 101, 1), now=1)
    assert gate.bind_confirm(-request_id, 201)
    pressed = gate.handle(Interaction(encode_custom_id("confirm", -request_id), GUILD, CHANNEL,
                                      USER, 201, 1), now=1)
    return gate, pressed.decision


def test_a_card_says_that_the_policy_file_is_still_pending(env, monkeypatch):
    from agentic_fx import policy_projection
    request_id = _create(env, "policy_add")
    gate, decision = _decide_by_card(env, request_id)

    def full(path, payload):
        raise OSError(28, "No space left on device")

    # 決定の前の整合は通し、変更の後の作り直しだけを落とす
    env.service.regenerate_policy()
    monkeypatch.setattr(policy_projection, "_atomic_replace", full)

    result = gate.perform(decision)

    assert gate.state.record(-request_id).state == "done"
    assert "実行済み" in result.text and "反映を待っています" in result.text
    closed = request_terminal(-request_id, read(_Daemon(env), -request_id).data)
    assert "反映を待っています" in closed


def test_a_card_answered_too_late_is_shown_as_expired(env, monkeypatch):
    request_id = _create(env, "policy_add")
    gate, decision = _decide_by_card(env, request_id)
    original = env.service._request_row

    def late(conn, wanted):
        row = original(conn, wanted)
        if conn is env.service._decide_conn:
            env.wall.advance(days=1)
        return row

    monkeypatch.setattr(env.service, "_request_row", late)

    result = gate.perform(decision)

    assert "期限切れ" in result.text and "別の経路" not in result.text
    assert gate.state.record(-request_id).state == "done"


def test_a_card_of_a_policy_with_a_secret_shows_why_and_offers_only_rejection(env):
    from .test_change_requests import CANARY_SECRET, _old_row_with_a_secret
    request_id = _old_row_with_a_secret(env)
    record, data = _record(env, request_id)
    shown = render_card(record, data)
    assert blocks(-request_id, data) == (True, False)
    assert "方針の本文 (鍵のように見える部分があります)" in shown and CANARY_SECRET not in shown


# ------------------------------------------------------------------ 実物の承認の詳細

NAME = "sma_cross"
CONFIG = "kind: {kind}\nparams:\n  period: {period}\n"


def _detail(env, approval_id):
    return json.loads(json.dumps(env.service().approval_detail(OPERATOR, approval_id)))


@pytest.mark.parametrize("kind,updated", [("strategy", False), ("strategy", True),
                                          ("indicator", False), ("indicator", True)])
def test_a_real_approval_detail_keeps_every_button(ops_env, kind, updated):
    plugins = ops_env.plugins_root
    if updated:
        old = make_version(plugins, NAME, plugin_py="x = 1\n",
                           config=CONFIG.format(kind=kind, period=14))
        make_live(plugins, NAME, old)
    digest = make_staging(plugins, 7, NAME, plugin_py="x = 2\n",
                          config=CONFIG.format(kind=kind, period=10))
    approval_id = insert_approval(ops_env, approval_payload(NAME, kind=kind, digest=digest))
    detail = _detail(ops_env, approval_id)

    assert blocks(approval_id, detail) == (False, False), detail


def test_a_real_reevaluation_detail_keeps_every_button(fx, ops_env):  # noqa: F811
    _with_comparison(fx, ops_env)
    detail = _detail(ops_env, fx.approval_id)

    assert detail["candidate_origin"] == "reevaluation"
    assert blocks(fx.approval_id, detail) == (False, False), detail
