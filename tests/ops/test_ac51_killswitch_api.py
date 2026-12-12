"""AC-51: kill switch reset の途中で落ちた後の status / reset と、次の起動での収束を API で。"""
from __future__ import annotations

import os
import resource
import subprocess
import sys
from pathlib import Path

import pytest

from agentic_fx import service as app_service
from agentic_fx.activity import ActivityLog
from agentic_fx.core.paper_dd import DDPolicy
from agentic_fx.ops.contracts import Principal


CHILD = Path(__file__).with_name("_reset_crash_child.py")


def _crash_reset(env, generation: int, point: str) -> None:
    result = subprocess.run(
        [sys.executable, str(CHILD), str(env.state._path), str(generation), point],
        capture_output=True, text=True, timeout=30,
        preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_CORE, (0, 0)))
    assert result.returncode == 17, result.stderr


@pytest.mark.parametrize("point,file_latched", [("after_marker", True),
                                                ("after_replace", False)])
def test_ac51_marker_left_by_crash_is_reported_then_settled_at_startup_then_reset(
        api, point, file_latched):
    env = api.env
    generation = env.state.update(kill_switch_latched=True).kill_switch_generation
    _crash_reset(env, generation, point)
    client = api.client(Principal.APPROVER)
    kill = client.get("/v1/status").json()["data"]["kill_switch"]
    assert kill["reconcile_required"] is True
    assert kill["latched"] is True  # 取引は止まったまま
    # 人の確認用の欄は返さない
    assert not {"requested_generation", "started_at", "file_latched"} & set(kill)
    assert env.state._load_unlocked().kill_switch_latched is file_latched
    same = client.post("/v1/killswitch/reset", json={"expected_generation": generation})
    assert same.status_code == 409 and same.json()["error"]["code"] == "invalid_state"
    assert client.post("/v1/killswitch/reconcile", json={}).status_code == 404
    assert env.state.reconcile_marker() is not None
    # 次の起動: 機械がラッチ側で確定する。ファイルが解除済みなら世代が 1 つ進む。
    app_service._settle_kill_switch(
        env.state, ActivityLog(env.root / "settle.log"), DDPolicy.LATCH)
    after = client.get("/v1/status").json()["data"]["kill_switch"]
    assert after["reconcile_required"] is False and after["latched"] is True
    assert after["generation"] == (generation if file_latched else generation + 1)
    released = client.post("/v1/killswitch/reset",
                           json={"expected_generation": after["generation"]})
    assert released.status_code == 200 and released.json()["data"]["latched"] is False
    assert env.state.load().kill_switch_latched is False


def test_ac51_crash_after_marker_removal_leaves_nothing_to_settle(api):
    env = api.env
    generation = env.state.update(kill_switch_latched=True).kill_switch_generation
    _crash_reset(env, generation, "after_unlink")
    client = api.client(Principal.APPROVER)
    kill = client.get("/v1/status").json()["data"]["kill_switch"]
    assert kill["reconcile_required"] is False and kill["latched"] is False
    before = Path(env.state._path).read_bytes()
    app_service._settle_kill_switch(
        env.state, ActivityLog(env.root / "settle.log"), DDPolicy.LATCH)
    assert Path(env.state._path).read_bytes() == before
    assert client.post("/v1/killswitch/reconcile", json={}).status_code == 404
    assert Path(env.state._path).read_bytes() == before
