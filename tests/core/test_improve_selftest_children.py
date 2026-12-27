"""隔離した自己試験は、試験自身の worker と cgroup の回収で合否を決める。

daemon では取引判断の worker が同時に動くので、daemon 全体の子が居ても落とさない。
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentic_fx.config import load_settings
from agentic_fx.core import improve_admission as admission
from agentic_fx.core import improve_canary, model_trial
from agentic_fx.core import improve_fingerprint as F
from agentic_fx.core.contracts import FixedClock
from agentic_fx.loops import verify_backend as VB
from agentic_fx.runners.base import MissionResult

CLOCK = FixedClock(datetime(2026, 12, 27, tzinfo=timezone.utc))
ARTIFACT = F.ArtifactIdentity("a" * 64, 1, 2, 3, 4)


@pytest.fixture
def trade_worker():
    """試験と関係なく、daemon の子として動き続ける process。"""
    proc = subprocess.Popen(["sleep", "60"])
    yield proc
    proc.kill()
    proc.wait()


class Host:
    def __init__(self):
        self.reasons = []

    def mission_allowed(self):
        return not self.reasons

    def blocking_reasons(self):
        return tuple(self.reasons)

    def cleanup_mission(self, name, deadline):
        return None

    def report_worker_not_reaped(self):
        self.reasons.append("worker_not_reaped")


class Runner:
    """自己試験に答え、本物の WorkerRunner と同じ回収の記録を残す。`reaps` は試験ごとの回収の成否。"""

    reaps: list = []
    calls = 1

    exhausted = False

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def run(self, mission):
        ctx, observe = self.kwargs["run_context"], self.kwargs["on_event"]
        self.kwargs["on_ready"]({"run_context": {
            "mission_id": str(ctx.mission_id), "staging_dir": str(ctx.staging_dir),
            "source_snapshot_dir": "/worker/source"}})

        def worker(kind, tools):
            observe({"message": {"content": json.dumps(
                {"_mcp_observed": {"kind": kind, "tools": tools}})}})

        worker("initialize", [])
        worker("tools/list", ["list_staging"])
        for _ in range(Runner.calls):
            worker("tools/call", ["list_staging"])
        if Runner.exhausted:
            cleanup = self.kwargs["cleanup_protocol"]
            cleanup.record("reaped")
            return MissionResult("failed", None, [], reason="usage limit",
                                 failure_class="resource_exhausted")
        nonce = mission.output_schema["properties"]["echo"]["const"]
        answer = json.dumps({"echo": nonce, "count": 0})
        observe({"message": {"type": "event", "message": {"content": json.dumps(
            {"type": "result", "result": answer})}}})
        reaped = Runner.reaps.pop(0)
        cleanup = self.kwargs["cleanup_protocol"]
        cleanup.record("reaped" if reaped else "not_reaped")
        cleanup.on_reaped("m-x", reaped, 0.0)
        return MissionResult("completed", {"echo": nonce, "count": 0}, [])


@pytest.fixture
def world(tmp_path, monkeypatch):
    base = load_settings(Path(__file__).resolve().parents[2] / "config/settings.yaml.example")
    settings = base.model_copy(update={"runner": base.runner.model_copy(update={
        "improve": base.runner.improve.model_copy(update={"backend": "claude", "model": "m"})})})
    decision = admission.AdmissionDecision(
        True, None, "claude", SimpleNamespace(aggregate="b" * 64), ARTIFACT)
    host = Host()
    monkeypatch.setattr(VB, "WorkerRunner", Runner)
    monkeypatch.setattr(Runner, "calls", 1)
    monkeypatch.setattr(model_trial, "_resolved", lambda settings, which: settings)
    monkeypatch.setattr(admission, "current_host", lambda: host)
    monkeypatch.setattr(admission, "choose_for_mission", lambda *a, **k: admission.MissionChoice(
        admission.worker_runner_options(decision, host), decision=decision))

    def verify():
        return VB.verify_backend(tmp_path, settings, backend="claude", provider=None, clock=CLOCK,
                                 stop_on_echo=True)

    def selftest():
        ctx = SimpleNamespace(host=host, backend="claude", artifact=ARTIFACT,
                              fingerprint=decision.fingerprint, stop_event=None)
        return improve_canary.run_selftest(ctx, settings=settings, root=tmp_path)

    def trial():
        return SimpleNamespace(ok=model_trial.improve_trial(
            tmp_path, settings, clock=CLOCK, stop_event=threading.Event()))

    return SimpleNamespace(verify=verify, selftest=selftest, trial=trial, host=host)


@pytest.mark.parametrize("entry", ["verify", "selftest", "trial"])
def test_a_running_trade_worker_does_not_fail_the_selftest(world, trade_worker, entry):
    assert trade_worker.pid in VB._descendant_pids(os.getpid())
    Runner.reaps = [True]
    assert getattr(world, entry)().ok is True


@pytest.mark.parametrize("entry", ["verify", "selftest", "trial"])
def test_the_selftest_fails_when_its_own_worker_remains(world, trade_worker, entry):
    # 子が 1 つも居ないと「CLI が起きなかった」で落ちてしまうので、別の子を置く
    Runner.reaps = [False]
    result = getattr(world, entry)()
    assert result.ok is False
    if entry == "verify":
        assert result.gate == "not_reaped"
    assert world.host.reasons == ["worker_not_reaped"]


def test_a_model_that_skips_the_tool_is_retryable_next_to_a_trade_worker(
        world, trade_worker, monkeypatch):
    monkeypatch.setattr(Runner, "calls", 0)
    Runner.reaps = [True]
    result = world.verify()
    assert result.ok is False and result.tool_not_called is True


def test_an_earlier_reap_does_not_cover_a_later_worker():
    from agentic_fx.core.mission_cleanup import CleanupProtocol

    cleanup = CleanupProtocol()
    cleanup.record("reaped")
    assert VB._left_running(cleanup, 0) == []
    assert VB._left_running(cleanup, len(cleanup.events)) == ["worker"]


def test_an_exhausted_quota_reaches_the_selftest_outcome(world, trade_worker, monkeypatch):
    monkeypatch.setattr(Runner, "exhausted", True)
    outcome = world.selftest()
    assert (outcome.ok, outcome.exhausted) == (False, True)
