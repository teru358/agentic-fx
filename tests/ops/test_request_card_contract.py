"""依頼のカードと daemon の契約: 本物の材料・決定・job を、bot の gate に通す。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from agentic_fx.ops.contracts import OpsError

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "afx-ops"))

from afx_ops.api_client import Decision, DecisionJob, Reply  # noqa: E402
from afx_ops.gate.request_card import blocks, read, render_card  # noqa: E402
from afx_ops.gate.service import GateService  # noqa: E402
from afx_ops.gate.state import ApprovalRecord, BotState  # noqa: E402
from afx_ops.gate.types import Interaction, encode_custom_id  # noqa: E402

from .conftest import wait_job  # noqa: E402
from .test_change_requests import BOT, env  # noqa: E402,F401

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
    if kind == "policy_remove":
        added = env.policy()["request"]["id"]
        env.decide(added)
        policy_id = env.conn.execute("SELECT id FROM ops_policies").fetchone()[0]
        return env.create({"kind": "policy_remove", "policy_id": policy_id,
                           "reason": "古い"})["request"]["id"]
    env.add_source()
    return env.news()["request"]["id"]


KINDS = ("strategy_stop", "policy_add", "policy_remove", "news_source_set")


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
    assert text.startswith(f"依頼 r{request_id} ")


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
