"""設定の反映を、道具から本物の運用 API・job・検査・進行役まで通す。

差し替えるのは、受付・モデルの確認・再起動と、検査が外へ出る先だけ。
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from agentic_fx.config import load_settings_text
from agentic_fx.core import unit_admission as ua
from agentic_fx.ops import mcp_requests, mcp_server
from agentic_fx.ops import settings_apply as A
from agentic_fx.ops import settings_requests as R
from agentic_fx.setup.running_settings import RunningSettings
from agentic_fx.setup.settings_change import MCP_FIELDS
from agentic_fx.store import supervise_requests as store

from .test_mcp_requests_live_api import _confirm, live  # noqa: F401
from .test_mcp_server import _call
from .test_settings_apply_steps import Intake
from .test_settings_real_parts import parts, script, server  # noqa: F401

ALERT = "alert.consecutive_gate_reject"
CHANGES = {ALERT: 7, "runner.improve.model": "listed"}


class Tools:
    def __init__(self, live, ops_env, tmp_path, parts):  # noqa: F811
        self.root, self.conn, self.parts = ops_env.root, ops_env.conn, parts
        self.service = live.service
        self.daemon = tmp_path / "daemon"
        (self.daemon / "config").mkdir(parents=True)
        self.path = R.settings_path(self.daemon)
        self.path.write_text(parts.text)
        self.restarted = threading.Event()
        self.trials = []
        self.apply = A.SettingsApply(
            self.daemon, RunningSettings(parts.text, parts.settings), improve=Intake(),
            trade=Intake(), connect=ops_env.connect, clock=ops_env.wall,
            stop_event=self.service.stop_event, parts=A.Parts(
                try_improve_model=lambda settings, _stop: not self.trials.append(
                    settings.runner.improve.model),
                try_trade_model=None, request_restart=self.restarted.set,
                improve_wait_sec=5, trade_wait_sec=5),
            activity=SimpleNamespace(write=lambda *a: None))
        self.service.attach_settings(self.apply, None)

    def ask(self, **changes):
        given = {"changes": changes["changes"]} if "changes" in changes else {}
        return _call(self.root, "afx_request", {
            "action": "create", "kind": "settings_apply", "reason": "利用者の依頼", **given})

    def rows(self):
        return self.conn.execute("SELECT COUNT(*) FROM supervise_requests").fetchone()[0]


@pytest.fixture
def tools(live, ops_env, tmp_path, parts, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mcp_server, "SETTINGS_POLL_SECONDS", 0.02)
    made = Tools(live, ops_env, tmp_path, parts)
    yield made
    made.apply.join(10)


def test_a_change_goes_from_the_tool_to_the_restart(tools):
    made = tools.ask(changes=CHANGES)
    assert made["applied"] is True and "afx_confirm" in made["message"], made
    assert made["request"]["kind"] == "settings_apply"
    label = made["request"]["id"]
    row, = _call(tools.root, "afx_request", {"action": "list"})["requests"]
    assert (row["id"], row["state"]) == (label, "waiting")
    assert tools.path.read_text() == tools.parts.text, "依頼では何も変えない"

    shown, result = _confirm(tools.root, label, mcp_requests.APPROVE_REQUEST)
    assert f"{ALERT}: 10 → 7" in shown and "listed" in shown, shown
    assert result["sent"] is True, result
    assert tools.restarted.wait(10), "進行役が最後まで進む"
    assert tools.trials == ["listed"]
    written = load_settings_text(tools.path.read_text())
    assert (written.alert.consecutive_gate_reject, written.runner.improve.model) == (7, "listed")
    tools.apply.join(10)
    row = store.get(tools.conn, int(label[1:]))
    assert (row["state"], row["stage"], row["decided_via"]) == ("running", "handed_off", "mcp")


def test_the_answer_arrives_before_an_immediate_restart(tools, live):  # noqa: F811
    """待つものが無い反映は、承認の答えを読む側より先に API を閉じうる。"""
    def restart():
        live.server.stop(5.0)
        tools.restarted.set()

    object.__setattr__(tools.apply.parts, "request_restart", restart)
    label = tools.ask(changes={ALERT: 7})["request"]["id"]
    _shown, result = _confirm(tools.root, label, mcp_requests.APPROVE_REQUEST)
    assert (result["sent"], result["message"]) == (True, mcp_requests.ACCEPTED_APPLY)
    assert tools.restarted.wait(10)


@pytest.mark.parametrize("broken", ["api:\n  socket_path: {sock}\nrisk:\n  rr_min: .inf\n",
                                    "api:\n  socket_path: {sock}\n  socket_path: {sock}\n"])
def test_an_unreadable_direct_edit_is_told_with_its_reason(tools, live, broken):  # noqa: F811
    text = broken.format(sock=live.server.socket_path.relative_to(tools.root))
    config = tools.root / "config" / "settings.yaml"
    config.parent.mkdir(exist_ok=True)
    config.write_text(text)
    tools.path.write_text(text)
    out = tools.ask()
    assert (out["applied"], out["reason"]) == (False, "check_failed"), out
    assert out["detail"]["findings"], out
    assert _call(tools.root, "afx_health").get("reason") != "daemon_unreachable"
    assert tools.rows() == 0


def test_direct_edits_are_requested_without_changes(tools):
    tools.path.write_text(tools.parts.text.replace(
        "consecutive_gate_reject: 10", "consecutive_gate_reject: 8"))
    made = tools.ask()
    assert made["applied"] is True, made
    shown, _result = _confirm(tools.root, made["request"]["id"], "却下する")
    assert f"{ALERT}: 10 → 8" in shown, shown


def test_refusals_by_the_check_reach_the_tool(tools):
    out = tools.ask(changes={"runner.improve.model": "gone"})
    assert (out["applied"], out["reason"]) == (False, "model_not_found"), out
    assert out["detail"]["models"] == tools.parts.server.models
    out = tools.ask(changes={"runner.improve.backend": "codex",
                             "runner.improve.model": "codex-model"})
    assert (out["reason"], [f["code"] for f in out["detail"]["findings"]]) == (
        "check_failed", ["cli_not_elf"])
    assert out["detail"]["findings"][0]["message"]
    out = tools.ask(changes={"risk.max_positions": 9})
    assert (out["reason"], out["detail"]["paths"]) == ("not_allowed", ["risk.max_positions"])
    assert out["detail"]["allowed"] == sorted(MCP_FIELDS)
    out = tools.ask()
    assert out["reason"] == "no_changes" and "detail" not in out
    assert tools.rows() == 0


def test_not_under_systemd_reaches_the_tool_from_both_places(tools):
    script(tools.parts.systemctl, "print('MainPID=1\\nRestart=always')")
    out = tools.ask(changes=CHANGES)
    assert (out["applied"], out["reason"]) == (False, ua.NOT_UNDER_SYSTEMD), "検査が断る"
    tools.service._settings_apply = None
    out = tools.ask(changes=CHANGES)
    assert (out["applied"], out["reason"]) == (False, ua.NOT_UNDER_SYSTEMD), "受付が断る"
    assert out["next"] and "request" not in out


def test_an_existing_request_is_named(tools):
    first = tools.ask(changes=CHANGES)["request"]["id"]
    out = tools.ask(changes={ALERT: 6})
    assert (out["applied"], out["reason"]) == (False, "already_waiting")
    assert (out["request"]["id"], out["request"]["state"]) == (first, "waiting")
    assert out["untrusted_text"]["reasons"] == [{"id": first, "reason": "利用者の依頼"}]
    assert tools.rows() == 1


def test_a_check_longer_than_the_wait_is_still_checking(tools, monkeypatch):
    release, prepare = threading.Event(), R.prepare

    def slow(*args, **kwargs):
        assert release.wait(20)
        return prepare(*args, **kwargs)
    monkeypatch.setattr(R, "prepare", slow)
    monkeypatch.setattr(mcp_server, "SETTINGS_WAIT_SECONDS", 0.1)
    try:
        out = tools.ask(changes=CHANGES)
        assert out["applied"] is None and out["message"] == mcp_server.SETTINGS_STILL_CHECKING
        assert tools.ask(changes=CHANGES)["reason"] == "busy"
    finally:
        release.set()
    deadline = time.monotonic() + 20
    while tools.rows() == 0:
        assert time.monotonic() < deadline
        time.sleep(0.02)


def test_a_check_that_broke_is_unknown(tools, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("canary-message")
    monkeypatch.setattr(R, "prepare", broken)
    out = tools.ask(changes=CHANGES)
    assert out["applied"] is None and out["message"] == mcp_server.SETTINGS_UNKNOWN
    assert "canary" not in str(out)


def test_the_wait_is_longer_than_the_check():
    assert mcp_server.SETTINGS_WAIT_SECONDS > R.PREPARE_LIMIT_SEC
