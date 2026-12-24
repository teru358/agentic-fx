"""改善の開始の冪等 replay は、受理した actor だけに返る。"""
from __future__ import annotations

import threading
import time

import pytest

from agentic_fx.core.improve_supervisor import RepeatResult
from agentic_fx.ops import ErrorCode, OpsError
from agentic_fx.ops.contracts import Principal

from ._improve_repeat_fake import FakeSupervisor

BOT = Principal.OPS_BOT
D1, D2 = "discord:" + "1" * 18, "discord:" + "2" * 18


@pytest.fixture
def gate():
    event = threading.Event()
    yield event
    event.set()


def _svc(env, gate):
    sup = FakeSupervisor(lambda **kw: (gate.wait(10), RepeatResult("max_runs", 1, 3))[1])
    return env.service(improve_supervisor=sup)


def _wait_terminal(svc, job_id, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        job = svc.jobs.lookup(job_id)
        if job is None or job.state.value not in ("queued", "running"):
            return
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def _code(call):
    with pytest.raises(OpsError) as raised:
        call()
    return raised.value.code


def test_the_audit_store_checks_the_actor_for_the_bot_too(ops_env):
    audit = _svc(ops_env, threading.Event()).audit
    route = "POST /v1/improve/runs"

    def accept(actor, body):
        return audit.accept_idempotent(endpoint=route, principal=BOT, asserted_actor=actor,
                                       key="k", body=body, target_ref="improve", job_id="j1")

    first = accept(D1, {})
    assert first.request_id
    assert accept(D1, {}).job_id == "j1"
    assert _code(lambda: accept(D2, {})) is ErrorCode.FORBIDDEN
    assert _code(lambda: accept(D2, {"max_runs": 2})) is ErrorCode.FORBIDDEN
    assert _code(lambda: accept(D1, {"max_runs": 2})) is ErrorCode.IDEMPOTENCY_MISMATCH


def test_a_refused_replay_clears_the_comment(ops_env, gate, monkeypatch):
    import agentic_fx.core.improve_repeat as ir
    svc = _svc(ops_env, gate)
    svc.improve(Principal.OPERATOR, "k", max_runs=2)
    created = []
    real = ir.CommentHolder

    class Spy(real):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            created.append(self)

    monkeypatch.setattr(ir, "CommentHolder", Spy)
    assert _code(lambda: svc.improve(Principal.OPERATOR, "k", max_runs=2,
                                     comment="secret note")) is ErrorCode.IDEMPOTENCY_MISMATCH
    assert created and all(h.get() is None for h in created)


@pytest.mark.parametrize("principal", [Principal.OPERATOR, Principal.APPROVER])
def test_the_remaining_principals_replay_their_own_start(ops_env, gate, principal):
    svc = _svc(ops_env, gate)
    started = svc.improve(principal, "k", max_runs=2)
    assert svc.improve(principal, "k", max_runs=2)["job_id"] == started["job_id"]
    _wait_terminal(svc, started["job_id"])
    fresh = _svc(ops_env, gate)
    assert fresh.improve(principal, "k", max_runs=2)["job_id"] == started["job_id"]
