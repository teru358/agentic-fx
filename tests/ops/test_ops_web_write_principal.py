"""廃止した web の書込みの principal (ops-web-write)。

名前は鍵の一覧の互換のために残り、権限は持たない。登録と交換は断り、失効だけを通す。
"""
from __future__ import annotations

import threading

import pytest

from agentic_fx.ops import ErrorCode, OpsError, contracts, keys
from agentic_fx.ops.api_server import ROUTES
from agentic_fx.ops.contracts import Principal

from .conftest import APPROVER, OPERATOR
from .test_ac56_57_ops_principals import _wait_job

RETIRED = Principal.OPS_WEB_WRITE
H = "X-Afx-Asserted-Actor"
ALICE = "web:alice"


def _path(route) -> str:
    path = route.pattern.pattern.strip("^$")
    path = path.replace("(?P<id>[^/]+)", "999999").replace("(?P<order_id>[^/]+)", "999999")
    return path.replace("(?P<name>[^/]+)", "p1")


def _enroll_as_before(directory, monkeypatch, *, hook=keys._noop):
    """廃止する前の版で登録した鍵を作る。"""
    with monkeypatch.context() as patch:
        patch.setattr(keys, "RETIRED_PRINCIPALS", frozenset())
        keys.enroll(directory, RETIRED, hook=hook)


def _key_dir(ops_env):
    directory = keys.key_dir(ops_env.root)
    keys.initialize(directory, root=ops_env.root)
    return directory


def _state(directory) -> tuple[str, str | None] | None:
    return keys.principal_entry(directory, RETIRED)


def test_the_retired_principal_holds_no_scope_and_no_actor_rule():
    assert contracts.PRINCIPAL_SCOPES[RETIRED] == frozenset()
    assert RETIRED not in contracts.ACTOR_RULES
    assert set(contracts.ACTOR_RULES) == {Principal.OPS_BOT}
    assert contracts.ACTOR_PRINCIPALS == frozenset(contracts.ACTOR_RULES)
    assert contracts.ACTOR_RULES[Principal.OPS_BOT].max_bytes == 28
    assert keys.RETIRED_PRINCIPALS == frozenset({RETIRED})
    holders = {p for p, scopes in contracts.PRINCIPAL_SCOPES.items()
               if contracts.Scope.IMPROVE_RUN in scopes}
    assert holders == {Principal.OPERATOR, Principal.APPROVER}
    with pytest.raises(OpsError):
        contracts.validate_asserted_actor(RETIRED, ALICE)


def test_a_key_left_active_can_call_no_endpoint(ops_env, monkeypatch):
    # 書込みを無効にせずに新しい版を入れた場合、有効な鍵が残っても何もできない
    from ._api import make_api
    _enroll_as_before(_key_dir(ops_env), monkeypatch)
    api = make_api(ops_env)
    try:
        client = api.client(RETIRED)
        body = {"payload_sha256": "0" * 64, "expected_generation": 0, "question": "q",
                "idea": "i", "text": "t", "acknowledge": True, "expected_attempts": 0,
                "expected_last_attempt_at": None}
        for route in ROUTES:
            payload = body if route.method == "POST" else None
            response = client.request(route.method, _path(route), json=payload,
                                      headers={"Idempotency-Key": f"k-{route.handler}"})
            assert response.status_code == 403, route.handler
            assert response.json()["error"]["code"] == "forbidden", route.handler
            actor = client.request(route.method, _path(route), json=payload,
                                   headers={"Idempotency-Key": f"a-{route.handler}", H: ALICE})
            assert actor.status_code == 400, route.handler
        assert len(ROUTES) == 44
        assert ops_env.ops_rows() == []
    finally:
        for c in api.clients:
            c.close()
        api.server.stop(5.0)


@pytest.mark.parametrize("op", [keys.enroll, keys.rotate])
def test_enroll_and_rotate_are_refused_and_change_nothing(ops_env, op):
    directory = _key_dir(ops_env)
    before = {p.name: p.read_bytes() for p in directory.iterdir()}
    with pytest.raises(keys.KeySetError) as raised:
        op(directory, RETIRED)
    assert raised.value.code == "principal_retired"
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == before


@pytest.mark.parametrize("action", ["enroll", "rotate"])
def test_the_keys_command_says_only_revoke_is_left(ops_env, monkeypatch, capsys, action):
    _enroll_as_before(_key_dir(ops_env), monkeypatch)
    assert keys.run_keys_command(ops_env.root, action, "ops-web-write") == 1
    err = capsys.readouterr().err
    assert "principal_retired" in err and "afx keys revoke ops-web-write" in err


def test_revoking_an_unenrolled_retired_key_does_not_suggest_enrolling(ops_env, capsys):
    _key_dir(ops_env)
    assert keys.run_keys_command(ops_env.root, "revoke", "ops-web-write") == 1
    err = capsys.readouterr().err
    assert "not_enrolled" in err and "することはありません" in err and "enroll ops-web-write" not in err


