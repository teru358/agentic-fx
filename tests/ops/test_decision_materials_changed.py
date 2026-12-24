"""承認の直前の再判定で待ちへ戻したとき、job の結果に固定の理由が載る。"""
from __future__ import annotations

import json

import pytest

from agentic_fx.plugin import switch

from .conftest import APPROVER, digest_of, wait_job


@pytest.mark.parametrize("kind", ["approve", "retry"])
def test_the_job_result_says_the_materials_changed(ops_env, monkeypatch, kind):
    approval_id = ops_env.make_plugin_approval()

    def judged(conn, _approval_id, payload, **_kwargs):
        updated = {**payload, "rejudge_findings": [{"name": "twin", "kind": "duplicate"}]}
        conn.execute("UPDATE approval_requests SET payload_json=? WHERE id=?",
                     (json.dumps(updated), _approval_id))
        conn.commit()
        return updated

    monkeypatch.setattr(switch, "_rejudge_indicator_at_approval", judged)
    service = ops_env.service()
    reply = getattr(service, kind)(APPROVER, approval_id, digest_of(ops_env, approval_id))
    job = wait_job(service, reply["job_id"])
    assert (job["state"], job["result_code"]) == ("failed", "invalid_state")
    assert job["result"] == {"approval_id": approval_id, "outcome": "still_pending",
                             "status": "pending", "reason": "materials_changed"}
    assert ops_env.approval(approval_id)["status"] == "pending"
    detail = service.approval_detail(APPROVER, approval_id)
    assert detail["rejudge_findings"] == [{"name": "twin", "kind": "duplicate"}]
    assert detail["payload_sha256"] == digest_of(ops_env, approval_id)


def test_the_listed_digest_is_the_one_the_detail_shows_and_follows_the_content(ops_env):
    approval_id = ops_env.make_plugin_approval()
    service = ops_env.service()

    def listed():
        (item,) = service.approval_list(APPROVER)["approvals"]
        return item["payload_sha256"]

    before = listed()
    assert before == service.approval_detail(APPROVER, approval_id)["payload_sha256"]
    ops_env.conn.execute(
        "UPDATE approval_requests SET payload_json=json_set(payload_json,'$.note','x') "
        "WHERE id=?", (approval_id,))
    ops_env.conn.commit()
    assert listed() != before
    assert listed() == service.approval_detail(APPROVER, approval_id)["payload_sha256"]
