"""人の reconcile の入口は無い。ctl・shell は usage または help、API は未知の route で、
state・印・監査に触れない。

過去の監査行の route は退役 route 表で旧 code に解決し、受付だけで残った旧要求は
起動時の回復で outcome_unknown になっても state・印を変えない。操作面 (src・afx-ops・
docs/operations) に旧入口の名前は残らない。"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agentic_fx.ops import client
from agentic_fx.ops.contracts import Principal
from agentic_fx.ops.service import ENDPOINTS, RETIRED_ROUTE_CODES, OpsService


REPO = Path(__file__).resolve().parents[2]
OLD_ROUTE = "POST /v1/killswitch/reconcile"


def _marker_state(env):
    generation = env.state.update(kill_switch_latched=True).kill_switch_generation
    env.state._write_marker(generation)
    return generation


def _observed(env):
    return (env.state._path.read_bytes(), env.state.reconcile_marker())


def test_the_old_reconcile_route_is_404_over_the_real_uds(api):
    _marker_state(api.env)
    before, requests_before = _observed(api.env), len(api.env.ops_rows())
    for principal in (Principal.APPROVER, Principal.OPERATOR):
        response = api.client(principal).post("/v1/killswitch/reconcile", json={})
        assert response.status_code == 404
        assert response.json()["ok"] is False
    assert _observed(api.env) == before
    assert len(api.env.ops_rows()) == requests_before


def test_the_endpoint_table_holds_33_routes_and_no_reconcile_of_the_kill_switch():
    assert len(ENDPOINTS) == 33
    assert "killswitch_reconcile" not in ENDPOINTS
    assert OLD_ROUTE not in {e.route for e in ENDPOINTS.values()}


def test_the_retired_route_table_keeps_the_old_reconcile_route():
    assert RETIRED_ROUTE_CODES == {
        "GET /v1/killswitch/rebase-preview": "killswitch_rebase_preview",
        "POST /v1/killswitch/rebase": "killswitch_rebase",
        OLD_ROUTE: "killswitch_reconcile"}
    assert not set(RETIRED_ROUTE_CODES) & {e.route for e in ENDPOINTS.values()}
    assert not set(RETIRED_ROUTE_CODES.values()) & set(ENDPOINTS)
    assert OpsService._endpoint_code(OLD_ROUTE) == "killswitch_reconcile"
    assert OpsService._endpoint_code("POST /v1/killswitch/reconciles") == "unknown"


def test_nothing_routes_or_authorizes_the_old_reconcile(ops_env):
    from agentic_fx.ops.api_server import ROUTES
    assert not [route for route in ROUTES if "killswitch_reconcile" in route.handler]
    assert not hasattr(ops_env.service(), "reconcile_kill_switch")


def test_an_accepted_only_old_reconcile_request_recovers_as_outcome_unknown(ops_env):
    _marker_state(ops_env)
    audit_id = ops_env.conn.execute(
        "INSERT INTO ops_requests "
        "(request_id,endpoint,authenticated_principal,body_sha256,phase,created_at) "
        "VALUES (?,?,?,?,?,?)",
        ("request-old-reconcile", OLD_ROUTE, "approver", "digest", "accepted",
         datetime(2026, 12, 12, tzinfo=timezone.utc).isoformat())).lastrowid
    ops_env.conn.commit()
    before = _observed(ops_env)
    assert audit_id in ops_env.service().recover_after_journal()
    terminal = ops_env.conn.execute(
        "SELECT * FROM ops_requests WHERE target_ref=?", (f"audit:{audit_id}",)).fetchall()
    assert [(r["phase"], r["result_code"]) for r in terminal] == [
        ("outcome_unknown", "outcome_unknown")]
    event = ops_env.conn.execute(
        "SELECT fields_json FROM ops_events WHERE code='ops_request_terminal' AND ref=?",
        (f"audit:{audit_id}",)).fetchone()
    assert json.loads(event["fields_json"])["endpoint_code"] == "killswitch_reconcile"
    assert _observed(ops_env) == before


@pytest.mark.parametrize("argv", [["killswitch", "reconcile"],
                                  ["killswitch", "reconcile", "confirm"]])
def test_ctl_has_no_reconcile_and_answers_with_usage(argv):
    with pytest.raises(client.ClientError) as caught:
        client.parse(argv)
    assert caught.value.rc == client.RC_USAGE


def test_the_ctl_client_has_no_reconcile_operation():
    assert not hasattr(client.Runner, "_op_killswitch_reconcile")
    assert "killswitch_reconcile" not in client._APPROVER_OPS
    assert "killswitch_reconcile" not in client._CONFIRM_OPS
    assert "killswitch_reconcile" not in client._KILLSWITCH_PREFLIGHT_OPS


# ---- 静的検査: 操作面に旧入口の名前が残らない

_OLD_NAMES = re.compile(
    r"killswitch reconcile|killswitch/reconcile|killswitch_reconcile|"
    r"kill_switch_reconcile|reconcile_kill_switch|_RECONCILE_NOTICE|_RECONCILE_SPLASH")
_SCANNED = [REPO / "src", REPO / "afx-ops" / "afx_ops", REPO / "docs" / "operations"]
_RETIRED_TABLE = re.compile(r"RETIRED_ROUTE_CODES: dict\[str, str\] = \{.*?\n\}\n", re.S)


def _scan() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for root in _SCANNED:
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.suffix not in {".py", ".md"}:
                continue
            text = path.read_text(encoding="utf-8")
            if path == REPO / "src" / "agentic_fx" / "ops" / "service.py":
                assert _RETIRED_TABLE.search(text) is not None
                text = _RETIRED_TABLE.sub("", text)
            hits = sorted(set(_OLD_NAMES.findall(text)))
            if hits:
                found[str(path.relative_to(REPO))] = hits
    return found


def test_the_old_entry_names_appear_nowhere_in_src_afx_ops_or_operations_docs():
    assert _scan() == {}


def test_the_retired_table_is_the_only_place_that_names_the_old_route():
    holders = {str(path.relative_to(REPO))
               for root in _SCANNED[:2] for path in root.rglob("*.py")
               if "killswitch/reconcile" in path.read_text(encoding="utf-8")}
    assert holders == {"src/agentic_fx/ops/service.py"}
