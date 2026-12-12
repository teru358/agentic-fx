"""手動起動を選んでも操作 API は有効で、常駐の選択は確認記録に残って再実行・再開が読む。"""
from __future__ import annotations

import json

from agentic_fx.config import load_settings_text
from agentic_fx.setup.wizard import run_wizard
from agentic_fx.store.setup_record import read_setup_record

from tests.setup.test_wizard_commit import Crash, crash_at
from tests.setup.test_wizard_rerun import installed_root
from tests.setup.wizard_support import ScriptedWizardIO, fresh_responder, make_deps, make_root

MANUAL = ("afx を常駐サービス", "n")


def _record(root):
    return read_setup_record(root).record.data


def _settings(root):
    return load_settings_text((root / "config" / "settings.yaml").read_text())


def test_choosing_a_manual_start_keeps_the_operation_api_enabled_and_records_the_choice(tmp_path):
    root = make_root(tmp_path)
    deps, calls, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder(MANUAL))
    assert run_wizard(root, io, deps) == 0, io.text
    data = _record(root)
    assert data["daemon"] is False and data["api"]["enabled"] is True
    assert _settings(root).api.enabled is True
    assert calls.place_unit == [] and calls.enable_and_start == []
    assert "別の端末の `afx ctl --as approver`" in io.text
    assert "外からは見えません" not in io.text


def test_choosing_the_resident_service_records_it(tmp_path):
    root = make_root(tmp_path)
    deps, *_ = make_deps(tmp_path)
    assert run_wizard(root, ScriptedWizardIO(responder=fresh_responder(("afx を常駐サービス", "y"))), deps) == 0
    data = _record(root)
    assert data["daemon"] is True and data["api"]["enabled"] is True


def test_a_rerun_defaults_to_the_recorded_manual_start_even_though_the_api_is_enabled(tmp_path):
    root = make_root(tmp_path)
    deps, *_ = make_deps(tmp_path)
    assert run_wizard(root, ScriptedWizardIO(responder=fresh_responder(MANUAL)), deps) == 0
    deps2, calls2, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder(("afx を常駐サービス", "")))
    assert run_wizard(root, io, deps2) == 0, io.text
    assert _record(root)["daemon"] is False
    assert calls2.place_unit == []


def test_a_rerun_of_a_record_without_the_choice_keeps_the_old_inference(tmp_path):
    root = make_root(tmp_path)
    deps, *_ = make_deps(tmp_path)
    assert run_wizard(root, ScriptedWizardIO(responder=fresh_responder(("afx を常駐サービス", "y"))), deps) == 0
    path = root / "data" / "state" / "setup.json"
    data = json.loads(path.read_text())
    del data["daemon"]
    path.write_text(json.dumps(data))
    assert "daemon" not in _record(root)
    deps2, calls2, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder(("afx を常駐サービス", "")))
    assert run_wizard(root, io, deps2) == 0, io.text
    assert _record(root)["daemon"] is True
    assert len(calls2.place_unit) == 1


def test_a_resumed_commit_keeps_the_manual_choice(tmp_path):
    root = make_root(tmp_path)
    deps, *_ = make_deps(tmp_path, hook=crash_at("before_setup_marker_remove"))
    assert run_wizard(root, ScriptedWizardIO(responder=fresh_responder(MANUAL)), deps) != 0
    assert _record(root)["daemon"] is False
    deps2, calls2, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder())
    assert run_wizard(root, io, deps2) == 0, io.text
    assert calls2.place_unit == [] and calls2.enable_and_start == []
    assert "手動起動" in io.text


def test_a_resumed_commit_without_the_recorded_choice_infers_from_the_api(tmp_path):
    root = make_root(tmp_path)
    deps, *_ = make_deps(tmp_path, hook=crash_at("before_setup_marker_remove"))
    assert run_wizard(root, ScriptedWizardIO(responder=fresh_responder(("afx を常駐サービス", "y"))), deps) != 0
    path = root / "data" / "state" / "setup.json"
    data = json.loads(path.read_text())
    del data["daemon"]
    path.write_text(json.dumps(data))
    deps2, calls2, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder())
    assert run_wizard(root, io, deps2) == 0, io.text
    assert len(calls2.place_unit) == 1
