"""手動の HWM 付け直しの入口は無い。旧 route は 404 で、会計・台帳・state に触れない。

過去の監査行の route は退役 route 表で旧 code に解決し、受付だけで残った旧要求は
起動時の回復で outcome_unknown になっても会計・台帳・state を変えない。"""
from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from agentic_fx.ops.contracts import Principal
from agentic_fx.ops.service import ENDPOINTS, RETIRED_ROUTE_CODES, OpsService

from ._kill_switch_ledger_rig import (LEDGER_TOKEN, LOSS, NOW, START, _gen, _ledger, _order,
                                      _snapshot, _snapshots, add_ledger_row)

OLD_ROUTES = (("GET", "/v1/killswitch/rebase-preview"), ("POST", "/v1/killswitch/rebase"))


def _seed(env):
    """ラッチ中の state・DD の snapshot・台帳 1 行を作り、(rig, 観測する値の関数) を返す。"""
    env.wall.now = NOW
    _snapshot(env.conn, NOW - timedelta(hours=12), balance=START, equity=START, hwm=START)
    _order(env.conn, "closed", pnl=-LOSS)
    _snapshot(env.conn, NOW - timedelta(minutes=1), balance=START - LOSS,
              equity=START - LOSS, hwm=START)
    env.state.update(kill_switch_latched=True)
    rig = SimpleNamespace(env=env, conn=env.conn, state=env.state)
    add_ledger_row(rig)

    def observed():
        return ([tuple(row) for row in _snapshots(env.conn)],
                [tuple(row) for row in _ledger(env.conn)],
                env.state._path.read_bytes())
    return rig, observed


@pytest.mark.parametrize("method,path", OLD_ROUTES)
def test_the_old_rebase_routes_are_404_over_the_real_uds(api, method, path):
    rig, observed = _seed(api.env)
    before, requests_before = observed(), len(api.env.ops_rows())
    client = api.client(Principal.APPROVER)
    body = {"expected_generation": _gen(rig), "preview_token": LEDGER_TOKEN}
    if method == "GET":
        response = client.get(path, params={"expected_generation": _gen(rig)})
    else:
        response = client.post(path, json=body)
    assert response.status_code == 404
    assert response.json()["ok"] is False
    assert observed() == before
    assert len(api.env.ops_rows()) == requests_before  # 受付行も作らない


def test_the_endpoint_table_holds_33_routes_and_no_rebase():
    assert len(ENDPOINTS) == 33
    assert not [code for code in ENDPOINTS if "rebase" in code]
    assert not [e.route for e in ENDPOINTS.values() if "rebase" in e.route]


def test_the_retired_route_table_holds_the_two_old_rebase_routes():
    # 退役 route 表の全体 (reconcile の行を含む) は test_reconcile_entry_retired が固定する
    assert {route: RETIRED_ROUTE_CODES[route] for route in (
        "GET /v1/killswitch/rebase-preview", "POST /v1/killswitch/rebase")} == {
        "GET /v1/killswitch/rebase-preview": "killswitch_rebase_preview",
        "POST /v1/killswitch/rebase": "killswitch_rebase"}
    assert not set(RETIRED_ROUTE_CODES) & {e.route for e in ENDPOINTS.values()}
    assert not set(RETIRED_ROUTE_CODES.values()) & set(ENDPOINTS)


def test_endpoint_code_resolves_the_old_routes_to_their_old_codes_and_the_rest_to_unknown():
    assert OpsService._endpoint_code("GET /v1/killswitch/rebase-preview") == (
        "killswitch_rebase_preview")
    assert OpsService._endpoint_code("POST /v1/killswitch/rebase") == "killswitch_rebase"
    assert OpsService._endpoint_code("POST /v1/killswitch/reset") == "killswitch_reset"
    assert OpsService._endpoint_code("POST /v1/killswitch/rebases") == "unknown"
    assert OpsService._endpoint_code("") == "unknown"


def test_the_retired_table_does_not_authorize_or_route_anything(ops_env):
    from agentic_fx.ops.api_server import ROUTES
    assert not [route for route in ROUTES if "rebase" in route.handler]
    assert not hasattr(ops_env.service(), "rebase_kill_switch")
    assert not hasattr(ops_env.service(), "rebase_preview")


def test_an_accepted_only_old_rebase_request_recovers_as_outcome_unknown_and_changes_nothing(
        ops_env):
    rig, observed = _seed(ops_env)
    audit_id = ops_env.conn.execute(
        "INSERT INTO ops_requests "
        "(request_id,endpoint,authenticated_principal,body_sha256,phase,created_at) "
        "VALUES (?,?,?,?,?,?)",
        ("request-old-rebase", "POST /v1/killswitch/rebase", "approver", "digest",
         "accepted", NOW.isoformat())).lastrowid
    ops_env.conn.commit()
    before = observed()

    # 台帳の行を作った受付行 (id 1) も受付だけで残っているので、回復は両方を終端にする。
    assert ops_env.service().recover_after_journal() == [1, audit_id]

    terminal = ops_env.conn.execute(
        "SELECT * FROM ops_requests WHERE target_ref=?", (f"audit:{audit_id}",)).fetchall()
    assert [(r["phase"], r["result_code"]) for r in terminal] == [
        ("outcome_unknown", "outcome_unknown")]
    event = ops_env.conn.execute(
        "SELECT fields_json FROM ops_events WHERE code='ops_request_terminal' AND ref=?",
        (f"audit:{audit_id}",)).fetchone()
    fields = json.loads(event["fields_json"])
    assert fields["endpoint_code"] == "killswitch_rebase"
    assert fields["result_code"] == "outcome_unknown"
    assert observed() == before
