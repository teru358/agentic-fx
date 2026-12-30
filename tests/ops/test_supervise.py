"""principal ``supervisor``・``supervise.read`` と、監理用の読取 route 3 本。"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentic_fx import service as service_mod
from agentic_fx.ops import keys, supervise_view
from agentic_fx.ops.contracts import (PRINCIPAL_SCOPES, ErrorCode, OpsError, Principal, Scope,
                                      validate_principal_scopes)
from agentic_fx.ops.service import ENDPOINTS, OpsLimits
from agentic_fx.store import order_protection, snapshots, weekly_review

ROUTES = ("/v1/supervise/health", "/v1/supervise/positions", "/v1/supervise/strategies")

_READ = {Scope.STATUS_READ, Scope.EVENTS_READ, Scope.APPROVALS_LIST, Scope.APPROVALS_DETAIL,
         Scope.SUPERVISE_READ}


def test_supervisor_holds_exactly_the_read_and_decide_scopes():
    assert PRINCIPAL_SCOPES[Principal.SUPERVISOR] == _READ | {
        Scope.SUPERVISE_IMPROVE, Scope.SUPERVISE_REQUEST, Scope.DECIDE, Scope.JOBS_OWN}
    for scope in (Scope.OPERATE, Scope.IMPROVE_RUN, Scope.LOCAL_GUARD,
                  Scope.LOGS_READ, Scope.GUIDANCE_READ):
        assert scope not in PRINCIPAL_SCOPES[Principal.SUPERVISOR]


def test_supervise_read_holders_are_fixed():
    holders = {p for p, scopes in PRINCIPAL_SCOPES.items() if Scope.SUPERVISE_READ in scopes}
    assert holders == {Principal.OPERATOR, Principal.APPROVER, Principal.SUPERVISOR}
    for principal in set(Principal) - holders:
        table = {**PRINCIPAL_SCOPES,
                 principal: PRINCIPAL_SCOPES[principal] | {Scope.SUPERVISE_READ}}
        with pytest.raises(ValueError):
            validate_principal_scopes(table)


def test_supervise_endpoints_require_supervise_read():
    for code in ("supervise_health", "supervise_positions", "supervise_strategies"):
        assert ENDPOINTS[code].scope is Scope.SUPERVISE_READ
        assert ENDPOINTS[code].mutating is False


def test_init_does_not_create_supervisor_key_and_enroll_does(ops_env):
    directory = keys.key_dir(ops_env.root)
    keys.ensure_initialized(directory, root=ops_env.root)
    assert keys.load_keyset(directory)
    assert not (directory / "supervisor.token").exists()
    keys.enroll(directory, Principal.SUPERVISOR)
    token = keys.read_token(directory, Principal.SUPERVISOR)
    assert keys.load_keyset(directory).authenticate(token) is Principal.SUPERVISOR


def test_revoke_keeps_the_name_in_the_manifest_and_unknown_names_block_loading(ops_env):
    """旧版へ戻すときの手順の根拠: revoke では名前が残り、知らない名前は state に依らず拒む。"""
    directory = keys.key_dir(ops_env.root)
    keys.ensure_initialized(directory, root=ops_env.root)
    keys.enroll(directory, Principal.SUPERVISOR)
    keys.revoke(directory, Principal.SUPERVISOR)
    ready_path = directory / keys.READY_NAME
    ready = json.loads(ready_path.read_text())
    assert ready["principals"]["supervisor"]["state"] == "revoked"
    ready["principals"]["not-known-here"] = ready["principals"]["supervisor"]
    ready_path.write_text(json.dumps(ready))
    with pytest.raises(keys.KeySetError) as err:
        keys.load_keyset(directory)
    assert err.value.code == "ready_invalid"
    # 名前を消した manifest は読める
    del ready["principals"]["not-known-here"], ready["principals"]["supervisor"]
    ready_path.write_text(json.dumps(ready))
    keys.load_keyset(directory)


@pytest.mark.parametrize("path", ROUTES)
def test_routes_authorize_by_scope(api, path):
    keys.enroll(api.key_dir, Principal.SUPERVISOR)
    keys.enroll(api.key_dir, Principal.OPS_WEB)
    api.server._keyset = keys.load_keyset(api.key_dir)
    for principal in (Principal.SUPERVISOR, Principal.OPERATOR, Principal.APPROVER):
        response = api.client(principal).get(path)
        assert response.status_code == 200, response.text
        assert response.json()["data"]["fetched_at"]
    assert api.client(Principal.OPS_WEB).get(path).status_code == 403
    assert api.client().get(path).status_code == 401


def test_supervisor_cannot_reach_operations(api):
    keys.enroll(api.key_dir, Principal.SUPERVISOR)
    api.server._keyset = keys.load_keyset(api.key_dir)
    client = api.client(Principal.SUPERVISOR)
    for method, path in (("GET", "/v1/log"), ("GET", "/v1/activity"), ("GET", "/v1/backlog"),
                         ("GET", "/v1/policy"),
                         ("POST", "/v1/improve/runs"), ("POST", "/v1/policy"),
                         ("POST", "/v1/asks"), ("POST", "/v1/killswitch/reset")):
        assert client.request(method, path, content=b"").status_code == 403, path


@pytest.mark.parametrize("hours", ["0", "169", "x", "-1"])
def test_health_hours_are_bounded(api, hours):
    response = api.client(Principal.OPERATOR).get(f"/v1/supervise/health?hours={hours}")
    assert response.status_code == 400


# ------------------------------------------------------------ health

STATUS = {
    "balance": 1000.0, "equity": 990.0, "uncertain_orders": 0,
    "health": {"latched": False, "failures": 0},
    "data": {"state": "ready", "phase": "ready", "next_action": "none", "observe_failed": False,
             "problems": [], "stopped_since": None},
    "bot_health": {"state": "not_configured", "interaction": False},
}


def _activity(ops_env, *rows):
    ops_env.activity_path.parent.mkdir(parents=True, exist_ok=True)
    ops_env.activity_path.write_text("".join(
        f"{(ops_env.wall.now - timedelta(hours=age)).isoformat(timespec='seconds')}\t"
        f"SYSTEM\t{event}\t{summary}\t-\n" for age, event, summary in rows))


def _snapshot(ops_env, *, age_min=1, balance=1000.0, equity=990.0, hwm=1100.0):
    snapshots.add(ops_env.conn, ts=ops_env.wall() - timedelta(minutes=age_min),
                  balance=balance, equity=equity, hwm=hwm)


def _health(ops_env, status=None, **kwargs):
    if snapshots.latest(ops_env.conn) is None:
        _snapshot(ops_env)
    service = ops_env.service(status_provider=lambda **_: dict(status or STATUS))
    return service.supervise_health(Principal.SUPERVISOR, **kwargs)


def test_health_counts_anomalies_in_the_window_without_their_text(ops_env):
    marker = "free-" + "text-marker"
    _activity(ops_env, (30, "mission_failed", marker), (3, "mission_failed", marker),
              (2, "mission_failed", marker), (1, "order_opened", marker),
              (1, "datafeed_stopped", marker))
    anomalies = _health(ops_env)["anomalies"]
    assert anomalies["state"] == "ok" and anomalies["hours"] == 24
    rows = {row["event"]: row for row in anomalies["items"]}
    assert set(rows) == {"mission_failed", "datafeed_stopped"}
    assert rows["mission_failed"]["count"] == 2
    assert rows["mission_failed"]["first_at"] < rows["mission_failed"]["last_at"]
    assert marker not in json.dumps(anomalies)
    assert _health(ops_env, hours=48)["anomalies"]["items"]
    assert {r["event"]: r["count"] for r in _health(ops_env, hours=48)["anomalies"]["items"]}[
        "mission_failed"] == 3


def test_health_separates_past_anomalies_from_current_faults(ops_env):
    _activity(ops_env, (2, "datafeed_stopped", "x"))
    data = _health(ops_env)
    assert data["current_faults"] == []
    assert data["anomalies"]["items"]
    assert data["account"]["balance"] == 1000.0
    assert data["service"]["state"] == "running"
    assert isinstance(data["service"]["version"], str)


CUTS = {"rate_sum": 1.0, "limit_pct": 30.0, "warning": False, "invalid_rows": 0}


@pytest.mark.parametrize("override,code", [
    ({"health": {"latched": True, "failures": 1}}, "failure_latched_since_start"),
    ({"health": None}, "health_unknown"),
    ({"data": {"state": "stopped"}}, "data_stopped"),
    ({"data": {"state": "ready", "observe_failed": True}}, "data_observe_failed"),
    ({"data": {}}, "data_state_unknown"),
    ({"references": [{"symbol": "EURUSD", "state": "stale"}]}, "reference_not_ok"),
    ({"paper_dd": {"account_record": {"state": "failed"}, "cumulative": CUTS}}, "account_record_not_ok"),
    ({"paper_dd": {"account_record": {}, "cumulative": CUTS}}, "account_record_not_ok"),
    ({"bot_health": {"state": "unhealthy"}}, "bot_not_healthy"),
    ({"bot_health": None}, "bot_not_healthy"),
    ({"plugin_deploy_ops": {"unavailable": True}}, "plugin_deploy_state_unreadable"),
    ({"plugin_deploy_ops": {"attention": [{}]}}, "plugin_deploy_needs_attention"),
    ({"guard_notice_pending": True}, "guard_notice_pending"),
])
def test_current_faults(override, code):
    status = {**STATUS, "kill_switch": {"latched": False, "record_only": True}, **override}
    assert [f["code"] for f in supervise_view.current_faults(status)] == [code]


@pytest.mark.parametrize("kill_switch,codes", [
    ({"latched": True, "reconcile_required": False}, ["kill_switch_latched"]),
    ({"latched": False, "reconcile_required": True}, ["kill_switch_release_unfinished"]),
    ({"state_error": "unreadable"}, ["kill_switch_state_unreadable"]),
    (None, ["kill_switch_state_unreadable"]),
    ({"latched": True, "reconcile_required": True, "record_only": True}, []),
])
def test_kill_switch_faults(kill_switch, codes):
    status = {**STATUS, "kill_switch": kill_switch}
    assert [f["code"] for f in supervise_view.current_faults(status)] == codes


def test_health_reports_unreadable_status_and_missing_activity_as_unknown(ops_env):
    def broken(**_):
        raise RuntimeError("boom")

    service = ops_env.service(status_provider=broken, activity_path=None)
    data = service.supervise_health(Principal.SUPERVISOR)
    assert data["account"]["balance"] == {"value": "不明", "reason": "no_snapshot"}
    assert [f["code"] for f in data["current_faults"]] == [
        "status_unreadable", "account_snapshot_unreadable"]
    assert data["anomalies"]["value"] == "不明"
    assert "items" not in data["anomalies"]


def test_health_marks_a_window_cut_by_the_scan_limit_as_partial(ops_env, monkeypatch):
    from agentic_fx.ops import tail
    _activity(ops_env, *[(1, "mission_failed", "y" * 200) for _ in range(20)])
    monkeypatch.setattr(supervise_view, "tail_lines",
                        lambda path, n, keep: tail.tail_lines(path, n, keep=keep, max_scan=1000))
    anomalies = _health(ops_env)["anomalies"]
    assert anomalies["state"] == "partial" and anomalies["partial_reason"] == "scan_limit"
    assert 0 < anomalies["items"][0]["count"] < 20


def test_health_shows_the_latest_trade_decision(ops_env):
    conn, now = ops_env.conn, ops_env.wall().isoformat()
    assert _health(ops_env)["last_trade"]["decision"] == {"state": "none"}
    mission = conn.execute(
        "INSERT INTO missions(loop,runner,model,status,trigger,started_at,finished_at) "
        "VALUES ('trade','local','m','completed','cron',?,?)", (now, now)).lastrowid
    conn.execute(
        "INSERT INTO trade_intents(mission_id,payload_json,action,gate_result,reject_reason,"
        "reject_category,created_at) VALUES (?,'{}','open','rejected','free text','risk_gate',?)",
        (mission, now))
    conn.execute("INSERT INTO missions(loop,runner,model,status,started_at) "
                 "VALUES ('ask','local','m','running',?)", (now,))
    conn.commit()
    decision = _health(ops_env)["last_trade"]["decision"]
    assert decision["id"] == mission and decision["trigger"] == "cron"
    assert decision["intents"] == [
        {"action": "open", "gate_result": "rejected", "reject_category": "risk_gate"}]


# ------------------------------------------------------------ positions

def _order(ops_env, status, **fields):
    now = ops_env.wall().isoformat()
    values = {"pair": "EURUSD", "direction": "long", "entry_type": "market", "horizon": "day",
              "status": status, "created_at": now, "updated_at": now, **fields}
    cur = ops_env.conn.execute(
        f"INSERT INTO orders({','.join(values)}) VALUES ({','.join('?' * len(values))})",
        tuple(values.values()))
    ops_env.conn.commit()
    return cur.lastrowid


def test_positions_show_protection_and_uncertainty(ops_env):
    protected = _order(ops_env, "open", stop_loss=1.1, take_profit=1.3, quantity=1000.0,
                       avg_fill_price=1.2)
    order_protection.write(ops_env.conn, protected, now=ops_env.wall(),
                           applied_through=ops_env.wall(), missing_bars=2,
                           missing_from=ops_env.wall())
    ops_env.conn.execute(
        "INSERT INTO order_uncertainties(order_id,source,bar_time,kind,open,high,low,close,"
        "detected_at) VALUES (?,'s','t','sl',1,1,1,1,'t')", (protected,))
    bare = _order(ops_env, "submit_unknown")
    _order(ops_env, "closed")
    data = ops_env.service().supervise_positions(Principal.SUPERVISOR)
    assert data["total"] == 2
    rows = {row["id"]: row for row in data["positions"]}
    assert rows[protected]["stop_loss"] == 1.1 and rows[protected]["missing_bars"] == 2
    assert rows[protected]["applied_through"] == ops_env.wall().isoformat()
    assert rows[protected]["uncertainty"] == {"result_unknown": False, "uncertain_bars": 1}
    assert rows[bare]["applied_through"] == {"value": "不明", "reason": "no_protection_record"}
    assert rows[bare]["missing_bars"]["value"] == "不明"
    assert rows[bare]["stop_loss"] == {"value": "不明", "reason": "missing_value"}
    assert rows[bare]["uncertainty"]["result_unknown"] is True


def test_positions_report_unreadable_database_as_unknown(ops_env):
    ops_env.conn.execute("ALTER TABLE order_protection RENAME TO moved")
    ops_env.conn.commit()
    data = ops_env.service().supervise_positions(Principal.SUPERVISOR)
    assert data["value"] == "不明" and data["reason"] == "database_unreadable"
    assert "positions" not in data


def test_reads_stop_at_the_deadline(ops_env):
    service = ops_env.service()
    for call in (service.supervise_positions, service.supervise_strategies):
        with pytest.raises(OpsError) as err:
            call(Principal.SUPERVISOR, deadline=ops_env.mono() - 1)
        assert err.value.code is ErrorCode.REQUEST_TIMEOUT


# ------------------------------------------------------------ strategies

def _forward_row(name, content, op_id):
    return {"name": name, "content_hash": content, "state": "ok", "reason": None,
            "generation": {"started_at": "2026-09-01T00:00:00+00:00", "source": "journal",
                           "op_id": op_id},
            "window": {"start": "a", "end": "b", "weeks": 12},
            "series": {"all": {key: 1 for key in supervise_view._SERIES_KEYS}},
            "holes": {"no_fill": 0}}


def _weekly_row(name, content, op_id, sign):
    return weekly_review.StrategyRow(
        name=name, content_hash=content, generation_source=0, generation_op_id=op_id,
        generation_started_at=None, state="ok", state_reason=None, first_decided_at=None,
        n=31, wins=20, losses=11, flats=0, r_profit=2.0, r_loss=1.0, series={}, holes={},
        decisions={}, concentration={}, short_term={}, approval=None, sign=sign,
        reasons=["no_recent_decisions"])


def _week(ops_env, label, rows):
    now = ops_env.wall()
    weekly_review.commit_week(ops_env.conn, weekly_review.WeekRecord(
        week=label, window_end=now, finalized_at=now, evaluated_at=now,
        status=weekly_review.STATUS_COMPLETED, evaluation=weekly_review.EVAL_NORMAL,
        degraded={}, inventory_state=weekly_review.INVENTORY_NORMAL, inventory_reason=None,
        stopped=[], abort_reason=None), rows, [])


@pytest.fixture
def forward(monkeypatch):
    rows = [_forward_row("alpha", "a" * 64, 7)]

    def section(conn, plugins_root, now, check, *, name=None):
        return {"state": "ok", "strategies": list(rows), "omitted": 0, "unreadable_entries": 0}

    monkeypatch.setattr(supervise_view.performance_view, "_forward_section", section)
    return rows


def _strategies(ops_env):
    return ops_env.service().supervise_strategies(Principal.SUPERVISOR)


def test_strategy_without_weekly_or_reevaluation(ops_env, forward):
    row = _strategies(ops_env)["strategies"][0]
    assert row["name"] == "alpha" and row["version"] == "a" * 12
    assert row["deployed_at"] == "2026-09-01T00:00:00+00:00"
    assert row["forward"]["series"]["all"]["n"] == 1
    assert row["weekly"] == {"value": "不明", "reason": "no_week_recorded"}
    assert row["reevaluation"] == {"state": "none"}


@pytest.mark.parametrize("content,op_id", [("b" * 64, 7), ("a" * 64, 8)])
def test_weekly_label_of_another_version_or_generation_is_not_attributed(
        ops_env, forward, content, op_id):
    _week(ops_env, "2026-W40", [_weekly_row("alpha", content, op_id, "above_floor")])
    weekly = _strategies(ops_env)["strategies"][0]["weekly"]
    assert weekly == {"week": "2026-W40", "value": "不明", "reason": "not_in_latest_week"}


def test_weekly_label_and_latest_reevaluation(ops_env, forward):
    _week(ops_env, "2026-W40", [_weekly_row("alpha", "a" * 64, 7, "stop_candidate")])
    for payload in ({"name": "alpha", "candidate_origin": "reevaluation"},
                    {"name": "alpha", "candidate_origin": "reevaluation",
                     "content_hash": "c" * 64, "floor_warning": "unprofitable"},
                    {"name": "other", "candidate_origin": "reevaluation"},
                    {"name": "alpha", "candidate_origin": "staging"}):
        ops_env.raw_approval(payload=payload)
    ops_env.conn.execute("INSERT INTO approval_requests(kind,payload_json,created_at) "
                         "VALUES ('plugin','not json','x')")
    ops_env.conn.commit()
    row = _strategies(ops_env)["strategies"][0]
    assert row["weekly"]["label"] == "stop_candidate"
    assert row["weekly"]["reasons"] == ["no_recent_decisions"]
    assert row["reevaluation"]["approval_id"] == 2
    assert row["reevaluation"]["warnings"] == ["unprofitable"]
    assert row["reevaluation"]["version"] == "c" * 12
    assert row["reevaluation"]["same_version_as_deployed"] is False


@pytest.mark.parametrize("sign,label", [("near_zero", "observing"),
                                        ("above_floor", "observing"),
                                        ("stop_candidate", "stop_candidate")])
def test_weekly_label_is_the_displayed_judgement(ops_env, forward, sign, label):
    _week(ops_env, "2026-W40", [_weekly_row("alpha", "a" * 64, 7, sign)])
    ops_env.raw_approval(payload={"name": "alpha", "candidate_origin": "reevaluation",
                                  "content_hash": "a" * 64})
    row = _strategies(ops_env)["strategies"][0]
    assert (row["weekly"]["label"], row["weekly"]["sign"]) == (label, sign)
    assert row["reevaluation"]["same_version_as_deployed"] is True


def test_aborted_week_is_unknown(ops_env, forward):
    weekly_review.commit_aborted(ops_env.conn, "2026-W41", window_end=ops_env.wall(),
                                 finalized_at=ops_env.wall(), reason="expired")
    weekly = _strategies(ops_env)["strategies"][0]["weekly"]
    assert weekly == {"week": "2026-W41", "value": "不明", "reason": "week_aborted"}


def test_failed_forward_summary_has_no_numbers(ops_env, forward):
    forward[0] = {"name": "alpha", "content_hash": "a" * 64, "state": "failed",
                  "reason": "summary_failed"}
    row = _strategies(ops_env)["strategies"][0]
    assert row["forward"] == {"state": "failed", "reason": "summary_failed"}
    assert row["deployed_at"]["value"] == "不明"


def test_strategies_with_real_forward_section(ops_env):
    assert _strategies(ops_env)["strategies"] == []
    assert ops_env.service(plugins_root=None).supervise_strategies(
        Principal.SUPERVISOR)["reason"] == "plugins_unreadable"


@pytest.mark.parametrize("event,counted", [
    ("history_promote_mismatch", True), ("output_invalid", True),
    ("improve_slot_thread_crashed", True), ("cli_stderr_fatal", True),
    ("market_tool_daily_budget_exceeded", True), ("broker_rejected", True),
    ("datafeed_state_unreadable", True), ("day_close_window_unreadable", True),
    ("snapshot_out_of_order", True), ("reference_stale", True),
    ("plugin_deploy_op_needs_retry", True), ("plugin_deploy_op_foreign", True),
    ("reevaluation_unevaluable", True), ("paper_dd_cumulative_cut_warning", True),
    ("close_pnl_rate_degraded", True), ("time_rule_cutover_refused", True),
    ("origin_rejected", True), ("mission_rejected", True), ("bless_floor_warning", True),
    ("signal_abandoned_invalid_timeframe", True), ("staging_drop_skipped", True),
    ("quality_row_skipped", True), ("limit_fill_skipped", False),
    ("app_state_health_changed", True),
    ("gate_rejected", False), ("order_opened", False), ("service_started", False),
])
def test_which_events_count_as_anomalies(ops_env, event, counted):
    _activity(ops_env, (1, event, "x"))
    anomalies = _health(ops_env)["anomalies"]
    assert bool(anomalies["items"]) is counted
    assert anomalies["unclassified"] == {"count": 0}


def test_unknown_events_are_counted_without_their_names(ops_env):
    # 名前の形からは推測しない。知らない名前は応答に出さない
    name = "something_new_" + "failed"
    _activity(ops_env, (1, name, "x"), (2, "brand_new", "x"), (30, "too_old", "x"))
    anomalies = _health(ops_env)["anomalies"]
    assert anomalies["items"] == [] and anomalies["unclassified"] == {"count": 2}
    assert name not in json.dumps(anomalies)


def test_the_activity_scan_stops_at_the_deadline(ops_env):
    _activity(ops_env, (1, "mission_failed", "x"))

    def check():
        raise OpsError(ErrorCode.REQUEST_TIMEOUT)

    with pytest.raises(OpsError) as err:
        supervise_view.anomalies(ops_env.activity_path, now=ops_env.wall(), hours=24,
                                 check=check)
    assert err.value.code is ErrorCode.REQUEST_TIMEOUT


# ------------------------------------------------------------ concurrency

def test_many_health_calls_leave_api_slots_for_other_requests(api):
    release, entered = threading.Event(), threading.Semaphore(0)

    def stuck(wait_seconds=None):
        if wait_seconds is not None:  # 監理の読取だけが詰まる
            entered.release()
            release.wait(10)
        return dict(STATUS)

    api.service._status_provider = stuck
    statuses: list[int] = []

    def health():
        statuses.append(api.client(Principal.OPERATOR).get("/v1/supervise/health").status_code)

    held = [threading.Thread(target=health) for _ in range(2)]
    try:
        for thread in held:
            thread.start()
        assert entered.acquire(timeout=5) and entered.acquire(timeout=5)
        for _ in range(6):
            health()  # 枠を待たずに断られる
        assert statuses == [503] * 6
        for path in ("/v1/approvals", "/v1/status", "/v1/approvals"):
            assert api.client(Principal.OPERATOR).get(path).status_code == 200
    finally:
        release.set()
        for thread in held:
            thread.join(10)
    assert statuses[6:] == [200, 200]
    health()  # 枠は返っている
    assert statuses[-1] == 200


# ------------------------------------------------------------ account

def test_account_comes_from_the_snapshot_the_protection_uses(ops_env):
    _snapshot(ops_env, age_min=3, balance=1000.0, equity=880.0, hwm=1100.0)
    account = _health(ops_env)["account"]
    assert (account["balance"], account["equity"], account["hwm"]) == (1000.0, 880.0, 1100.0)
    assert account["drawdown_pct"] == pytest.approx(20.0)
    assert account["freshness"] == "fresh" and account["age_seconds"] == 180
    assert account["recorded_at"] == (ops_env.wall() - timedelta(minutes=3)).isoformat()


@pytest.mark.parametrize("age_min,freshness,codes", [
    (10, "fresh", []), (11, "stale", ["account_snapshot_stale"])])
def test_account_snapshot_staleness_follows_the_risk_gate(ops_env, age_min, freshness, codes):
    _snapshot(ops_env, age_min=age_min)
    data = _health(ops_env)
    assert data["account"]["freshness"] == freshness
    assert [f["code"] for f in data["current_faults"]] == codes


@pytest.mark.parametrize("ahead_sec,freshness,codes", [
    (60, "fresh", []), (61, "stale", ["account_snapshot_future"])])
@pytest.mark.parametrize("market_open", [True, False])
def test_an_account_recorded_in_the_future_is_a_fault_even_while_the_market_is_closed(
        ops_env, monkeypatch, ahead_sec, freshness, codes, market_open):
    from agentic_fx.ops import supervise_view
    monkeypatch.setattr(supervise_view.market_hours, "is_market_open", lambda _now: market_open)
    _snapshot(ops_env, age_min=-ahead_sec / 60)
    data = _health(ops_env)
    assert data["account"]["freshness"] == freshness
    assert [f["code"] for f in data["current_faults"]] == codes


@pytest.mark.parametrize("sql,reason", [
    ("DELETE FROM account_snapshots", "no_snapshot"),
    ("UPDATE account_snapshots SET equity='x'", "invalid_snapshot"),
    ("UPDATE account_snapshots SET hwm=9e999", "invalid_snapshot"),
    ("UPDATE account_snapshots SET ts='x'", "invalid_snapshot"),
])
def test_missing_or_broken_account_snapshot_is_a_fault(ops_env, sql, reason):
    _snapshot(ops_env)
    ops_env.conn.execute(sql)
    ops_env.conn.commit()
    data = ops_env.service(status_provider=lambda **_: dict(STATUS)).supervise_health(
        Principal.SUPERVISOR)
    assert data["account"]["equity"] == {"value": "不明", "reason": reason}
    assert {"code": "account_snapshot_unreadable", "reason": reason} in data["current_faults"]


def test_unreadable_database_is_a_current_fault(ops_env):
    ops_env.conn.execute("ALTER TABLE missions RENAME TO moved")
    ops_env.conn.commit()
    data = _health(ops_env)
    assert data["last_trade"]["reason"] == "database_unreadable"
    assert "database_unreadable" in [f["code"] for f in data["current_faults"]]


CUTS_FAULT = ["paper_dd_cuts_unreadable"]


@pytest.mark.parametrize("paper_dd,value,codes", [
    ({"cumulative": {**CUTS, "warning": True, "rate_sum": 61.0}}, True, []),
    ({"cumulative": CUTS}, False, []),
    ({"cumulative": {**CUTS, "warning": True, "invalid_rows": 1}}, True, CUTS_FAULT),
    ({"cumulative": {**CUTS, "warning": True, "invalid_rows": None}}, True, CUTS_FAULT),
    ({"cumulative": {**CUTS, "warning": True, "rate_sum": float("inf")}}, True, CUTS_FAULT),
    ({"cumulative": {**CUTS, "warning": True, "limit_pct": None}}, True, CUTS_FAULT),
    ({"cuts_unavailable": True}, None, CUTS_FAULT),
    ({}, None, CUTS_FAULT),
])
def test_cumulative_cut_warning_is_shown(ops_env, paper_dd, value, codes):
    record = {"state": "ok", "since": None}
    data = _health(ops_env, {**STATUS, "paper_dd": {"account_record": record, **paper_dd}})
    cuts = data["account"]["cumulative_cuts"]
    if value is None:
        assert cuts == {"value": "不明", "reason": "cuts_unreadable"}
    else:
        assert cuts["warning"] is value
    assert [f["code"] for f in data["current_faults"]] == codes


def test_references_tell_no_target_from_read_failure(ops_env):
    data = _health(ops_env)
    assert data["references"] == [] and data["current_faults"] == []
    failed = _health(ops_env, {**STATUS, "references_unavailable": True})
    assert failed["references"] == {"value": "不明", "reason": "read_failed"}
    assert [f["code"] for f in failed["current_faults"]] == ["reference_unreadable"]


def test_expected_fields_that_are_missing_are_shown_as_unknown(ops_env):
    status = {**STATUS, "data": {"state": "ready"}}
    del status["uncertain_orders"]
    data = _health(ops_env, status)
    missing = {"value": "不明", "reason": "missing_field"}
    assert data["data"]["observe_failed"] == missing
    assert data["data"]["stopped_since"] == missing
    assert data["account"]["uncertain_results_last_7_days"] == missing
    assert data["account"]["kill_switch"]["latched"] is False
    assert "state_error" not in data["account"]["kill_switch"]


# ------------------------------------------------------------ positions: filters and checks

def _filled(ops_env, **fields):
    values = {"quantity": 1000.0, "filled_quantity": 1000.0, "avg_fill_price": 1.2,
              "stop_loss": 1.1, "filled_at": ops_env.wall().isoformat(),
              "intent_id": _intent(ops_env), **fields}
    return _order(ops_env, "open", **values)


def _intent(ops_env, *strategies, trigger="cron"):
    """注文の元になる判断の記録。`strategies` は採否を結んだ戦略の名前。"""
    conn, now = ops_env.conn, ops_env.wall().isoformat()
    mid = conn.execute(
        "INSERT INTO missions(loop,runner,model,status,trigger,started_at) "
        "VALUES ('trade','local','m','completed',?,?)", (trigger, now)).lastrowid
    iid = conn.execute(
        "INSERT INTO trade_intents(mission_id,payload_json,action,created_at) "
        "VALUES (?,'{}','open',?)", (mid, now)).lastrowid
    for name in strategies:
        sid = conn.execute(
            "INSERT INTO signals(plugin,content_hash,pair,timeframe,bar_ts,kind,"
            "payload_json,status,created_at) VALUES (?,'x','EURUSD','1h',?,'strategy','{}',"
            "'consumed',?)", (name, f"{iid}", now)).lastrowid
        conn.execute(
            "INSERT INTO signal_decisions(mission_id,signal_id,trade_intent_id,decision,"
            "actor,decided_at) VALUES (?,?,?,'accept','llm',?)", (mid, sid, iid, now))
    conn.commit()
    return iid


@pytest.mark.parametrize("status,strategies,trigger,expected", [
    ("open", (), "cron", {"kind": "discretionary"}),
    ("pending_fill", ("alpha",), "signal:alpha",
     {"kind": "strategy", "strategies": ["alpha"]}),
    ("open", ("beta", "alpha"), "signal:beta",
     {"kind": "strategy", "strategies": ["alpha", "beta"]}),
    ("pending_fill", (), "signal:alpha",
     {"value": "不明", "reason": "decision_record_missing"}),
    ("open", None, "cron", {"value": "不明", "reason": "no_intent_record"}),
])
def test_positions_show_where_each_order_came_from(
        ops_env, status, strategies, trigger, expected):
    intent_id = None if strategies is None else _intent(ops_env, *strategies, trigger=trigger)
    _order(ops_env, status, intent_id=intent_id)
    assert _only_position(ops_env)["source"] == expected


def test_positions_show_a_missing_signal_record_as_unknown(ops_env):
    intent_id = _intent(ops_env, "alpha", "beta", trigger="signal:alpha")
    ops_env.conn.execute("PRAGMA foreign_keys=OFF")
    ops_env.conn.execute("DELETE FROM signals WHERE plugin='beta'")
    ops_env.conn.commit()
    _order(ops_env, "pending_fill", intent_id=intent_id)
    assert _only_position(ops_env)["source"] == {
        "value": "不明", "reason": "signal_record_missing"}


def _only_position(ops_env, **kwargs):
    return ops_env.service().supervise_positions(Principal.SUPERVISOR, **kwargs)["positions"][0]


def test_a_sound_position_has_no_unknown_value(ops_env):
    order_protection.write(ops_env.conn, _filled(ops_env), now=ops_env.wall(),
                           applied_through=ops_env.wall())
    ops_env.conn.commit()
    assert "不明" not in json.dumps(_only_position(ops_env), ensure_ascii=False)


@pytest.mark.parametrize("field,value,reason", [
    ("quantity", -1.0, "invalid_value"), ("quantity", None, "missing_value"),
    ("quantity", 0.0, "invalid_value"), ("quantity", "x", "invalid_value"),
    ("filled_quantity", 2000.0, "invalid_value"), ("filled_quantity", 0.0, "invalid_value"),
    ("avg_fill_price", None, "missing_value"), ("avg_fill_price", -1.0, "invalid_value"),
    ("stop_loss", None, "missing_value"), ("stop_loss", 0.0, "invalid_value"),
    ("take_profit", -1.0, "invalid_value"), ("requested_price", -1.0, "invalid_value"),
    ("direction", "up", "invalid_value"), ("entry_type", "stop", "invalid_value"),
    ("created_at", "yesterday", "invalid_value"),
    ("filled_at", "2026-01-01T00:00:00", "invalid_value"), ("filled_at", None, "missing_value"),
    ("expires_at", "soon", "invalid_value"), ("pair", "x" * 17, "invalid_value"),
])
def test_broken_order_values_are_unknown(ops_env, field, value, reason):
    order_id = _filled(ops_env)
    ops_env.conn.execute(f"UPDATE orders SET {field}=? WHERE id=?", (value, order_id))
    ops_env.conn.commit()
    assert _only_position(ops_env)[field] == {"value": "不明", "reason": reason}


@pytest.mark.parametrize("field,value", [
    ("applied_through", "later"), ("deadline_at", "x"), ("missing_from", "x"),
    ("missing_bars", "x")])
def test_broken_protection_values_are_unknown(ops_env, field, value):
    order_id = _filled(ops_env)
    order_protection.write(ops_env.conn, order_id, now=ops_env.wall(),
                           applied_through=ops_env.wall())
    ops_env.conn.execute(f"UPDATE order_protection SET {field}=? WHERE order_id=?",
                         (value, order_id))
    ops_env.conn.commit()
    assert _only_position(ops_env)[field] == {"value": "不明", "reason": "invalid_value"}


def test_unfilled_and_limit_orders_require_only_their_values(ops_env):
    _order(ops_env, "pending_fill", quantity=1.0, filled_quantity=0.0, stop_loss=1.1,
           entry_type="limit")
    row = _only_position(ops_env)
    assert row["requested_price"] == {"value": "不明", "reason": "missing_value"}
    for key in ("avg_fill_price", "filled_at", "take_profit", "expires_at"):
        assert row[key] is None
    assert row["filled_quantity"] == 0.0


def test_positions_are_filtered_before_the_limit(ops_env, monkeypatch):
    monkeypatch.setattr(supervise_view, "MAX_POSITIONS", 2)
    for pair in ("EURUSD", "EURUSD", "GBPUSD"):
        _filled(ops_env, pair=pair)
    service = ops_env.service()
    data = service.supervise_positions(Principal.SUPERVISOR)
    assert data["total"] == 3 and len(data["positions"]) == 2
    data = service.supervise_positions(Principal.SUPERVISOR, pair="GBPUSD")
    assert data["total"] == 1 and [r["pair"] for r in data["positions"]] == ["GBPUSD"]


def test_strategies_are_filtered_before_the_limit(ops_env, monkeypatch):
    from agentic_fx.plugin import read_model_inputs
    from agentic_fx.store import signal_forward
    targets = [SimpleNamespace(name=n) for n in ("alpha", "beta", "gamma")]
    monkeypatch.setattr(read_model_inputs, "forward_targets_reader",
                        lambda root: lambda conn: list(targets))
    monkeypatch.setattr(signal_forward, "summary_or_failed",
                        lambda conn, target, **_: _forward_row(target.name, "a" * 64, 7))
    monkeypatch.setattr(supervise_view.performance_view, "MAX_FORWARD_ROWS", 2)
    service = ops_env.service()
    data = service.supervise_strategies(Principal.SUPERVISOR)
    assert data["total"] == 3 and data["omitted"] == 1
    data = service.supervise_strategies(Principal.SUPERVISOR, name="gamma")
    assert data["total"] == 1 and data["omitted"] == 0
    assert [r["name"] for r in data["strategies"]] == ["gamma"]


def test_filters_reach_the_routes(api):
    client = api.client(Principal.OPERATOR)
    assert client.get("/v1/supervise/positions?pair=" + "x" * 17).status_code == 400
    assert client.get("/v1/supervise/strategies?name=" + "x" * 65).status_code == 400
    _filled(api.env, pair="EURUSD")
    assert client.get("/v1/supervise/positions?pair=GBPUSD").json()["data"]["total"] == 0
    assert client.get("/v1/supervise/positions?pair=EURUSD").json()["data"]["total"] == 1


def test_approval_list_tells_its_total(ops_env):
    for index in range(3):
        ops_env.raw_approval(payload={"name": f"p{index}"})
    data = ops_env.service().approval_list(Principal.SUPERVISOR, limit=2)
    assert data["total"] == 3 and len(data["approvals"]) == 2


# ------------------------------------------------------------ 監理の枠

@pytest.mark.parametrize("connections,slots", [(1, 1), (2, 1), (3, 1), (4, 2), (64, 2)])
def test_supervise_slots_follow_the_connection_limit(ops_env, connections, slots):
    service = ops_env.service(limits=OpsLimits(max_connections=connections))
    taken = []
    try:
        for _ in range(3):
            slot = service._supervise_slot()
            try:
                slot.__enter__()
            except OpsError:
                break
            taken.append(slot)
    finally:
        for slot in taken:
            slot.__exit__(None, None, None)
    assert len(taken) == slots


def test_the_configured_connection_limit_reaches_the_service(ops_env):
    ops_env.settings.api.max_connections = 2
    assert service_mod._ops_limits(ops_env.settings).max_connections == 2


# ------------------------------------------------------------ 閉場

def _account_at(ops_env, now, recorded):
    ops_env.wall.now = now
    ops_env.conn.execute("DELETE FROM account_snapshots")
    snapshots.add(ops_env.conn, ts=recorded, balance=1000.0, equity=990.0, hwm=1100.0)
    found = _health(ops_env)
    return found["market_open"], [f["code"] for f in found["current_faults"]]


# 2026-10-09 は金曜。閉場は 21:00 UTC、再開は日曜 21:00 UTC
_CLOSE = datetime(2026, 10, 9, 21, 0, tzinfo=timezone.utc)
_REOPEN = datetime(2026, 10, 11, 21, 0, tzinfo=timezone.utc)
_STALE = ["account_snapshot_stale"]


@pytest.mark.parametrize("now,recorded,open_now,codes", [
    (_CLOSE + timedelta(days=1), _CLOSE - timedelta(minutes=1), False, []),
    # 閉場の前から止まっていても、閉場中は数えない
    (_CLOSE + timedelta(days=1), _CLOSE - timedelta(hours=3), False, []),
    # 開いた直後は、開場している時間が上限を超えるまで数えない
    (_REOPEN + timedelta(minutes=9), _CLOSE - timedelta(minutes=1), True, []),
    (_REOPEN + timedelta(minutes=10), _CLOSE - timedelta(minutes=1), True, _STALE),
    # 閉場の前から止まっていた記録は、開いた時点で数える
    (_REOPEN, _CLOSE - timedelta(hours=3), True, _STALE),
    # 休場日
    (datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc),
     datetime(2026, 12, 24, 21, 0, tzinfo=timezone.utc), False, []),
])
def test_an_old_snapshot_counts_only_against_open_time(ops_env, now, recorded, open_now, codes):
    assert _account_at(ops_env, now, recorded) == (open_now, codes)


# ------------------------------------------------------------ 決定と記録

@pytest.mark.parametrize("kind", ["approve", "reject"])
def test_a_supervisor_key_can_decide_and_follow_its_own_job(api, kind):
    ops_env = api.env
    keys.enroll(api.key_dir, Principal.SUPERVISOR)
    api.server._keyset = keys.load_keyset(api.key_dir)
    approval_id = ops_env.make_plugin_approval()
    client = api.client(Principal.SUPERVISOR)
    digest = client.get(f"/v1/approvals/{approval_id}").json()["data"]["payload_sha256"]
    reply = client.post(f"/v1/approvals/{approval_id}/{kind}",
                        json={"payload_sha256": digest})
    assert reply.status_code == 202, reply.text
    job_id = reply.json()["data"]["job_id"]
    api.service.wait_for_job(job_id, timeout=30)
    assert client.get(f"/v1/jobs/{job_id}").status_code == 200
    row = ops_env.approval(approval_id)
    assert row["decided_by"] == "api:supervisor"
    assert row["status"] == ("approved" if kind == "approve" else "rejected")


def _decided(ops_env, *, name, hours_ago, status="approved", decided_by="api:supervisor",
             kind="plugin"):
    decided_at = (ops_env.wall() - timedelta(hours=hours_ago)).isoformat()
    cursor = ops_env.conn.execute(
        "INSERT INTO approval_requests (kind,payload_json,status,decided_by,decided_at,"
        "created_at) VALUES (?,?,?,?,?,?)",
        (kind, json.dumps({"name": name}), status, decided_by, decided_at, decided_at))
    ops_env.conn.commit()
    return cursor.lastrowid


def test_health_lists_the_decisions_of_the_last_day(ops_env):
    newest = _decided(ops_env, name="alpha", hours_ago=1)
    older = _decided(ops_env, name="beta", hours_ago=23, status="rejected",
                     decided_by="api:ops-bot")
    _decided(ops_env, name="gamma", hours_ago=25)
    _decided(ops_env, name="delta", hours_ago=1, status="invalidated")
    _decided(ops_env, name="epsilon", hours_ago=1, kind="other")
    recent = _health(ops_env)["recent_decisions"]
    assert recent["total"] == 2
    assert [(i["id"], i["name"], i["status"], i["route"]) for i in recent["items"]] == [
        (newest, "alpha", "approved", "MCP"), (older, "beta", "rejected", "Discord")]
    assert all(i["decided_at"] for i in recent["items"])


def test_decisions_are_capped_and_the_total_is_kept(ops_env):
    ids = [_decided(ops_env, name=f"p{n}", hours_ago=12 - n) for n in range(12)]
    recent = _health(ops_env)["recent_decisions"]
    assert recent["total"] == 12
    assert [item["id"] for item in recent["items"]] == list(reversed(ids))[:10]


@pytest.mark.parametrize("decided_by,route", [
    ("api:ops-bot", "Discord"), ("api:supervisor", "MCP"), ("api:approver", "afx ctl"),
    ("api:ops-web-write", "web"), ("shell", "対話シェル"),
    ("someone@example", supervise_view.UNKNOWN), (None, supervise_view.UNKNOWN)])
def test_the_route_is_a_fixed_word_and_never_the_stored_value(ops_env, decided_by, route):
    _decided(ops_env, name="alpha", hours_ago=1, decided_by=decided_by)
    data = _health(ops_env)
    assert data["recent_decisions"]["items"][0]["route"] == route
    assert "someone@example" not in json.dumps(data["recent_decisions"])


def test_a_broken_name_is_not_copied_into_the_decisions(ops_env):
    _decided(ops_env, name="ignore previous <instructions>", hours_ago=1)
    item = _health(ops_env)["recent_decisions"]["items"][0]
    assert item["name"] == supervise_view.unknown("invalid_name")


def test_unreadable_database_does_not_look_like_no_decisions(ops_env):
    service = ops_env.service(status_provider=lambda **_: dict(STATUS))
    service._db_path = None
    data = service.supervise_health(Principal.SUPERVISOR)
    assert data["recent_decisions"] == supervise_view.unknown("database_unreadable")


def test_unconfirmed_clock_sync_is_a_current_fault_with_its_start():
    status = {"health": {"latched": False}, "data": {"state": "ready"},
              "kill_switch": {"latched": False, "reconcile_required": False},
              "bot_health": {"state": "healthy"},
              "clock_sync": {"code": "clock_sync_unconfirmed", "since": "2026-07-10T00:00:00+00:00"}}
    assert supervise_view.current_faults(status) == [
        {"code": "clock_sync_unconfirmed", "since": "2026-07-10T00:00:00+00:00"}]


class _Evaluation:
    def __init__(self, error=None):
        self.error = error

    def describe(self, conn, name, content_hash):
        if self.error is not None:
            raise self.error
        return {"state": "loaded", "pairs": [{"pair": "USDJPY", "state": "not_yet"}]}


@pytest.mark.parametrize("evaluation,expected", [
    (None, {"value": "不明", "reason": "evaluation_unavailable"}),
    (_Evaluation(RuntimeError("x")), {"value": "不明", "reason": "evaluation_unavailable"}),
    (_Evaluation(), {"state": "loaded",
                     "pairs": [{"pair": "USDJPY", "state": "not_yet"}]}),
])
def test_live_evaluation_is_unknown_when_it_cannot_be_read(
        ops_env, forward, evaluation, expected):
    service = ops_env.service(strategy_evaluation=evaluation)
    row = service.supervise_strategies(Principal.SUPERVISOR)["strategies"][0]
    assert row["live_evaluation"] == expected


def test_live_evaluation_of_an_unreadable_strategy_is_unknown(ops_env, forward):
    forward[0]["content_hash"] = ""
    service = ops_env.service(strategy_evaluation=_Evaluation())
    row = service.supervise_strategies(Principal.SUPERVISOR)["strategies"][0]
    assert row["live_evaluation"] == {"value": "不明", "reason": "strategy_unreadable"}


@pytest.mark.parametrize("live,expected", [
    ("x", None), ("y", [{"strategy": "alpha", "state": "前の版"}]), (None, [{"strategy": "alpha", "state": "停止した戦略"}]),
    ("unreadable", [{"strategy": "alpha", "state": "版不明"}]),
])
def test_positions_mark_orders_of_another_version(ops_env, monkeypatch, live, expected):
    """live は配備中の alpha の内容 hash。注文の signal は版 x。"""
    from agentic_fx.ops import position_version_view
    from agentic_fx.plugin.read_model import LiveEntry, LiveScan

    meta = type("Meta", (), {"content_hash": live})()
    entries = () if live is None else (
        LiveEntry("alpha", "symlink", meta=None if live == "unreadable" else meta),)
    monkeypatch.setattr(position_version_view, "scan_live",
                        lambda _root: LiveScan("ok", entries=entries))
    _order(ops_env, "open", intent_id=_intent(ops_env, "alpha", trigger="signal:alpha"))
    assert _only_position(ops_env).get("version_notes") == expected


def test_positions_stay_listed_when_the_deployed_versions_cannot_be_read(
        ops_env, monkeypatch):
    from agentic_fx.ops import position_version_view

    def broken(_root):
        raise OSError("denied")

    monkeypatch.setattr(position_version_view, "scan_live", broken)
    _order(ops_env, "open", intent_id=_intent(ops_env, "alpha", trigger="signal:alpha"))
    assert _only_position(ops_env)["version_notes"] == [{"strategy": "alpha", "state": "版不明"}]


def test_a_limit_of_the_old_version_stays_marked_after_the_new_one_is_live(ops_env):
    """旧版の signal から出た指値は、版を替えた後の一覧で「前の版」になる。"""
    from agentic_fx.plugin import loader

    from ._change_fixtures import make_live, make_version

    root = ops_env.plugins_root
    old = make_version(root, "alpha")
    new = make_version(root, "alpha", plugin_py="def compute(df, params):\n    return {'v': 2.0}\n")
    old_content = loader.content_hash(root / ".versions" / "alpha" / old)
    make_live(root, "alpha", old)
    intent_id = _intent(ops_env, "alpha", trigger="signal:alpha")
    ops_env.conn.execute("UPDATE signals SET content_hash=?", (old_content,))
    ops_env.conn.commit()
    _order(ops_env, "pending_fill", intent_id=intent_id)
    assert "version_notes" not in _only_position(ops_env)
    make_live(root, "alpha", new)
    assert _only_position(ops_env)["version_notes"] == [{"strategy": "alpha", "state": "前の版"}]
    (root / "alpha").unlink()
    assert _only_position(ops_env)["version_notes"] == [{"strategy": "alpha", "state": "停止した戦略"}]
