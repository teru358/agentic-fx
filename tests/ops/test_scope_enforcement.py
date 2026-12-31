"""ops 関数は scope 表だけで認可する。operator は decide / local_guard を持たない。"""
from __future__ import annotations

import dataclasses
import time

import pytest

from agentic_fx.ops import ErrorCode, OpsError
from agentic_fx.ops.contracts import (PRINCIPAL_SCOPES, SHELL_SCOPES, Principal, Scope,
                                      ShellCaller, assert_authorized, validate_principal_scopes)
from agentic_fx.ops.jobs import JobRegistry
from agentic_fx.ops.service import ENDPOINTS

from .conftest import OPERATOR, digest_of


def test_operator_cannot_decide_or_use_local_guard(ops_env):
    service = ops_env.service()
    approval_id = ops_env.raw_approval()
    calls = [
        lambda: service.approve(OPERATOR, approval_id, "0" * 64),
        lambda: service.reject(OPERATOR, approval_id, payload_sha256=digest_of(ops_env, approval_id)),
        lambda: service.retry(OPERATOR, approval_id, "0" * 64),
        lambda: service.reset_kill_switch(OPERATOR, 1),
    ]
    for call in calls:
        with pytest.raises(OpsError) as raised:
            call()
        assert raised.value.code is ErrorCode.FORBIDDEN
    assert ops_env.ops_rows() == []
    assert ops_env.approval(approval_id)["status"] == "pending"


def test_scope_table_matches_the_spec():
    assert PRINCIPAL_SCOPES[Principal.OPERATOR] == frozenset({
        Scope.STATUS_READ, Scope.EVENTS_READ, Scope.APPROVALS_LIST, Scope.APPROVALS_DETAIL,
        Scope.LOGS_READ, Scope.JOBS_OWN, Scope.OPERATE, Scope.GUIDANCE_READ,
        Scope.IMPROVE_RUN, Scope.SUPERVISE_READ})
    assert PRINCIPAL_SCOPES[Principal.APPROVER] == frozenset(Scope)
    assert PRINCIPAL_SCOPES[Principal.OPS_WEB_WRITE] == frozenset()
    validate_principal_scopes()
    with pytest.raises(ValueError):
        validate_principal_scopes({Principal.OPERATOR: frozenset({Scope.LOCAL_GUARD}),
                                   Principal.APPROVER: frozenset(Scope)})
    scopes = dict(PRINCIPAL_SCOPES)
    scopes[Principal.OPS_WEB] = frozenset({Scope.GUIDANCE_READ})
    with pytest.raises(ValueError, match="guidance.read is operator/approver-only"):
        validate_principal_scopes(scopes)


@pytest.mark.parametrize("principal", [Principal.OPS_BOT, Principal.OPS_WEB,
                                       Principal.OPS_WEB_WRITE, Principal.OPS_NOTIFY])
def test_operate_is_refused_in_any_row_other_than_operator_and_approver(principal):
    scopes = dict(PRINCIPAL_SCOPES)
    scopes[principal] = PRINCIPAL_SCOPES[principal] | {Scope.OPERATE}
    with pytest.raises(ValueError, match="operate is operator/approver-only"):
        validate_principal_scopes(scopes)


@pytest.mark.parametrize("principal", [Principal.OPS_BOT, Principal.OPS_WEB,
                                       Principal.OPS_WEB_WRITE, Principal.OPS_NOTIFY])
def test_improve_run_is_refused_outside_operator_and_approver(principal):
    scopes = dict(PRINCIPAL_SCOPES)
    scopes[principal] = PRINCIPAL_SCOPES[principal] | {Scope.IMPROVE_RUN}
    with pytest.raises(ValueError, match="improve.run is"):
        validate_principal_scopes(scopes)


def test_the_retired_principal_cannot_be_given_local_guard_or_guidance_read():
    for scope in (Scope.LOCAL_GUARD, Scope.GUIDANCE_READ):
        scopes = dict(PRINCIPAL_SCOPES)
        scopes[Principal.OPS_WEB_WRITE] = frozenset({scope})
        with pytest.raises(ValueError):
            validate_principal_scopes(scopes)


def test_jobs_are_visible_only_to_their_owner(ops_env):
    import concurrent.futures
    future = concurrent.futures.Future()
    service = ops_env.service(ask_submitter=lambda q: future)
    reply = service.ask(OPERATOR, "k", "質問")
    with pytest.raises(OpsError) as raised:
        service.get_job(Principal.APPROVER, reply["job_id"])
    assert raised.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(OpsError) as raised:
        service.cancel_job(Principal.APPROVER, reply["job_id"])
    assert raised.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(OpsError) as raised:
        service.cancel_job(OPERATOR, reply["job_id"])
    assert raised.value.code is ErrorCode.JOB_RUNNING
    future.set_result("x")


