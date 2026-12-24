"""内容の hash が変わった承認カードの出し直しと、止めた相手を出し切れないカード。"""
from __future__ import annotations

import os
from dataclasses import replace

import pytest

from afx_ops.api_client import Decision, DecisionJob, Reply
from afx_ops.gate import reconcile, state as gate_state
from afx_ops.gate.render import (FINDINGS_HIDDEN_NOTE, findings_hidden, footer, primary_view,
                                 render_approval)
from afx_ops.gate.service import GateService
from afx_ops.gate.state import ApprovalRecord, BotState, StateError
from afx_ops.gate.types import Interaction, encode_custom_id

from ._fakes import FakeBotClient

GUILD = 12345678901234567
CHANNEL = 12345678901234568
USER = 12345678901234569
OLD, NEW = "a" * 64, "b" * 64


def _record(**changes):
    values = dict(approval_id=7, message_id=101, guild_id=GUILD, channel_id=CHANNEL,
                  payload_sha256=OLD, display_generation=1, state="fresh")
    values.update(changes)
    return ApprovalRecord(**values)


def _gate(record, client=None):
    return GateService(BotState.empty().with_record(record), guild_id=GUILD, channel_id=CHANNEL,
                       allowlist_user_ids=(USER,),
                       client=client or FakeBotClient(Reply(200, {}, None)),
                       nonce_factory=lambda: "n")


def _click(action, record, message_id=101, generation=None):
    return Interaction(custom_id=encode_custom_id(action, 7), guild_id=GUILD, channel_id=CHANNEL,
                       user_id=USER, message_id=message_id,
                       display_generation=record.display_generation if generation is None
                       else generation)


def test_renew_replaces_the_hash_and_voids_the_old_confirmation_in_one_step():
    gate = _gate(_record())
    gate.handle(_click("claim", _record()), now=0)
    assert gate.bind_confirm(7, 55)
    saved = []
    gate.persist = lambda: saved.append(gate.state.record(7))
    assert gate.renew(7, NEW, approve_blocked=False)
    (record,) = saved
    assert (record.payload_sha256, record.display_generation, record.state) == (NEW, 2, "fresh")
    assert record.content_pending and record.edit_pending and record.confirm_message_id is None
    old = gate.handle(_click("confirm", _record(), message_id=55), now=0)
    assert old.decision is None


@pytest.mark.parametrize("record", [
    _record(state="done"),
    _record(state="in_flight", actor=f"discord:{USER}", action="approve", nonce="n", expiry=9,
            confirm_message_id=55, job_id="0" * 32)])
def test_renew_leaves_a_decision_in_progress_and_a_finished_record(record):
    gate = _gate(record)
    assert not gate.renew(7, NEW, approve_blocked=False)
    assert gate.state.record(7) == record


def test_renew_with_the_same_hash_changes_nothing():
    gate = _gate(_record())
    assert not gate.renew(7, OLD, approve_blocked=True)
    assert gate.state.record(7) == _record()


@pytest.mark.parametrize("action", ["claim", "reject", "retry"])
def test_no_decision_is_taken_while_the_post_still_shows_the_old_content(action):
    record = _record(content_pending=True)
    result = _gate(record).handle(_click(action, record), now=0)
    assert result.confirm_view is None


@pytest.mark.parametrize("action,allowed", [("claim", False), ("retry", False),
                                            ("reject", True)])
def test_a_blocked_card_takes_only_a_rejection(action, allowed):
    record = _record(approve_blocked=True)
    result = _gate(record).handle(_click(action, record), now=0)
    assert (result.confirm_view is not None) is allowed
    if not allowed:
        assert result.text == FINDINGS_HIDDEN_NOTE.format(id=7)


def test_a_blocked_card_has_neither_approve_nor_retry():
    labels = [c.label for c in primary_view(_record(approve_blocked=True)).components]
    assert labels == ["Reject"]
    assert [c.label for c in primary_view(_record()).components] == [
        "Approve", "Reject", "Retry"]


def _detail(count, *, text="x" * 30, extra=()):
    pairs = [{"name": f"twin_{n}", "kind": "duplicate"} for n in range(count)]
    warnings = [{"code": "rejudge_finding", "text": f"{text}{n}"} for n in range(count)]
    return {"status": "pending", "rejudge_findings": pairs, "warnings": warnings + list(extra),
            "change": {"name": "cand", "kind": "indicator", "classification": "new"}}


