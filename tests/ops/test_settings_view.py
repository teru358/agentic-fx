"""健康状態と設定の応答に出す、未反映の印・使えるモデル・起動の後の確認。"""
from __future__ import annotations

import os
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agentic_fx.config import load_settings_text
from agentic_fx.ops.settings_view import SettingsView
from agentic_fx.setup import last_good, settings_change
from agentic_fx.setup.checks import CheckResult
from agentic_fx.setup.running_settings import RunningSettings
from agentic_fx.setup.settings_exchange import digest
from agentic_fx.store import db

from .test_change_requests import SUP

TEXT = (Path(__file__).parents[1] / "fixtures/settings_examples/v11.yaml").read_text()
NOW = datetime(2026, 12, 27, tzinfo=timezone.utc)


def listing(models, truncated=False):
    return CheckResult(kind="codex_models", result="ok", reason_code=None, at=NOW,
                       params={"models": models, "truncated": truncated})


class Rig:
    def __init__(self, tmp_path):
        self.root = tmp_path / "daemon"
        (self.root / "config").mkdir(parents=True)
        (self.root / "config/settings.yaml").write_text(TEXT)
        conn = self.connect()
        db.init_db(conn)
        conn.close()
        self.models, self.version, self.fetched, self.now = ["m1"], "cli 1", [], 0.0

    def connect(self):
        return db.connect(self.root / "a.db")

    def fetch(self, _settings, catalogue):
        self.fetched.append(catalogue)
        if self.models is None:
            raise ConnectionError("x")
        return listing(self.models) if catalogue == "codex" else CheckResult(
            kind="llama_swap", result="ok", reason_code=None, at=NOW,
            params={"models": ["l1"]})

    def view(self, backend="codex", model="m1", **kw):
        settings = load_settings_text(TEXT)
        choice = lambda b, m: settings.runner.trade.model_copy(  # noqa: E731
            update={"backend": b, "model": m})
        settings = settings.model_copy(update={"runner": settings.runner.model_copy(update={
            "trade": choice("claude", "c"), "improve": choice(backend, model)})})
        return SettingsView(self.root, RunningSettings(TEXT, settings), connect=self.connect,
                            clock=lambda: NOW, fetch=kw.get("fetch", self.fetch),
                            version=lambda _bin: self.version, monotonic=lambda: self.now)


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def start(rig, **kw):
    view = rig.view(**kw)
    view.check_after_start()
    return view.faults()


MISSING = [{"code": "model_unavailable", "role": "improve", "backend": "codex", "model": "m1"}]


def test_models_are_checked_again_only_when_the_cli_changed(rig):
    assert start(rig) == [] and rig.fetched == ["codex"]
    assert start(rig) == [] and rig.fetched == ["codex"], "版が同じなら取り直さない"
    rig.version, rig.models = "cli 2", ["m2"]
    assert start(rig) == MISSING
    assert start(rig) == MISSING, "無い間は、次の起動でも知らせる"
    rig.models = ["m1"]
    assert start(rig) == []
    assert len(rig.fetched) == 4


def test_unreadable_list_is_not_a_missing_model(rig):
    rig.models = None
    assert start(rig) == []
    rig.models = ["m2"]
    assert start(rig) == MISSING, "取れなかった版を確かめ済みにしない"


def test_file_that_differs_from_the_running_settings(rig):
    path = rig.root / "config/settings.yaml"
    view = rig.view()
    assert view.faults() == []
    path.write_text(TEXT + "\n")
    assert view.faults() == [{"code": "settings_not_applied"}]
    assert view.config()["applied"] is False
    path.unlink()
    assert view.faults() == [{"code": "settings_not_applied"}]


def test_a_linked_file_with_the_running_settings_is_applied(rig):
    path = rig.root / "config/settings.yaml"
    path.rename(rig.root / "real.yaml")
    path.symlink_to(rig.root / "real.yaml")
    assert rig.view().faults() == [] and rig.view().config()["applied"] is True


def test_a_file_that_is_no_plain_file_is_not_applied_and_does_not_block(rig):
    view = rig.view()
    path = rig.root / "config/settings.yaml"
    path.unlink()
    os.mkfifo(path)
    assert view.faults() == [{"code": "settings_not_applied"}]
    assert view.config()["applied"] is False


def test_config_shows_listings_and_allowed_values(rig):
    rig.models = [f"m{i}" for i in range(60)]
    view = rig.view(model="m1")
    view.refresh()
    shown = view.config()
    assert set(shown["values"]) == settings_change.MCP_FIELDS
    assert shown["values"]["runner.improve.model"] == "m1"
    models = shown["models"]
    assert models["local"] == models["opencode"] == {
        "status": "listed", "models": ["l1"], "truncated": False}
    assert (models["codex"]["status"], len(models["codex"]["models"]),
            models["codex"]["truncated"]) == ("listed", 50, True)
    assert models["claude"] == {"status": "not_listed", "models": [], "truncated": False}