def test_scope_table_without_every_principal_or_with_a_repeated_scope_is_refused():
    with pytest.raises(ValueError):
        validate_principal_scopes({Principal.APPROVER: frozenset(Scope)})
    with pytest.raises(ValueError):
        validate_principal_scopes({Principal.OPERATOR: (Scope.STATUS_READ, Scope.STATUS_READ),
                                   Principal.APPROVER: frozenset(Scope)})


@pytest.mark.parametrize("caller", ["approver", None, object()])
def test_caller_that_is_neither_a_principal_nor_the_shell_is_forbidden(caller):
    with pytest.raises(OpsError) as raised:
        assert_authorized(caller, Scope.STATUS_READ)
    assert raised.value.code is ErrorCode.FORBIDDEN


def _every_endpoint(service):
    return {
        "status": lambda p: service.status(p),
        "log": lambda p: service.log(p, 1),
        "activity": lambda p: service.activity(p, 1),
        "approval_detail": lambda p: service.approval_detail(p, 9999),
        "approval_change": lambda p: service.approval_change(p, 9999),
        "improve_run": lambda p: service.improve_run(p, 9999),
        "improve_runs": lambda p: service.improve_runs(p),
        "approval_list": lambda p: service.approval_list(p),
        "plugin_list": lambda p: service.plugin_list(p),
        "plugin_detail": lambda p: service.plugin_detail(p, "missing"),
        "reflection_status": lambda p: service.reflection_status(p, 9999),
        "whoami": lambda p: service.whoami(p),
        "performance": lambda p: service.performance(p, "7d"),
        "job_get": lambda p: service.get_job(p, "missing"),
        "events": lambda p: service.events_after(p, after=0, limit=1),
        "ask": lambda p: service.ask(p, f"k-ask-{p}", "質問"),
        "approve": lambda p: service.approve(p, 9999, "0" * 64),
        "reject": lambda p: service.reject(p, 9999, payload_sha256="0" * 64),
        "retry": lambda p: service.retry(p, 9999, "0" * 64),
        "killswitch_reset": lambda p: service.reset_kill_switch(p, 0),
        "reflection_retry": lambda p: service.retry_reflection(
            p, f"k-ref-{p}", 9999, expected_attempts=0, expected_last_attempt_at=None),
        "improve": lambda p: service.improve(p, f"k-imp-{p}"),
        "backlog_add": lambda p: service.add_backlog(p, f"k-bl-{p}", "idea"),
        "backlog_list": lambda p: service.list_backlog(p),
        "backlog_reject": lambda p: service.transition_backlog(p, 9999, "reject"),
        "backlog_reopen": lambda p: service.transition_backlog(p, 9999, "reopen"),
        "backlog_note": lambda p: service.transition_backlog(p, 9999, "note"),
        "policy": lambda p: service.add_policy(p, f"k-pol-{p}", "text"),
        "policy_show": lambda p: service.show_policy(p),
        "policy_remove": lambda p: service.remove_policy(p, f"k-pol-rem-{p}", 9999),
        "policy_reconcile": lambda p: service.reconcile_policy(p, f"k-pol-rec-{p}"),
        "job_cancel": lambda p: service.cancel_job(p, "missing"),
        "supervise_health": lambda p: service.supervise_health(p),
        "supervise_positions": lambda p: service.supervise_positions(p),
        "supervise_strategies": lambda p: service.supervise_strategies(p),
        "supervise_improve": lambda p: service.supervise_improve(p),
        "supervise_improve_write": lambda p: service.supervise_improve_write(
            p, f"k-sup-{p}", {"action": "cancel", "seq": 0}),
        "supervise_config": lambda p: service.supervise_config(p),
        "supervise_market": lambda p: service.supervise_market(p),
        "request_list": lambda p: service.request_list(p),
        "request_get": lambda p: service.request_get(p, 9999),
        "request_create": lambda p: service.request_create(
            p, f"k-rc-{p}", {"kind": "policy_remove", "policy_id": 9999, "reason": "r"}),
        "request_withdraw": lambda p: service.request_withdraw(p, f"k-rw-{p}", 9999),
        "request_decide": lambda p: service.request_decide(p, 9999, "approve", "0" * 64),
        "supervise_task": lambda p: service.supervise_task(
            p, f"k-st-{p}", {"action": "backlog_reject", "backlog_id": 9999}),
    }


