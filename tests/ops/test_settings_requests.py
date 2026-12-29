"""設定の反映の依頼: 作る前の検査・確認の材料・承認の照合・値を出さない所。

進行役は起こさず (`start` を差し替える)、DB・file・API の service は本物を通す。
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_fx.config import load_settings_text
from agentic_fx.core import unit_admission as ua
from agentic_fx.ops import settings_apply as A
from agentic_fx.ops import settings_requests as R
from agentic_fx.ops.contracts import ErrorCode, OpsError
from agentic_fx.setup import settings_exchange as X
from agentic_fx.setup.checks import ModelAvailability
from agentic_fx.setup.running_settings import RunningSettings
from agentic_fx.store import supervise_requests as store

from .conftest import wait_job
from .test_change_requests import BOT, SUP, _Env, env  # noqa: F401

CANARY = "canary-private-comment-5519"
TEXT = ((Path(__file__).parents[1] / "fixtures/settings_examples/v10.yaml").read_text()
        .replace("pairs: [USDJPY]", "pairs: [USDJPY, EURUSD]") + f"\n# {CANARY}\n")
RUNNING = load_settings_text(TEXT)
ALERT = "alert.consecutive_gate_reject"


class Rig:
    def __init__(self, env, tmp_path):  # noqa: F811
        self.env, self.conn = env, env.conn
        self.root = tmp_path / "daemon"
        (self.root / "config").mkdir(parents=True)
        self.path = R.settings_path(self.root)
        self.path.write_text(TEXT)
        self.restart = ua.RestartCheck(None, True)
        self.report = SimpleNamespace(ok=True, fatal=[], messages={})
        self.listed = ModelAvailability("available")
        self.supported, self.improve, self.during = True, (False, False), lambda: None
        self.started, self.checked = [], []
        self.invalid_candidate = False

        def run_check(root, *, unit_env, settings_text, running_bridge_url=None):
            # 検証を通らない候補の検査には、稼働中の宛先を渡さない
            assert unit_env is True and running_bridge_url == (
                None if self.invalid_candidate else RUNNING.datafeed.mt5.bridge_url)
            self.checked.append(settings_text)
            self.during()
            return self.report

        parts = A.Parts(
            try_improve_model=None, try_trade_model=None, request_restart=None,
            improve_wait_sec=1, trade_wait_sec=1, probes=R.Probes(
                check_restart=lambda: self.restart, run_check=run_check,
                availability=lambda settings, backend, model: self.listed,
                version=lambda path: "cli 1.0", exchange_supported=lambda path: self.supported))
        self.apply = A.SettingsApply(
            self.root, RunningSettings(TEXT, RUNNING),
            improve=SimpleNamespace(intake_view=lambda: self.improve), trade=None,
            connect=None, clock=env.env.wall, stop_event=None, parts=parts,
            activity=SimpleNamespace(write=lambda *a: None))
        self.apply.start = self.started.append
        env.service = self.service = env.env.service()
        self.service.attach_settings(self.apply, None)

    def ask(self, changes=None, reason="利用者の依頼"):
        return self.env.create({"kind": "settings_apply", "reason": reason, "changes": changes})

    def result(self, changes=None):
        reply = self.ask(changes)
        if "job_id" not in reply:
            return reply
        job = wait_job(self.service, reply["job_id"])
        assert job["state"] == "done", job
        return job["result"]

    def make(self, changes=None):
        result = self.result({ALERT: 7} if changes is None else changes)
        assert result["created"] is True, result
        return result["request_id"]

    def order(self, pair, status="open"):
        self.conn.execute(
            "INSERT INTO orders (pair,direction,entry_type,horizon,status,created_at,updated_at) "
            "VALUES (?,'long','market','day',?,'t','t')", (pair, status))
        self.conn.commit()

    def edit(self, old, new):
        assert old in TEXT
        self.path.write_text(TEXT.replace(old, new, 1))


@pytest.fixture
def rig(env, tmp_path):  # noqa: F811
    return Rig(env, tmp_path)


def test_a_checked_change_waits_with_its_material(rig):
    request_id = rig.make()
    row = rig.env.row(request_id)
    assert row["state"] == "waiting" and row["body"] == rig.checked[0]
    assert load_settings_text(row["body"]).alert.consecutive_gate_reject == 7
    assert rig.path.read_text() == TEXT, "依頼では file を書かない"
    view = rig.env.view(request_id)
    assert view["target"] == {"mode": "changes", "paths": [ALERT]}
    assert view["changes"] == [{"path": ALERT, "old": "10", "new": "7", "financial": False}]
    assert view["models"] == [] and view["warnings"] == [] and view["unreadable"] == []
    assert view["effects"] == ["restarts_afx", "open_positions=0", "protection_pause_seconds=40"]
    assert view["choices"] == ["approve", "reject"] and view["stage"] is None


def test_file_mode_takes_the_direct_edits_with_financial_first(rig):
    old = f"consecutive_gate_reject: {RUNNING.alert.consecutive_gate_reject}"
    rig.edit(old, "consecutive_gate_reject: 8")
    text = rig.path.read_text()
    key = next(line for line in TEXT.splitlines() if "max_positions" in line)
    rig.path.write_text(text.replace(key, key.split(":")[0] + ": 1", 1))
    view = rig.env.view(rig.result(None)["request_id"])
    assert view["target"]["mode"] == "file"
    assert [c["financial"] for c in view["changes"]] == [True, False]
    assert view["changes"][1]["path"] == ALERT


def test_direct_edits_mixed_into_a_request_are_warned(rig):
    rig.edit("consecutive_gate_reject: 10", "consecutive_gate_reject: 8")
    rig.restart = ua.RestartCheck(None, False)
    view = rig.env.view(rig.make({"notify.trade_events": not RUNNING.notify.trade_events}))
    assert view["warnings"] == ["no_failure_alert", "includes_direct_edits"]


def test_material_names_what_the_restart_does(rig):
    rig.order("USDJPY")
    rig.improve = (True, True)
    view = rig.env.view(rig.make({
        "runner.improve.model": "other-model",
        "schedule.improve_at": "01:23" if RUNNING.schedule.improve == "daily" else "Mon 01:23"}))
    effects = view["effects"]
    assert {"open_positions=1", "waits_for_improve", "ends_improve_repeat_after_run",
            "checks_model_before_apply"} <= set(effects)
    assert any(e.startswith("next_improve_at=") and e.endswith("+00:00") for e in effects)
    coming = datetime.fromisoformat(
        next(e for e in effects if e.startswith("next_improve_at=")).split("=")[1])
    assert coming <= rig.env.wall(), "今の期の分がまだなので、起動の直後に始まる"
    with patch.object(R, "_next_improve", return_value="T"):
        assert "next_improve_at=T" not in rig.service.request_get(
            BOT, view["id"])["effects"], "時刻は設定の値から決まる"
    model, = view["models"]
    assert model["listed_reason"] == ""
    assert (model["role"], model["model"], model["listed"]) == (
        "improve", "other-model", "available")


def refused(rig, changes=None):
    result = rig.result({ALERT: 7} if changes is None else changes)
    assert result["created"] is False and rig.conn.execute(
        "SELECT COUNT(*) FROM supervise_requests").fetchone()[0] == 0
    return result["reason"], result["detail"]


def test_refusals_before_the_check(rig):
    reason, detail = refused(rig, {"risk.max_positions": 9})
    assert reason == "not_allowed" and detail["paths"] == ["risk.max_positions"]
    assert ALERT in detail["allowed"]
    assert refused(rig, {ALERT: 10}) == ("no_changes", {})
    rig.supported = False
    assert refused(rig) == ("exchange_unsupported", {})
    for word in (ua.NOT_UNDER_SYSTEMD, ua.UNIT_NOT_RESTARTING):
        rig.restart = ua.RestartCheck(word, True)
        assert refused(rig) == (word, {})
    assert rig.checked == []


def test_a_check_cut_by_the_limit_is_not_reported_as_its_own_failure(rig, monkeypatch):
    original = R.prepare
    monkeypatch.setattr(R, "prepare", lambda *a, **kw: original(*a, limit_sec=0.2, **kw))
    rig.report = SimpleNamespace(ok=False, fatal=["cli_not_elf"], messages={})
    rig.during = lambda: time.sleep(0.3)
    reason, detail = refused(rig)
    assert reason == "check_failed" and detail["findings"][0]["message"] == R.LIMIT_MESSAGE


def test_failed_check_returns_fixed_messages_only(rig):
    rig.report = SimpleNamespace(ok=False, fatal=["x"], messages={"x": "固定の文"})
    assert refused(rig) == ("check_failed", {"findings": [{"code": "x", "message": "固定の文"}]})


@pytest.mark.parametrize("listed, expected", [
    (ModelAvailability("unavailable", models=tuple(f"m{i}" for i in range(60))),
     "model_not_found"),
    (ModelAvailability("unavailable", reason="external_model"), "external_model"),
])
def test_missing_model_is_refused(rig, listed, expected):
    rig.listed = listed
    reason, detail = refused(rig, {"runner.improve.model": "typo"})
    assert reason == expected
    if reason == "model_not_found":
        assert detail["model"] == "typo" and detail["role"] == "improve"
        assert len(detail["models"]) == 50 and detail["truncated"] is True


def test_file_or_order_changed_during_the_check_is_refused(rig):
    rig.during = lambda: rig.path.write_text(TEXT + "# x\n")
    assert refused(rig) == ("edit_refused", {"code": "file_changed"})


def test_dropping_a_pair_with_an_order_is_refused_even_if_opened_during_the_check(rig):
    rig.edit("pairs: [USDJPY, EURUSD]", "pairs: [USDJPY]")
    rig.during = lambda: rig.order("EURUSD")
    result = rig.result(None)
    assert (result["created"], result["reason"]) == (False, "open_pair_missing")


def test_only_one_request_and_three_applies_in_the_window(rig):
    request_id = rig.make()
    reply = rig.ask({ALERT: 8})
    assert (reply["reason"], reply["request"]["id"]) == ("already_waiting", request_id)
    for _ in range(store.APPLY_LIMIT):
        rig.env.decide(request_id)
        rig.conn.execute("UPDATE supervise_requests SET state='failed', outcome='x', "
                         "stage='handed_off'")
        rig.conn.commit()
        if len(rig.started) < store.APPLY_LIMIT:
            request_id = rig.make()
    assert rig.ask({ALERT: 8})["reason"] == "too_many_applies"


def test_approval_records_draining_and_starts_the_worker(rig):
    request_id = rig.make()
    job = rig.env.decide(request_id)
    assert job["state"] == "done", job
    assert job["result"] == {"outcome": None, "status": "running"}
    row = rig.env.row(request_id)
    assert (row["state"], row["stage"], rig.started) == ("running", "draining", [request_id])
    rig.service._recover_requests_in_lane()
    assert rig.env.row(request_id)["state"] == "running", "残りの回復に取られない"


def test_a_failed_notice_still_starts_the_worker(rig, monkeypatch):
    request_id = rig.make()
    digest = rig.env.view(request_id)["digest"]

    def broken(*_args):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(rig.service, "_emit_request", broken)
    job = rig.env.decide(request_id, digest=digest)
    assert job["result"] == {"outcome": None, "status": "running"}
    assert rig.started == [request_id]


def test_an_approval_committed_with_an_error_does_not_stay_running(rig, monkeypatch):
    """commit が書けた後に誤りを返すと進行役は始まらない。次の定期の処理が終わらせる。"""
    from agentic_fx.ops import service as ops_service

    request_id = rig.make()
    digest = rig.env.view(request_id)["digest"]
    real = store.transaction

    @contextlib.contextmanager
    def transaction(conn):
        with real(conn):
            yield
        if store.get(conn, request_id)["state"] == "running":
            raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(ops_service.supervise_requests, "transaction", transaction)
    assert rig.env.decide(request_id, digest=digest)["state"] != "done"
    assert rig.started == [] and rig.env.row(request_id)["state"] == "running"
    monkeypatch.setattr(ops_service.supervise_requests, "transaction", real)
    rig.service._recover_requests_in_lane()
    row = rig.env.row(request_id)
    assert (row["state"], row["outcome"]) == ("failed", "internal_error")


@pytest.mark.parametrize("what, outcome", [("file", "file_changed"), ("order", "target_changed")])
def test_approval_after_a_change_is_invalidated(rig, what, outcome):
    request_id = rig.make()
    digest = rig.env.view(request_id)["digest"]
    if what == "file":
        rig.path.write_text(TEXT + "# x\n")
    else:
        snapshot = json.loads(rig.env.row(request_id)["snapshot_json"])
        rig.conn.execute("UPDATE supervise_requests SET snapshot_json=?",
                         (json.dumps({**snapshot, "pairs": ["XXXYYY"]}),))
        rig.order(RUNNING.pairs[0])
    rig.env.decide(request_id, digest=digest)
    row = rig.env.row(request_id)
    assert (row["state"], row["outcome"], rig.started) == ("invalidated", outcome, [])


def swap_file(rig, kind):
    """普通の file だったものを、読むと待つか別の実体に効くものに替える。"""
    text = rig.path.read_text()
    rig.path.unlink()
    if kind == "fifo":
        os.mkfifo(rig.path)
    elif kind == "symlink":
        (rig.root / "other").write_text(text)
        rig.path.symlink_to(rig.root / "other")
    else:
        with rig.path.open("w") as out:
            out.write(text)
            out.truncate(2 * 1024 * 1024)


@pytest.mark.parametrize("kind", ["fifo", "large"])
def test_a_file_that_is_no_plain_file_ends_the_approval_at_once(rig, kind):
    request_id = rig.make()
    digest = rig.env.view(request_id)["digest"]
    swap_file(rig, kind)
    rig.env.decide(request_id, digest=digest)
    row = rig.env.row(request_id)
    assert (row["state"], row["outcome"]) == ("invalidated", "file_changed")


@pytest.mark.parametrize("kind", ["fifo", "large"])
def test_a_file_that_is_no_plain_file_makes_no_request(rig, kind):
    swap_file(rig, kind)
    assert refused(rig)[0] == "check_failed"


def test_a_symlinked_file_is_only_refused_when_it_must_be_exchanged(rig):
    swap_file(rig, "symlink")
    probes = rig.apply.parts.probes
    rig.apply.parts = replace(rig.apply.parts, probes=replace(
        probes, exchange_supported=X.check_supported))
    assert refused(rig) == ("exchange_unsupported", {})
    rig.path.write_text(TEXT.replace("consecutive_gate_reject: 10", "consecutive_gate_reject: 8"))
    request_id = rig.result(None)["request_id"]
    assert rig.env.decide(request_id)["state"] == "done"
    assert (rig.env.row(request_id)["state"], rig.started) == ("running", [request_id])
    assert rig.path.is_symlink()


def test_a_url_that_cannot_be_shown_cannot_be_approved(rig):
    def with_url(url):
        return TEXT.replace("  mt5:        {enabled: false",
                            f'  mt5:        {{history_executor_url: "{url}", enabled: false', 1)
    old = with_url("http://history.example/?k=hunter2")
    rig.apply.running = RunningSettings(old, load_settings_text(old))
    rig.path.write_text(with_url("http://history.example:9000/a"))
    view = rig.env.view(rig.result(None)["request_id"])
    assert view["changes"][0]["new"] == '"http://history.example:9000/a"'
    assert view["unreadable"] == ["changes"] and view["choices"] == ["reject"]
    assert "hunter2" not in json.dumps(view)


def can_write_now(rig):
    """ほかの接続が今すぐ書けるか。この process が書込みの transaction を持っていれば書けない。"""
    other = sqlite3.connect(rig.env.env.db_path, timeout=0)
    try:
        other.execute("BEGIN IMMEDIATE")
        other.rollback()
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        other.close()


@pytest.mark.parametrize("decision, state", [("approve", "running"), ("reject", "rejected")])
def test_the_improve_gate_is_never_waited_for_while_writing(rig, decision, state):
    """週次の改善は gate の lock を持ったまま DB に書く。逆の順で待つと、どちらも進まない。"""
    request_id, seen = rig.make(), []

    def intake_view():
        seen.append(can_write_now(rig))
        return False, False
    rig.apply._improve.intake_view = intake_view
    digest = rig.env.view(request_id)["digest"]
    assert seen == [True]
    rig.env.decide(request_id, decision, digest=digest)
    assert rig.env.row(request_id)["state"] == state
    assert seen == [True, True]


def test_other_requests_do_not_look_at_the_improve_gate(rig):
    rig.env.strategy()

    def intake_view():
        raise AssertionError("設定の反映のほかは読まない")
    rig.apply._improve.intake_view = intake_view
    for made, decision in ((rig.env.policy(), "approve"), (rig.env.policy("別の方針"), "reject"),
                           (rig.env.stop(), "approve")):
        request_id = made["request"]["id"]
        assert rig.env.decide(request_id, decision)["state"] == "done"


def test_approval_with_stale_material_is_refused(rig):
    request_id = rig.make()
    digest = rig.env.view(request_id)["digest"]
    rig.improve = (True, False)
    rig.env.decide(request_id, digest=digest)
    assert (rig.env.row(request_id)["state"], rig.started) == ("waiting", [])


def test_bot_cannot_see_values_nor_approve(rig):
    request_id = rig.make()
    view = rig.service.request_get(BOT, request_id)
    assert "changes" not in view and "models" not in view
    assert view["choices"] == ["reject"]
    with pytest.raises(OpsError) as caught:
        rig.env.decide(request_id, principal=BOT, digest=view["digest"])
    assert caught.value.code is ErrorCode.FORBIDDEN


def test_candidate_text_stays_in_its_row(rig, caplog):
    caplog.set_level(logging.DEBUG)
    request_id = rig.make()
    rig.env.decide(request_id)
    assert CANARY in rig.env.row(request_id)["body"]
    shown = [rig.service.request_list(SUP), rig.env.view(request_id)]
    assert CANARY not in json.dumps(shown, ensure_ascii=False) + caplog.text
    listed, = shown[0]["items"]
    assert "changes" not in listed and listed["stage"] == "draining"
    for table, in rig.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        for row in rig.conn.execute(f'SELECT * FROM "{table}"').fetchall():
            held = [k for k in row.keys() if CANARY in str(row[k])]
            assert held == (["body"] if table == "supervise_requests" else []), table


def test_without_the_worker_the_kind_is_refused(env):  # noqa: F811
    reply = env.create({"kind": "settings_apply", "changes": None, "reason": "r"})
    assert (reply["created"], reply["reason"]) == (False, "not_under_systemd")


@pytest.mark.parametrize("changes", [{}, [], {ALERT: None}, {ALERT: [1]}, {ALERT: float("inf")},
                                     {"a" * 201: 1}, {ALERT: "x" * 201}])
def test_malformed_changes(rig, changes):
    with pytest.raises(OpsError) as caught:
        rig.ask(changes)
    assert caught.value.code is ErrorCode.INVALID_ARGUMENT


@pytest.mark.parametrize("value, shown", [("a\u202eb", '"a\\u202eb"'), ("日本", '"日本"'),
                                          (None, "null"), (1.5, "1.5")])
def test_invisible_characters_are_shown_as_codes(value, shown):
    assert R._shown(value) == shown


def test_cli_version_is_one_safe_line(tmp_path):
    cli = tmp_path / "cli"
    cli.write_text("#!/bin/sh\necho 'cli 1.2 (x)'\necho more\n")
    cli.chmod(0o755)
    assert R.cli_version(str(cli)) == "cli 1.2 (x)"
    assert R.cli_version(str(tmp_path / "none")) is None


def test_the_next_improve_is_the_coming_one_once_this_period_ran(rig):
    from datetime import timezone

    from agentic_fx.core.scheduler import latest_scheduled_occurrence, period_key_of

    schedule = {"cadence": "daily", "at": "01:23", "display_timezone": "UTC"}
    now = datetime(2026, 12, 27, 3, tzinfo=timezone.utc)
    latest = latest_scheduled_occurrence(now, **schedule)
    assert R._next_improve(rig.conn, schedule, now) == "2026-12-27T01:23:00+00:00"

    class Ran:
        def execute(self, _sql, args):
            assert args == (period_key_of(latest, cadence="daily"),)
            return SimpleNamespace(fetchone=lambda: (1,))
    assert R._next_improve(Ran(), schedule, now) == "2026-12-28T01:23:00+00:00"


@pytest.mark.parametrize("module", ["agentic_fx.setup.preflight", "agentic_fx.store.setup_record",
                                    "agentic_fx.setup.unit", "agentic_fx.ops_setup.interactive"])
def test_setup_modules_can_be_imported_first(module):
    """setup と ops は互いを読む。どちらから読み始めても動くこと。"""
    import subprocess
    import sys

    done = subprocess.run([sys.executable, "-c", f"import {module}"], capture_output=True,
                          text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def test_a_worker_that_ends_at_once_does_not_change_the_answer(rig):
    def start(request_id):
        store.set_state(rig.conn, request_id, "failed", rig.env.env.wall(),
                        outcome="internal_error")
        rig.conn.commit()
    rig.apply.start = start
    request_id = rig.make()
    job = rig.env.decide(request_id)
    assert (job["state"], job["result"]) == ("done", {"outcome": None, "status": "running"})
    assert rig.env.row(request_id)["state"] == "failed"
    assert rig.env.event_states(request_id) == ["waiting", "running"]


def _holders(rig, canary):
    found = set()
    for table, in rig.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        for row in rig.conn.execute(f'SELECT * FROM "{table}"').fetchall():
            found |= {(table, key) for key in row.keys() if canary in str(row[key])}
    return found


def test_changed_values_stay_in_the_request_row(rig, caplog):
    caplog.set_level(logging.DEBUG)
    request_id = rig.make({"runner.improve.model": "canary-model-8842"})
    assert "canary-model-8842" in json.dumps(rig.env.view(request_id))
    assert "canary-model-8842" not in json.dumps(rig.service.request_get(BOT, request_id))
    rig.env.decide(request_id)
    assert _holders(rig, "canary-model-8842") == {
        ("supervise_requests", "body"), ("supervise_requests", "snapshot_json")}
    log = rig.env.env.activity_path
    assert "canary-model-8842" not in caplog.text + json.dumps(rig.service.request_list(SUP)) + (
        log.read_text() if log.exists() else "")


def test_a_refused_model_name_is_only_in_the_answer(rig, caplog):
    caplog.set_level(logging.DEBUG)
    rig.listed = ModelAvailability("unavailable", models=("known-model",))
    _reason, detail = refused(rig, {"runner.improve.model": "canary-model-8842"})
    assert detail["model"] == "canary-model-8842"
    assert _holders(rig, "canary-model-8842") == set() and "canary-model" not in caplog.text


@pytest.mark.parametrize("extra", ["x: 2026-13-01", "x: !!bool maybe", "x: " + "[" * 3000 + "]" * 3000])
def test_named_changes_to_a_file_the_parser_cannot_finish_are_refused(rig, extra):
    rig.path.write_text(TEXT + f"\n{extra}\n")
    assert refused(rig, {ALERT: 7})[0] == "edit_refused"


@pytest.mark.parametrize("extra", ["x: 2026-13-01", "x: !!bool maybe"])
def test_a_file_the_parser_cannot_finish_is_refused_as_unusable(rig, extra):
    from agentic_fx.setup import preflight

    rig.path.write_text(TEXT + f"\n{extra}\n")
    probes = replace(rig.apply.parts.probes, run_check=preflight.run_check)
    with pytest.raises(R.Refused) as refusal:
        R.prepare(rig.root, rig.apply.running, None, pairs=(), probes=probes)
    assert refusal.value.reason == "check_failed"


@pytest.mark.parametrize("changes, told", [({"alert.consecutive_gate_reject": 7}, True),
                                           (None, False)])
def test_an_unreadable_file_must_be_repaired_before_named_changes(rig, changes, told):
    rig.path.unlink()
    rig.supported = False  # 無い file は交換できない
    if changes is None:
        result = rig.result(None)
        reason, detail = result["reason"], result["detail"]
    else:
        reason, detail = refused(rig, changes)
    assert reason == "check_failed"
    assert ("先に config/settings.yaml を直して" in detail["findings"][0]["message"]) is told


def test_a_day_close_value_the_replay_bar_cannot_split_makes_no_request(rig):
    eur = next(line for line in TEXT.splitlines() if line.startswith("    EURUSD: {"))
    assert 'base_interval: "1m"' in TEXT
    rig.path.write_text(TEXT.replace('base_interval: "1m"', 'base_interval: "15m"', 1)
                        .replace(eur, eur.replace("}", ", day_close_before_min: 20}", 1), 1))
    rig.invalid_candidate = True
    rig.report = SimpleNamespace(ok=False, fatal=["settings_invalid"], messages={})
    result = rig.result(None)             # file を直接直してから反映を頼む経路
    assert (result["created"], result["reason"], result["detail"]) == (
        False, "check_failed",
        {"findings": [{"code": "settings_invalid", "message": "settings_invalid"}]})
    assert rig.conn.execute("SELECT COUNT(*) FROM supervise_requests").fetchone()[0] == 0
    rig.invalid_candidate = False         # 項目の変更を頼む経路は、編集の時点で断る
    assert refused(rig)[0] == "edit_refused"