def test_listing_is_reused_until_old_and_failure_is_shown(rig):
    view = rig.view()
    view.refresh()
    view.refresh()
    assert rig.fetched == ["llama_swap", "codex"]
    rig.now = 301.0
    view.refresh()
    assert len(rig.fetched) == 4
    broken = rig.view(fetch=lambda *_a: 1 / 0)
    broken.refresh()
    assert broken.config()["models"]["codex"] == {
        "status": "unavailable", "models": [], "truncated": False}


def test_health_does_not_wait_and_config_waits_at_most_its_limit(rig):
    release = threading.Event()

    def slow(settings, catalogue):
        release.wait(30)
        return rig.fetch(settings, catalogue)
    view = rig.view(fetch=slow)
    try:
        view.refresh(wait_sec=0.0)
        assert view.config()["models"]["codex"]["status"] == "unavailable"
        assert view.faults() == []
    finally:
        release.set()
        view._refreshing.join(10)


def test_health_and_config_answers_carry_the_view(ops_env, rig):
    class Apply:
        def flush(self, conn):
            return []

        def join(self, timeout):
            pass
    service = ops_env.service()
    assert "settings" not in service.supervise_config(SUP)
    (rig.root / "config/settings.yaml").write_text(TEXT + "\n")
    service.attach_settings(Apply(), rig.view())
    assert {"code": "settings_not_applied"} in service.supervise_health(SUP)["current_faults"]
    assert service.supervise_config(SUP)["settings"]["applied"] is False


def test_a_partial_list_neither_clears_the_fault_nor_counts_as_checked(rig):
    partial = lambda *_a: listing(["m2"], truncated=True)  # noqa: E731
    assert start(rig, fetch=partial) == []
    rig.models = ["m2"]
    view = rig.view()
    view.check_after_start()
    assert view.faults() == MISSING, "途中までの一覧で確かめ済みにしない"
    view._fetch = partial
    view.refresh()
    assert view.faults() == MISSING


def test_config_waits_for_the_listing_without_holding_a_slot(ops_env, rig):
    service, held = ops_env.service(), []
    view = rig.view()

    def refresh(_wait):
        held.append(service._supervise_slots._value)
    view.refresh = refresh
    before = service._supervise_slots._value
    service._settings_view = view
    service.supervise_config(SUP)
    service._settings_view = None
    assert held == [before]


@pytest.mark.parametrize("failed", ["broken: [\n", None])
def test_a_start_on_the_last_good_settings_is_a_fault_until_the_file_matches(rig, failed):
    path = rig.root / "config/settings.yaml"
    path.unlink() if failed is None else path.write_text(failed)
    view = rig.view()
    view._running = RunningSettings(TEXT, view._running.settings, last_good.Fallback(
        None if failed is None else digest(failed),
        (last_good.Reason("settings_schema_old"),), NOW))
    assert view.faults() == [{
        "code": "settings_fallback", "new_trades_stopped": True, "recorded_at": NOW.isoformat(),
        "reason": "設定の版が古いです。afx init で移行してください"}]
    path.write_text("# 直した\n" + TEXT)
    assert view.faults() == [{"code": "settings_not_applied", "new_trades_stopped": True}]
    path.write_text(TEXT)
    assert view.faults() == []


def test_the_tool_shows_the_reason_of_the_fallback_as_it_is():
    from agentic_fx.ops import mcp_server
    reason = "settings を読めません: runner.improve.model, risk.pair_rules.USDJPY.assumed_spread_pips"
    fault = {"code": "settings_fallback", "reason": reason, "new_trades_stopped": True}
    assert mcp_server.health_view({"current_faults": [fault]})["current_faults"] == [fault]
    row = mcp_server._settings_row({"state": "failed", "outcome": "start_failed",
                                    "detail": {"start_error": reason}})
    assert row["start_error"] == reason and "起動できなかった" in row["outcome_message"]


@pytest.mark.parametrize("fallback", [False, True])
def test_a_file_that_only_differs_in_comments_has_nothing_to_apply(rig, fallback):
    """反映しても「変更なし」と断られる違いで、障害も新しい取引の停止も残さない。"""
    from agentic_fx.ops import settings_requests as requests

    path = rig.root / "config/settings.yaml"
    failed = last_good.Fallback(None, (), NOW) if fallback else None
    running = RunningSettings(TEXT, load_settings_text(TEXT), failed)
    file = requests.FileComparison(path, running)
    view = SettingsView(rig.root, running, connect=rig.connect, clock=lambda: NOW)
    assert running.settings.alert.consecutive_gate_reject != 99
    cases = [("# 直した\n" + TEXT + "\n", False), ("broken: [\n", True), (TEXT, False),
             (TEXT.replace("schema_version: 11", "schema_version: 9"), True),
             (settings_change.candidate_text(
                 TEXT, {"alert.consecutive_gate_reject": 99}).text, True), (TEXT, False)]
    assert cases[3][0] != TEXT
    for text, differs in cases:
        path.write_text(text)
        assert file.differs() is differs and (view.faults() == []) is not differs, text[:40]
        assert view.config()["applied"] is not differs
    path.write_bytes(b"\xff")
    assert file.differs()
    path.unlink()
    assert file.differs()