def test_a_revoked_key_leaves_a_key_list_the_api_opens_with(ops_env, monkeypatch):
    from ._api import make_api
    directory = _key_dir(ops_env)
    _enroll_as_before(directory, monkeypatch)
    keys.enroll(directory, Principal.OPS_BOT)
    assert keys.run_keys_command(ops_env.root, "revoke", "ops-web-write") == 0
    assert _state(directory) == ("revoked", None)
    keys.load_keyset(directory)
    api = make_api(ops_env)
    try:
        assert api.client(Principal.OPS_BOT).get("/v1/status").status_code == 200
    finally:
        for c in api.clients:
            c.close()
        api.server.stop(5.0)


class _Stop(Exception):
    pass


@pytest.mark.parametrize("op", ["enroll", "rotate"])
def test_a_key_stuck_mid_change_stays_unrepaired_and_the_list_does_not_load(
        ops_env, monkeypatch, op):
    directory = _key_dir(ops_env)

    def stop_after_preparing(step):
        if step == "preparing:renamed":
            raise _Stop(step)

    with monkeypatch.context() as patch:
        patch.setattr(keys, "RETIRED_PRINCIPALS", frozenset())
        if op == "rotate":
            keys.enroll(directory, RETIRED)
        with pytest.raises(_Stop):
            getattr(keys, op)(directory, RETIRED, hook=stop_after_preparing)
    assert _state(directory) == ("preparing", op)
    with pytest.raises(keys.KeySetError) as raised:
        keys.load_keyset(directory)
    assert raised.value.code == "ready_not_committed"
    for blocked, code in ((keys.enroll, "principal_retired"), (keys.rotate, "principal_retired"),
                          (keys.revoke, "invalid_state")):
        with pytest.raises(keys.KeySetError) as raised:
            blocked(directory, RETIRED)
        assert raised.value.code == code
    assert _state(directory) == ("preparing", op)


# ---------------------------------------------------------------- 残る改善の開始 (operator)

def test_decisions_still_need_a_pidfd_verified_peer():
    from agentic_fx.ops import api_server
    assert api_server._PIDFD_REQUIRED == frozenset({contracts.Scope.DECIDE,
                                                    contracts.Scope.LOCAL_GUARD})


class _Improve:
    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def submit_manual(self, *, on_prepared=None):
        self.calls += 1
        if on_prepared is not None:
            on_prepared(17)
        self.started.set()
        self.release.wait(10)
        return 17


def _post_improve(client, key="k1", body=None):
    return client.post("/v1/improve/runs", json={} if body is None else body,
                       headers={"Idempotency-Key": key})


@pytest.fixture
def improve_api(ops_env):
    from ._api import make_api
    _key_dir(ops_env)
    sup = _Improve()
    api_env = make_api(ops_env, service_kwargs={"improve_supervisor": sup})
    api_env.sup = sup
    yield api_env
    sup.release.set()
    for client in api_env.clients:
        client.close()
    api_env.server.stop(5.0)


def test_the_operator_still_starts_an_improve_without_an_actor(improve_api):
    reply = _post_improve(improve_api.client(OPERATOR))
    assert reply.status_code == 202, reply.text
    job = improve_api.service.jobs.lookup(reply.json()["data"]["job_id"])
    assert (job.authenticated_principal, job.asserted_actor) == (OPERATOR, None)
    assert _post_improve(improve_api.client(APPROVER), key="k2").status_code == 409


def test_a_forged_body_actor_is_400_and_records_nothing(improve_api, ops_env):
    forged = _post_improve(improve_api.client(OPERATOR), body={"asserted_actor": ALICE})
    assert forged.status_code == 400
    assert forged.json()["error"]["code"] == "invalid_argument"
    assert ops_env.ops_rows() == []
    assert improve_api.sup.calls == 0


def test_a_second_improve_while_one_runs_is_improve_running(improve_api):
    client = improve_api.client(OPERATOR)
    assert _post_improve(client, key="k1").status_code == 202
    assert improve_api.sup.started.wait(5)
    second = _post_improve(client, key="k2")
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "improve_running"
    assert improve_api.sup.calls == 1


def test_the_same_idempotency_key_returns_the_same_job(improve_api):
    client = improve_api.client(OPERATOR)
    first = _post_improve(client, key="same")
    assert first.status_code == 202
    assert improve_api.sup.started.wait(5)
    again = _post_improve(client, key="same")
    assert again.status_code == 202, again.text
    assert again.json()["data"]["job_id"] == first.json()["data"]["job_id"]
    improve_api.sup.release.set()
    assert _wait_job(client, first.json()["data"]["job_id"])["state"] == "done"
    done = _post_improve(client, key="same")
    assert done.json()["data"]["job_id"] == first.json()["data"]["job_id"]
    assert improve_api.sup.calls == 1


@pytest.mark.parametrize("call", ["get_job", "approve", "reject", "improve"])
def test_every_operation_is_forbidden_to_the_retired_principal(ops_env, call):
    service = ops_env.service(improve_supervisor=_Improve())
    approval = ops_env.make_plugin_approval("p1", 1.0)
    calls = {
        "get_job": lambda: service.get_job(RETIRED, "0" * 32),
        "approve": lambda: service.approve(RETIRED, approval, "0" * 64),
        "reject": lambda: service.reject(RETIRED, approval),
        "improve": lambda: service.improve(RETIRED, "k"),
    }
    with pytest.raises(OpsError) as raised:
        calls[call]()
    assert raised.value.code is ErrorCode.FORBIDDEN
    assert ops_env.ops_rows() == []
    assert ops_env.approval(approval)["status"] == "pending"