def test_findings_that_all_fit_keep_the_approve_button():
    data = _detail(5)
    assert not findings_hidden(data)
    body = render_approval(_record(), data)
    assert "twin" not in FINDINGS_HIDDEN_NOTE and "承認のボタンを外して" not in body


@pytest.mark.parametrize("data", [
    _detail(60),                                     # 合計の上限を超える
    _detail(1, text="y" * 500),                      # 1 行が切れる
    {**_detail(2), "warnings": []},                  # 警告に載っていない
    {**_detail(2), "warnings": "broken"},
    {"rejudge_findings": None, "warnings": []}])
def test_a_finding_that_does_not_fit_removes_the_approve_button(data):
    assert findings_hidden(data)


def test_the_card_says_why_and_how_to_see_the_rest():
    body = render_approval(_record(), _detail(60))
    assert FINDINGS_HIDDEN_NOTE.format(id=7).split("`")[0] in body
    assert "afx ctl approval 7" in body.replace("\\", "")


def test_exactly_one_finding_over_the_limit_is_noticed():
    line = "z" * 399
    count = 1300 // 400
    assert not findings_hidden(_detail(count, text=line[:-1]))
    assert findings_hidden(_detail(count + 1, text=line[:-1]))


def test_other_omitted_warnings_do_not_change_the_card():
    extra = [{"code": "indicator_gate", "text": "w" * 390}] * 6
    assert not findings_hidden(_detail(1, extra=extra))
    assert not findings_hidden({"warnings": extra})
    assert not findings_hidden({"rejudge_findings": [], "warnings": extra})


def test_the_flags_survive_a_snapshot_and_are_written_only_when_set(tmp_path):
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        plain = gate_state._record_object(_record())
        assert "approve_blocked" not in plain and "content_pending" not in plain
        record = _record(approve_blocked=True, content_pending=True)
        gate_state.save(fd, BotState.empty().with_record(record))
        assert gate_state.load(fd).record(7) == record
    finally:
        os.close(fd)
    with pytest.raises(StateError):
        _record(approve_blocked="yes")


def test_restart_adopts_a_post_that_still_has_the_old_footer():
    record = _record(payload_sha256=NEW, content_pending=True, edit_pending=True,
                     display_generation=2)
    old = reconcile.MessageMetadata(101, True, GUILD, CHANNEL, footer(7, OLD, 1))
    plan = reconcile.plan_reconcile(BotState.empty().with_record(record), (old,))
    assert [effect.kind for effect in plan.effects] == ["adopt"]
    plain = reconcile.plan_reconcile(
        BotState.empty().with_record(replace(record, content_pending=False)), (old,))
    assert [effect.kind for effect in plain.effects] == ["repost"]


@pytest.mark.parametrize("reason,expected", [("materials_changed", "配備していません"),
                                             ("other", "did not complete")])
def test_a_job_stopped_by_new_findings_tells_the_person(reason, expected):
    record = _record(state="in_flight", actor=f"discord:{USER}", action="approve", nonce="n",
                     expiry=9, confirm_message_id=55, job_id="0" * 32)
    client = FakeBotClient(Reply(200, {}, None))
    client.poll_reply = Reply(200, {"state": "failed", "result": {"reason": reason}}, None)
    gate = _gate(record, client)
    assert expected in gate.reconcile_in_flight(7).text
    assert gate.state.record(7).state == "fresh"


@pytest.mark.parametrize("flags", [{"approve_blocked": True}, {"content_pending": True}])
def test_the_flags_survive_release_expiry_failure_and_restart(flags):
    claimed = _record(state="claimed", actor=f"discord:{USER}", action="reject", nonce="n",
                      expiry=9, confirm_message_id=55, **flags)
    expired = _gate(claimed)
    expired.expire_due(10)
    released = _gate(replace(claimed, confirm_message_id=None))
    released.release_claim(7)
    restarted = reconcile.invalidate_restart(BotState.empty().with_record(claimed))
    in_flight = replace(claimed, state="in_flight", job_id="0" * 32)
    client = FakeBotClient(Reply(200, {}, None))
    client.poll_reply = Reply(200, {"state": "failed", "result": {}}, None)
    failed = _gate(in_flight, client)
    failed.reconcile_in_flight(7)
    for state in (expired.state, released.state, restarted, failed.state):
        record = state.record(7)
        assert record.state == "fresh"
        assert all(getattr(record, key) is True for key in flags)
