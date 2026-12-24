"""承認・却下・配備操作の通知に、決定した経路が出る。"""
from __future__ import annotations

import pytest

from afx_ops.gate.render import render_event, wants_ops_event
from afx_ops.notify.payload import encode_event

TS = "2026-12-24T03:00:00+00:00"


def _approval(decided_by, state="approved", decision="approve", **extra):
    return {"id": 1, "ts": TS, "code": "approval_state_changed", "ref": "approval:7",
            "fields": {"state": state, "decision_code": decision, "decided_by": decided_by,
                       "plugin_kind": "strategy", **extra}}


def _deploy(action="disabled", state="done", revoked=0, plugin="st"):
    return {"id": 2, "ts": TS, "code": "plugin_deploy_changed", "ref": "deploy:4",
            "fields": {"action": action, "state": state, "plugin": plugin,
                       "revoked": revoked, "decided_by": "human_cli"}}


@pytest.mark.parametrize("decided_by,route", [
    ("api:ops-bot", "Discord"), ("api:ops-web-write", "web"), ("api:approver", "afx ctl"),
    ("shell", "対話シェル"), ("human_cli", "この機械の afx plugin の命令"),
    ("system_reconcile", "自動の収束"), ("someone", "不明"), (None, "不明")])
@pytest.mark.parametrize("state", ["approved", "rejected"])
def test_every_decision_names_its_route(decided_by, route, state):
    content = render_event(_approval(decided_by, state)).content
    assert content.endswith(f"(経路: {route})")


def test_a_reevaluation_decision_names_its_route():
    event = _approval("human_cli", candidate_origin="reevaluation")
    assert "経路: この機械の" in render_event(event).content


def test_an_expiry_has_no_route():
    assert "経路" not in render_event(_approval("system", "expired", "approve")).content


def test_a_revocation_says_so():
    content = render_event(_approval("human_cli", "rejected", "revoke")).content
    assert "取り消されました" in content and "経路" in content


@pytest.mark.parametrize("action,word", [("disabled", "停止しました"),
                                         ("rolled_back", "前の版に戻しました"),
                                         ("retired", "退避しました")])
def test_a_deploy_operation_is_shown_by_default(action, word):
    event = _deploy(action)
    content = render_event(event).content
    assert "st" in content and word in content and "経路: この機械の" in content
    assert "未完" not in content and "失効" not in content
    assert wants_ops_event({"code": event["code"], **event["fields"]}, "default")


def test_an_unfinished_or_revoking_operation_says_so():
    content = render_event(_deploy(state="incomplete", revoked=1)).content
    assert "未完" in content and "版も失効" in content


@pytest.mark.parametrize("event", [_approval("api:ops-bot"), _deploy()])
def test_the_webhook_never_gets_the_actor(event):
    assert "decided_by" not in encode_event(event)
