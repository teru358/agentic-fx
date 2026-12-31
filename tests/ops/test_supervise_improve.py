"""改善の指示の API: 権限・開始と続きと中止・受理前の検査・読取の中身。

supervisor は本物、loop は DB に実行の行を書く差し替え。"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest

from agentic_fx.ops import client, keys, supervise_view
from agentic_fx.ops.contracts import (PRINCIPAL_SCOPES, ErrorCode, OpsError, Principal, Scope,
                                      validate_principal_scopes)
from agentic_fx.ops.jobs import JobState
from agentic_fx.ops.service import ENDPOINTS
from agentic_fx import improve_notice_codes as codes
from agentic_fx.store import improve_directives as store

from ..core._improve_repeat_helpers import NOW, build
from .conftest import OPERATOR, wait_job

SUP = Principal.SUPERVISOR
CANARY = "".join(["hunter", "2canary", "value"])


class _Env:
    def __init__(self, ops_env, *, script=(), **service):
        ops_env.wall.now = NOW
        self.ops = ops_env
        self.sup, self.loop = build(ops_env.db_path, ops_env.root, script)
        self.comments = []
        original = self.sup.submit_repeat

        def recording(**kwargs):
            holder = kwargs["comment_holder"]
            self.comments.append(holder.get() if holder is not None else None)
            return original(**kwargs)

        self.sup.submit_repeat = recording
        self.service = ops_env.service(improve_supervisor=self.sup, **service)
        self.keys = 0

    def read(self, principal=SUP):
        return self.service.supervise_improve(principal)

    def post(self, body, principal=SUP, key=None):
        self.keys += 1
        return self.service.supervise_improve_write(principal, key or f"k{self.keys}", body)

    def start(self, *, max_runs=3, runs=1, **over):
        body = {"action": "start", "seq": self.read()["seq"], "objective": "出来高の指標を軸に",
                "deadline_at": (self.ops.wall() + timedelta(days=1)).isoformat(),
                "max_runs": max_runs, "runs": runs, **over}
        return self.post(body)

    def settle(self):
        job = self.service._directive_job[0]
        assert job.done.wait(10)
        return job


@pytest.fixture
def env(ops_env):
    return _Env(ops_env)


def test_only_supervisor_and_approver_hold_the_new_scope():
    holders = {p for p, scopes in PRINCIPAL_SCOPES.items() if Scope.SUPERVISE_IMPROVE in scopes}
    assert holders == {Principal.SUPERVISOR, Principal.APPROVER}
    assert Scope.IMPROVE_RUN not in PRINCIPAL_SCOPES[SUP]
    validate_principal_scopes()
    for principal in set(Principal) - holders:
        table = {**PRINCIPAL_SCOPES,
                 principal: PRINCIPAL_SCOPES[principal] | {Scope.SUPERVISE_IMPROVE}}
        with pytest.raises(ValueError):
            validate_principal_scopes(table)
    assert ENDPOINTS["supervise_improve"].scope is Scope.SUPERVISE_READ
    assert ENDPOINTS["supervise_improve_write"].scope is Scope.SUPERVISE_IMPROVE
    assert ENDPOINTS["supervise_improve_write"].idempotent


def test_the_routes_work_over_the_socket_only_for_the_right_keys(api):
    for principal in (SUP, Principal.OPS_WEB):
        keys.enroll(api.key_dir, principal)
    api.server._keyset = keys.load_keyset(api.key_dir)
    path = "/v1/supervise/improve"
    body = {"action": "cancel", "seq": 0}
    headers = {"Idempotency-Key": "c1"}
    for principal in (SUP, Principal.APPROVER):
        got = api.client(principal).get(path)
        assert got.status_code == 200 and got.json()["data"]["directive"] is None
        posted = api.client(principal).post(path, json=body, headers=headers)
        assert posted.status_code == 200, posted.text
        assert posted.json()["data"]["reason"] == "no_active_directive"
    assert api.client(Principal.OPERATOR).get(path).status_code == 200
    assert api.client(Principal.OPERATOR).post(path, json=body, headers=headers).status_code == 403
    assert api.client(Principal.OPS_WEB).get(path).status_code == 403
    for route in ("/v1/policy/1/remove", "/v1/policy/reconcile", "/v1/improve/runs"):
        assert api.client(SUP).post(route, content=b"").status_code == 403


def test_the_operator_cannot_write_a_directive(env):
    with pytest.raises(OpsError) as err:
        env.post({"action": "cancel", "seq": 0}, principal=OPERATOR)
    assert err.value.code is ErrorCode.FORBIDDEN


def test_start_runs_the_missions_and_the_read_reports_them(env):
    reply = env.start(max_runs=2, runs=1)

    assert (reply["applied"], reply["reason"]) == (True, None)
    assert reply["state"]["running"] is True and reply["state"]["requested_runs"] == 1
    job = env.settle()
    assert job.result["runs"] == 1
    state = env.read()
    directive = state["directive"]
    assert (directive["state"], directive["used_runs"], directive["remaining_runs"],
            directive["consecutive_failures"]) == ("active", 1, 1, 0)
    assert (state["running"], state["requested_runs"]) == (False, None)
    assert state["manual_runs_24h"] == 1
    (run,) = state["runs"]
    assert (run["no"], run["state"], run["failure"]) == (1, "completed", None)
    assert run["mission_id"] == job.result["mission_id"]
    assert state["seq"] == 3
    assert env.comments == ["出来高の指標を軸に"]


def test_asking_for_more_runs_than_are_left_stops_at_the_limit(env):
    env.start(max_runs=1, runs=3)
    job = env.settle()
    assert (job.result["runs"], job.result["max_runs"]) == (1, 1)
    assert env.read()["directive"]["end_reason"] == "used_up"


def test_the_same_request_sent_twice_runs_once(env):
    env.start(max_runs=5)
    env.settle()
    body = {"action": "continue", "seq": env.read()["seq"], "runs": 1}

    first = env.post(body, key="same")
    env.settle()
    replay = env.post(body, key="same")
    resent = env.post(body, key="other")

    assert replay == first
    assert (resent["applied"], resent["reason"]) == (False, "seq_mismatch")
    assert env.read()["directive"]["used_runs"] == 2


def test_the_objective_and_note_reach_the_mission_and_survive_a_restart(env, ops_env):
    env.start(max_runs=3)
    env.settle()

    env.post({"action": "continue", "seq": env.read()["seq"], "runs": 1, "note": "短い足で"})
    env.settle()
    # 前の service の後片付けの書込みと重ならないよう、本物の再起動と同じく接続を分ける
    restarted = _Env(ops_env, conn=ops_env.connect())
    restarted.keys = 100
    restarted.post({"action": "continue", "seq": restarted.read()["seq"], "runs": 1})
    restarted.settle()

    assert env.comments[1] == "出来高の指標を軸に / 今回の補足: 短い足で"
    assert restarted.comments == ["出来高の指標を軸に"]
    assert env.loop.comments[1] == env.comments[1]
    for table in ("ops_requests", "improve_directives", "ops_idempotency"):
        assert "短い足で" not in repr([tuple(r) for r in ops_env.conn.execute(
            f"SELECT * FROM {table}")])


def test_the_note_is_not_part_of_what_is_compared_on_resend(env):
    env.start(max_runs=3)
    env.settle()
    body = {"action": "continue", "seq": env.read()["seq"], "runs": 1, "note": "短い足で"}
    first = env.post(body, key="same")
    env.settle()
    assert env.post({**body, "note": "長い足で"}, key="same") == first


def test_a_note_that_does_not_fit_beside_the_objective_is_refused(env):
    env.start(max_runs=3, objective="x " * 495)
    env.settle()
    seq = env.read()["seq"]
    with pytest.raises(OpsError) as err:
        env.post({"action": "continue", "seq": seq, "runs": 1, "note": "y " * 20})
    assert err.value.code is ErrorCode.INVALID_ARGUMENT
    assert env.read()["directive"]["used_runs"] == 1


def test_state_reasons(env):
    def reason(body):
        return env.post(body)["reason"]

    assert reason({"action": "cancel", "seq": 0}) == "no_active_directive"
    assert reason({"action": "continue", "seq": 0, "runs": 1}) == "no_active_directive"
    assert reason({"action": "cancel", "seq": 7}) == "seq_mismatch"
    env.start()
    env.settle()
    assert env.start()["reason"] == "active_directive_exists"
    assert reason({"action": "cancel", "seq": env.read()["seq"]}) is None
    seq = env.read()["seq"]
    assert env.read()["directive"]["end_reason"] == "cancelled"
    assert reason({"action": "cancel", "seq": seq}) == "directive_ended"
    assert reason({"action": "continue", "seq": seq, "runs": 1}) == "directive_ended"


def test_another_improve_job_blocks_start(env):
    release = threading.Event()
    env.sup.submit_manual = lambda **kw: release.wait(10) and 1
    env.service.improve(OPERATOR, "manual")
    try:
        reply = env.start()
    finally:
        release.set()
    assert (reply["applied"], reply["reason"]) == (False, "improve_running")
    assert env.read()["directive"] is None


def test_cancel_stops_the_job_after_the_running_mission(ops_env):
    entered, release = threading.Event(), threading.Event()
    env = _Env(ops_env, script=[{"run": lambda ctx: (entered.set(), release.wait(10))}])
    env.start(max_runs=3, runs=3)
    assert entered.wait(5)

    cancelled = env.post({"action": "cancel", "seq": env.read()["seq"]})
    blocked = env.start()
    job = env.service._directive_job[0]
    assert job.cancel_event.is_set()
    release.set()
    env.settle()

    assert cancelled["applied"] is True
    assert (blocked["applied"], blocked["reason"]) == (False, "improve_running")
    assert job.result["runs"] == 1 and job.state is JobState.DONE
    assert env.read()["runs"][0]["state"] == "completed"
    assert env.start()["applied"] is True
    env.settle()


def test_the_user_can_stop_a_directive_from_the_terminal(ops_env):
    entered, release = threading.Event(), threading.Event()
    env = _Env(ops_env, script=[{"run": lambda ctx: (entered.set(), release.wait(10))}])
    env.start(max_runs=3, runs=3)
    assert entered.wait(5)
    job = env.service._directive_job[0]

    with pytest.raises(OpsError) as err:
        env.service.cancel_job(Principal.OPS_BOT, job.id, asserted_actor="discord:" + "1" * 18)
    assert err.value.code is ErrorCode.NOT_FOUND
    stopped = env.service.cancel_job(OPERATOR, job.id)
    release.set()
    env.settle()

    assert stopped == {"id": job.id, "state": "running", "stop_requested": True}
    assert job.result["runs"] == 1
    assert env.read()["directive"]["end_reason"] == "cancelled"


def test_stopping_an_old_job_does_not_touch_the_next_directive(env, monkeypatch):
    env.start(max_runs=1)
    old = env.settle()
    env.sup._manual_active = True  # 次の指示は順番待ちのままにする
    env.start(max_runs=2)
    new = env.service._directive_job
    try:
        # 照合した直後に、別の指示の job へ替わった場合
        mutate = env.service._mutate

        def switched(*args, **kwargs):
            env.service._directive_job = new
            return mutate(*args, **kwargs)

        monkeypatch.setattr(env.service, "_mutate", switched)
        env.service._directive_job = (old, 1, 1)
        env.service.cancel_job(OPERATOR, old.id)
        assert not new[0].cancel_event.is_set()
        assert env.read()["directive"]["state"] == "active"
    finally:
        env.sup._release_manual()
    env.settle()


def test_status_shows_how_to_stop_a_directive(env):
    env.sup._manual_active = True
    env.start(max_runs=1)
    job = env.service._directive_job[0]
    try:
        text = client.format_status(env.service.status(OPERATOR))
        assert f"afx ctl jobs cancel {job.id}" in text
    finally:
        env.sup._release_manual()
    env.settle()


@pytest.mark.parametrize("text,shown", [
    ("勝敗 W12 L8", "勝敗 W*** L***"), ("損益 JPY12000", "損益 JPY***"),
    ("12W8L", "***W***L"), ("jpy12000", "jpy***"), ("増減 5.5pips", "増減 ***pips"),
    ("us500_lagged_risk_on を 15m と 1h で", "us500_lagged_risk_on を 15m と 1h で"),
    ("US500 と vol_x2", "US500 と vol_x***"),
    ("win12 loss8", "win*** loss***"), ("損益 jpy120", "損益 jpy***"),
])
def test_only_the_reference_series_and_timeframes_keep_their_digits(text, shown):
    assert supervise_view._without_figures(text) == shown


def test_a_recorded_directive_runs_even_if_the_reply_cannot_be_read(env, monkeypatch):
    seq = env.read()["seq"]

    def unreadable(_deadline):
        raise OpsError(ErrorCode.REQUEST_TIMEOUT)

    with monkeypatch.context() as patched:
        patched.setattr(env.service, "_improve_directive_view", unreadable)
        with pytest.raises(OpsError):
            env.post({**_START, "seq": seq})
    env.settle()
    assert [run["state"] for run in env.read()["runs"]] == ["completed"]


def test_a_job_waiting_for_its_turn_is_released_when_the_directive_ends(env, ops_env):
    env.sup._manual_active = True  # ほかの改善が順番を持っている
    env.start(max_runs=2)
    ops_env.wall.advance(days=2)

    assert env.read()["directive"]["end_reason"] == "deadline"
    env.settle()
    assert env.read()["runs"] == []


def test_the_state_says_why_a_call_ended_without_a_run(env, ops_env):
    env.start(max_runs=3)
    env.settle()
    assert env.read()["last_stop_reason"] == "max_runs"
    ops_env.wall.advance(hours=-1)
    assert env.post({"action": "continue", "seq": env.read()["seq"], "runs": 1})["applied"]
    env.settle()
    state = env.read()
    assert (state["last_stop_reason"], len(state["runs"])) == ("clock_rewound", 1)


def test_reading_goes_on_when_the_expiry_cannot_be_written(env, ops_env, monkeypatch):
    env.start(max_runs=3)
    env.settle()
    ops_env.wall.advance(days=2)

    def locked(_conn, _now):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "expire", locked)
    assert env.read()["directive"]["state"] == "active"


def test_a_directive_past_its_deadline_is_ended_by_the_read(env, ops_env):
    env.start(max_runs=3)
    env.settle()
    seq = env.read()["seq"]
    ops_env.wall.advance(days=2)

    state = env.read()

    assert (state["directive"]["state"], state["directive"]["end_reason"]) == ("ended", "deadline")
    assert state["seq"] == seq + 1


_START = {"action": "start", "seq": 0, "objective": "指標", "max_runs": 3, "runs": 1,
          "deadline_at": (NOW + timedelta(days=1)).isoformat()}


@pytest.mark.parametrize("change", [
    {"extra": 1}, {"seq": True}, {"seq": -1}, {"seq": "0"}, {"max_runs": 0}, {"max_runs": 1001},
    {"runs": 1001}, {"runs": None}, {"runs": True}, {"objective": "x" * 1001}, {"objective": " "},
    {"objective": None}, {"deadline_at": "2026-10-26T00:00:00"},
    {"deadline_at": NOW.isoformat()},
    {"deadline_at": (NOW + timedelta(days=7, seconds=1)).isoformat()}, {"deadline_at": 5},
    {"action": "resume"}, {"action": []}, {"note": "開始に補足は無い"},
])
def test_bad_bodies_are_refused_without_a_trace(env, ops_env, change):
    with pytest.raises(OpsError) as err:
        env.post({**_START, **change})
    assert err.value.code is ErrorCode.INVALID_ARGUMENT
    assert ops_env.ops_rows() == []


def test_a_missing_key_and_a_non_object_are_refused(env):
    for body in ({k: v for k, v in _START.items() if k != "objective"}, [], None):
        with pytest.raises(OpsError):
            env.post(body)


def test_the_longest_deadline_is_accepted(env):
    deadline = (NOW + timedelta(days=7)).isoformat()
    assert env.post({**_START, "deadline_at": deadline})["applied"]
    env.settle()


@pytest.mark.parametrize("objective", [
    "USD/JPY の EMA(20) と RSI を 1h と 5m で試す。2026-10-25 まで PF を重視",
    "ＵＳＤＪＰＹの出来高（全角）を軸に、max_drawdown を見る",
    "USDJPY 1h。PF>=1.0、最大DD 5.0% 以下",
])
def test_ordinary_objectives_are_not_taken_for_secrets(env, objective):
    assert env.post({**_START, "objective": objective})["applied"]
    env.settle()


@pytest.mark.parametrize("key,text", [
    ("objective", "api_key=" + CANARY), ("objective", "password: " + CANARY),
    ("objective", "https://example.invalid/" + CANARY),
    ("objective", "sk-" + CANARY + "0123456789"),
    ("note", "token=" + CANARY),
    ("objective", "Basic " + CANARY),
    ("objective", "[redacted] api%5fkey%3D" + CANARY),
])
def test_secret_shaped_text_is_refused_and_recorded_nowhere(env, ops_env, caplog, key, text):
    body = ({**_START, "objective": text} if key == "objective"
            else {"action": "continue", "seq": 0, "runs": 1, "note": text})
    with pytest.raises(OpsError) as err:
        env.post(body)
    assert err.value.code is ErrorCode.INVALID_ARGUMENT
    assert CANARY not in str(err.value) + str(err.value.detail) + caplog.text
    assert ops_env.ops_rows() == []
    conn = sqlite3.connect(ops_env.db_path)
    assert CANARY not in "\n".join(conn.iterdump())
    conn.close()
    if ops_env.activity_path.exists():
        assert CANARY not in ops_env.activity_path.read_text()


def test_the_run_view_has_stages_and_verdicts_but_no_figures(ops_env):
    env = _Env(ops_env, script=[{"notice": codes.NOTICE_OBSERVATION},
                                {"notice": codes.NOTICE_UNPROFITABLE}])
    env.start(max_runs=2, runs=2)
    env.settle()
    conn = ops_env.connect()
    first, second = [r["mission_id"] for r in conn.execute(
        "SELECT mission_id FROM improve_directive_runs ORDER BY no")]
    conn.execute("DROP TRIGGER improve_run_summaries_no_update")
    conn.execute("DROP TRIGGER improve_run_notices_no_update")
    conn.execute("UPDATE improve_run_notices SET observation_text=? WHERE mission_id=?",
                 ("us500 の 1h で次を試す PF 1.23 最大ドローダウン 17.3% Sharpe比 2.34 "
                  "ＰＦ ４.５６ 連敗 9 回 +250pips 3R +12000JPY 12W8L password=" + CANARY, first))
    items = {"tried": {"plugin": "vol_x", "kind": "strategy", "origin": "new", "indicators": []},
             "floor": {"thresholds": {"min_pf": 1.0, "require_positive_avg_r": True,
                                      "require_holdout_evaluable": True,
                                      "max_drawdown": 0.2, "max_trades_per_eval_bar": 0.5},
                       "failed_stage": "holdout", "failed_conditions": ["pf"],
                       "failed_pair_count": 1, "stages": []}}
    conn.execute("UPDATE improve_run_summaries SET state='ok', summary_json=? "
                 "WHERE mission_id=?", (json.dumps(items), second))
    conn.commit()
    conn.close()

    newest, oldest = env.read()["runs"]

    assert newest["candidates"] == [
        {"name": "vol_x", "kind": "strategy", "stage": "holdout", "passed": False}]
    assert oldest["candidates"] == [] and len(oldest["handover"]) == 1
    text = json.dumps(env.read()["runs"], ensure_ascii=False)
    shown = oldest["handover"][0]
    assert "us500 の 1h で次を試す" in shown
    for figure in ("250", "3R", "12000", "12W"):
        assert figure not in shown
    assert "1.23" not in text and CANARY not in text and "min_pf" not in text
    before = json.dumps(env.read(), ensure_ascii=False, sort_keys=True)
    items["floor"]["failed_conditions"] = ["avg_r"]
    items["floor"]["thresholds"]["min_pf"] = 9.87654321
    conn = ops_env.connect()
    conn.execute("UPDATE improve_run_summaries SET summary_json=? WHERE mission_id=?",
                 (json.dumps(items), second))
    conn.commit()
    conn.close()
    assert json.dumps(env.read(), ensure_ascii=False, sort_keys=True) == before


def test_an_unreadable_database_is_reported_as_unknown(env, monkeypatch):
    env.service._db_path = None
    state = env.service._improve_directive_view(env.service._deadline(None))
    assert state["value"] == "不明" and state["fetched_at"]


def _listing_view(listings=None):
    """一覧の取得だけを止めた、本物の設定の view。"""
    from agentic_fx.ops.settings_view import SettingsView

    view = SettingsView.__new__(SettingsView)
    view._lock, view._listings = threading.Lock(), listings or {}
    view.refresh = lambda wait_sec=0: None
    return view


def test_choice_request_validation(env):
    for fields in ({"backend": "codex"}, {"model": "sample"},
                   {"backend": "local", "model": "sample"},
                   {"backend": "codex", "model": "bad model"},
                   {"backend": "codex", "model": "sk-" + "a" * 40}):
        with pytest.raises(OpsError) as err:
            env.start(**fields)
        assert err.value.code is ErrorCode.INVALID_ARGUMENT


def test_choice_requires_settings_view(env):
    with pytest.raises(OpsError) as err:
        env.start(backend="codex", model="sample/model:v1")
    assert err.value.code is ErrorCode.INVALID_STATE


def test_choice_checks_order_and_seq(env, monkeypatch):
    from agentic_fx.ops import service as module
    from agentic_fx.setup import checks

    view = _listing_view()
    env.service._settings_view = view
    env.service._settings = SimpleNamespace(improve=SimpleNamespace(llama_swap_verified=False))
    monkeypatch.setattr(module.improve_choice, "opencode_endpoint_matches", lambda _: False)
    monkeypatch.setattr(module.improve_choice, "market_allows", lambda *a, **k: False)
    assert env.start(backend="opencode", model="opencode/example")["reason"] == "external_model"
    assert env.start(backend="opencode", model="example")["reason"] == "opencode_unverified"
    env.service._settings.improve.llama_swap_verified = True
    assert env.start(backend="opencode", model="example")["reason"] == "opencode_endpoint"
    monkeypatch.setattr(module.improve_choice, "opencode_endpoint_matches", lambda _: True)
    assert env.start(backend="opencode", model="example")["reason"] == "market_open"
    monkeypatch.setattr(module.improve_choice, "market_allows", lambda *a, **k: True)
    env.service._settings_view = _listing_view({"llama_swap": checks.CheckResult(
        "llama_swap", "ok", None, NOW, {"models": ["other"]})})
    assert env.start(backend="opencode", model="example")["reason"] == "model_not_found"
    assert env.start(backend="opencode", model="example", seq=99)["reason"] == "seq_mismatch"
    assert env.read()["directive"] is None


def test_choice_unknown_listing_and_claude_are_accepted(env, monkeypatch):
    view = _listing_view()
    env.service._settings_view = view
    env.service._settings = SimpleNamespace()
    assert env.start(backend="claude", model="vendor/model:v1")["applied"]
    env.settle()
    assert env.read()["directive"]["model"] == "vendor/model:v1"


def test_continue_check_limit(env):
    env.start(max_runs=3)
    env.settle()
    with sqlite3.connect(env.ops.db_path) as conn:
        conn.execute("UPDATE improve_directives SET check_failures=3")
    assert env.post({"action": "continue", "seq": env.read()["seq"], "runs": 1})["reason"] == "check_limit"


@pytest.mark.parametrize("listing", ["missing", "truncated"])
def test_choice_incomplete_listing_passes(env, listing):
    from agentic_fx.setup.checks import CheckResult
    rows = {} if listing == "missing" else {"codex": CheckResult(
        "codex_models", "ok", None, NOW, {"models": [], "truncated": True})}
    env.service._settings_view = _listing_view(rows)
    env.service._settings = SimpleNamespace()
    assert env.start(backend="codex", model="vendor/model:v1")["applied"]
    env.settle()


def test_choice_is_in_audit_digest(env):
    from agentic_fx.ops.audit import _digest
    env.service._settings_view = _listing_view()
    env.service._settings = SimpleNamespace()
    body = {"action": "start", "seq": 0, "objective": "指標の改善",
            "deadline_at": (env.ops.wall() + timedelta(days=1)).isoformat(),
            "max_runs": 2, "runs": 1, "backend": "claude", "model": "vendor/model:v1"}
    assert env.post(body)["applied"]
    env.settle()
    row = env.ops.conn.execute("SELECT body_sha256 FROM ops_requests WHERE phase='accepted' ORDER BY id DESC LIMIT 1").fetchone()
    assert row["body_sha256"] == _digest(body)


def test_the_listing_wait_leaves_time_to_record_the_directive(env):
    view = _listing_view()
    waits = []
    view.refresh = waits.append
    env.service._settings_view = view
    env.service._settings = SimpleNamespace()
    assert env.start(backend="claude", model="sonnet")["applied"]
    env.settle()
    assert 0 < waits[0] <= env.service.limits.request_deadline_seconds / 2


# ------------------------------------------------------------ 回数の上限なし

def _unlimited(env, **over):
    body = {"action": "start", "seq": env.read()["seq"], "objective": "出来高の指標を軸に",
            "deadline_at": (env.ops.wall() + timedelta(days=1)).isoformat(), **over}
    return env.post(body)


def test_a_start_without_counts_runs_until_something_else_stops_it(ops_env):
    env = _Env(ops_env, script=[
        {"calls": 0, "notice": codes.NOTICE_OBSERVATION_NOT_SUBMITTED}] * 5)

    reply = _unlimited(env, idle_limit=5)

    assert (reply["applied"], reply["state"]["requested_runs"]) == (True, None)
    job = env.settle()
    assert (job.result["stop_reason"], job.result["runs"], job.result["max_runs"]) == (
        "idle_runs", 5, None)
    directive = env.read()["directive"]
    assert (directive["end_reason"], directive["max_runs"], directive["remaining_runs"],
            directive["used_runs"]) == ("idle_runs", None, None, 5)


def test_runs_alone_limit_the_call_of_an_unlimited_directive(env):
    _unlimited(env, runs=2)
    assert env.settle().result["runs"] == 2
    env.post({"action": "continue", "seq": env.read()["seq"], "runs": 30})
    assert env.settle().result["runs"] == 30
    assert env.read()["directive"]["used_runs"] == 32


def test_max_runs_alone_runs_the_rest_of_the_directive(env):
    _unlimited(env, max_runs=3)
    job = env.settle()
    assert (job.result["runs"], job.result["max_runs"]) == (3, 3)
    assert env.read()["directive"]["end_reason"] == "used_up"


def test_a_continue_without_runs_takes_what_is_left(env):
    env.start(max_runs=4, runs=1)
    env.settle()
    env.post({"action": "continue", "seq": env.read()["seq"]})
    assert env.settle().result["runs"] == 3


def test_manual_history_does_not_refuse_a_start(env, ops_env):
    from ..core.test_improve_directive_gate import _manual_history
    _manual_history(ops_env.db_path, 30, at=NOW - timedelta(hours=1))
    assert env.start()["applied"] is True
    env.settle()
    state = env.read()
    assert state["manual_runs_24h"] == 31 and "manual_runs_24h_limit" not in state


_IDLE_STEP = {"calls": 0, "notice": codes.NOTICE_OBSERVATION_NOT_SUBMITTED}


def _job_events(ops_env, job_id):
    rows = ops_env.conn.execute(
        "SELECT fields_json FROM ops_events WHERE code='job_state_changed' AND ref=? "
        "ORDER BY id", (f"job:{job_id}",)).fetchall()
    return [json.loads(row[0]) for row in rows]


def _wait_events(ops_env, job_id):
    deadline = time.monotonic() + 10
    while not (rows := _job_events(ops_env, job_id)) and time.monotonic() < deadline:
        time.sleep(0.01)
    return rows


@pytest.mark.parametrize("script, result_code", [([_IDLE_STEP] * 5, "idle_runs"), ([], "ok")])
def test_the_job_event_says_when_a_directive_stopped_for_idle_runs(ops_env, script, result_code):
    env = _Env(ops_env, script=script)
    _unlimited(env, **({"idle_limit": 5} if script else {"runs": 1}))
    job = env.settle()
    assert _wait_events(ops_env, job.id) == [
        {"job_kind": "improve", "state": "done", "result_code": result_code}]
    # 監査の結果は変えない
    assert {row["result_code"] for row in ops_env.ops_rows()} - {None} == {"ok"}


def test_the_job_event_says_when_a_repeat_stopped_for_idle_runs(ops_env):
    env = _Env(ops_env, script=[_IDLE_STEP] * 5)
    reply = env.service.improve(OPERATOR, "r1", duration_sec=600, idle_limit=5)
    assert _wait_events(ops_env, reply["job_id"]) == [
        {"job_kind": "improve", "state": "done", "result_code": "idle_runs"}]


@pytest.mark.parametrize("value", [0, 1001, True, "3", None])
def test_start_rejects_invalid_idle_limit(env, value):
    with pytest.raises(OpsError) as exc:
        env.start(idle_limit=value)
    assert exc.value.code == ErrorCode.INVALID_ARGUMENT


def test_idle_limit_and_the_streak_carry_over_to_the_next_call(ops_env):
    env = _Env(ops_env, script=[_IDLE_STEP] * 3)
    env.start(max_runs=10, runs=2, idle_limit=3)
    env.settle()
    directive = env.read()["directive"]
    assert (directive["state"], directive["idle_limit"], directive["consecutive_idle"]) == (
        "active", 3, 2)
    env.post({"action": "continue", "seq": env.read()["seq"], "runs": 5})
    env.settle()
    directive = env.read()["directive"]
    assert (directive["end_reason"], directive["used_runs"], directive["idle_limit"],
            directive["consecutive_idle"]) == ("idle_runs", 3, 3, 3)


def test_the_answer_holds_only_the_newest_runs(ops_env, monkeypatch):
    monkeypatch.setattr(supervise_view, "_MAX_DIRECTIVE_RUNS", 2)
    env = _Env(ops_env, script=[_IDLE_STEP] * 4)
    env.start(max_runs=4, runs=4)
    env.settle()
    state = env.read()
    assert [run["no"] for run in state["runs"]] == [4, 3]
    assert state["directive"]["used_runs"] == 4


def test_hypothesis_fills_empty_handover_and_is_masked(ops_env):
    env = _Env(ops_env, script=[{"notice": codes.NOTICE_OBSERVATION}])
    env.start(max_runs=1, runs=1)
    env.settle()
    conn = ops_env.connect()
    mission = conn.execute("SELECT mission_id FROM improve_directive_runs").fetchone()[0]
    conn.execute("DROP TRIGGER improve_run_summaries_no_update")
    conn.execute("DROP TRIGGER improve_run_notices_no_update")
    def update_summary(value):
        conn.execute("UPDATE improve_run_summaries SET state='ok', summary_json=? WHERE mission_id=?",
                     (value, mission))
        conn.commit()
    update_summary(json.dumps({"hypothesis": {"idea": "仮説文 50 本平均 PF 1.23 password=" + CANARY + "あ" * 320, "backlog_id": None}}))
    shown = supervise_view._run_outcome(conn, mission)["handover"][0]
    assert shown.startswith("仮説: 仮説文")
    assert "1.23" not in shown and "50" not in shown and CANARY not in shown
    assert len(shown) <= 304
    conn.execute("UPDATE improve_run_notices SET observation_text='申し送り' WHERE mission_id=?", (mission,))
    conn.commit()
    assert supervise_view._run_outcome(conn, mission)["handover"] == ["申し送り"]
    conn.execute("UPDATE improve_run_notices SET observation_text=NULL WHERE mission_id=?", (mission,))
    conn.commit()
    for value in ('{', '{}', json.dumps({"hypothesis": {"idea": "", "backlog_id": None}})):
        update_summary(value)
        assert supervise_view._run_outcome(conn, mission)["handover"] == []
    conn.execute("DROP TRIGGER improve_run_summaries_no_delete")
    conn.execute("DROP TRIGGER improve_run_notices_no_delete")
    update_summary(json.dumps({"hypothesis": {"idea": "残る仮説", "backlog_id": None}}))
    conn.execute("SAVEPOINT missing_summary")
    conn.execute("DELETE FROM improve_run_summaries WHERE mission_id=?", (mission,))
    assert supervise_view._run_outcome(conn, mission)["handover"] == []
    conn.execute("ROLLBACK TO missing_summary")
    conn.execute("RELEASE missing_summary")
    conn.execute("DELETE FROM improve_run_notices WHERE mission_id=?", (mission,))
    assert supervise_view._run_outcome(conn, mission)["handover"] == []
    conn.close()