def test_every_endpoint_admits_exactly_the_principals_holding_its_scope(ops_env):
    """endpoint 表の scope と ops 関数の認可が同じ答えを返す (総当たり)。"""
    service = ops_env.service()
    calls = _every_endpoint(service)
    assert set(calls) == set(ENDPOINTS)
    for code, call in calls.items():
        for principal in Principal:
            allowed = ENDPOINTS[code].scope in PRINCIPAL_SCOPES[principal]
            try:
                call(principal)
                outcome = None
            except OpsError as exc:
                outcome = exc.code
            assert (outcome is ErrorCode.FORBIDDEN) is (not allowed), (code, principal.value)


def test_the_shell_holds_exactly_three_scopes():
    assert SHELL_SCOPES == frozenset({Scope.STATUS_READ, Scope.OPERATE, Scope.IMPROVE_RUN})
    for scope in Scope:
        if scope in SHELL_SCOPES:
            assert_authorized(ShellCaller.SHELL, scope)
        else:
            with pytest.raises(OpsError) as raised:
                assert_authorized(ShellCaller.SHELL, scope)
            assert raised.value.code is ErrorCode.FORBIDDEN


def test_every_endpoint_admits_the_shell_only_for_its_three_scopes(ops_env):
    service = ops_env.service()
    calls = _every_endpoint(service)
    assert set(calls) == set(ENDPOINTS)
    for code, call in calls.items():
        if code == "whoami":
            continue  # principal 自身を答える関数で、shell は呼べない (型が Principal)
        try:
            call(ShellCaller.SHELL)
            outcome = None
        except OpsError as exc:
            outcome = exc.code
        allowed = ENDPOINTS[code].scope in SHELL_SCOPES
        assert (outcome is ErrorCode.FORBIDDEN) is (not allowed), code


def test_the_shell_cannot_decide_or_use_local_guard_and_nothing_changes(ops_env):
    """決定 3 つと保護の回復 2 つは shell から拒否される。拒否は監査行を作る前で、状態も台帳も変わらない。"""
    service = ops_env.service()
    approval_id = ops_env.raw_approval()
    ops_env.state.update(kill_switch_latched=True)
    before_state = ops_env.state.load()
    before_approval = tuple(ops_env.approval(approval_id))
    calls = [
        lambda: service.approve(ShellCaller.SHELL, approval_id, "0" * 64),
        lambda: service.reject(ShellCaller.SHELL, approval_id, payload_sha256=digest_of(ops_env, approval_id)),
        lambda: service.retry(ShellCaller.SHELL, approval_id, "0" * 64),
        lambda: service.reset_kill_switch(ShellCaller.SHELL, before_state.kill_switch_generation),
    ]
    for call in calls:
        with pytest.raises(OpsError) as raised:
            call()
        assert raised.value.code is ErrorCode.FORBIDDEN
    assert ops_env.ops_rows() == []
    assert tuple(ops_env.approval(approval_id)) == before_approval
    assert ops_env.state.load() == before_state
    assert service.jobs._jobs == {}


def test_job_owner_is_the_pair_of_principal_and_asserted_actor():
    registry = JobRegistry(monotonic=time.monotonic)
    job = registry.enqueue_single(OPERATOR, None, "ask", lambda j: {}, deadline_seconds=60,
                                  busy_code=ErrorCode.MISSION_BUSY)
    assert registry.get(job.id, OPERATOR, None) is job
    with pytest.raises(OpsError) as raised:
        registry.get(job.id, OPERATOR, "someone")
    assert raised.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(OpsError) as raised:
        registry.cancel(job.id, OPERATOR, "someone")
    assert raised.value.code is ErrorCode.NOT_FOUND


@pytest.mark.parametrize("scope", [Scope.DECIDE, Scope.STATUS_READ])
def test_authorization_follows_the_endpoint_table(ops_env, monkeypatch, scope):
    """表の scope を書き換えると ops 関数の認可がそれに従う (表が唯一の正)。"""
    service = ops_env.service()
    calls = _every_endpoint(service)
    for code in ENDPOINTS:
        monkeypatch.setitem(ENDPOINTS, code, dataclasses.replace(ENDPOINTS[code], scope=scope))
    for code, call in calls.items():
        try:
            call(OPERATOR)
            outcome = None
        except OpsError as exc:
            outcome = exc.code
        forbidden = scope not in PRINCIPAL_SCOPES[OPERATOR]
        assert (outcome is ErrorCode.FORBIDDEN) is forbidden, (code, outcome)
