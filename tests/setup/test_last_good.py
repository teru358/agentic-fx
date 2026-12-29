"""どの設定で起動するか、最後に動いた設定の控え、起動できなかった file の印。"""
from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agentic_fx import alert, service
from agentic_fx.config import load_settings_text
from agentic_fx.core import time_cutover
from agentic_fx.core.unit_admission import RestartCheck
from agentic_fx.ops import client
from agentic_fx.ops.contracts import Principal
from agentic_fx import status
from agentic_fx.setup import last_good as L
from agentic_fx.setup.preflight import PreflightFailure
from agentic_fx.setup.running_settings import RunningSettings
from agentic_fx.setup.settings_exchange import digest
from agentic_fx.store.enroll_marker import EnrollInProgress
from agentic_fx.store.instance_lock import InstanceAlreadyRunning
from agentic_fx.store.setup_marker import SetupInProgress
from agentic_fx.store.state import StateError
from tests.setup.wizard_support import (
    ScriptedWizardIO, fresh_responder, make_deps, make_root)

TEXT = (Path(__file__).parents[1] / "fixtures/settings_examples/v10.yaml").read_text()
GOOD = "# 控え\n" + TEXT.replace("consecutive_gate_reject: 10", "consecutive_gate_reject: 11")
NOW = datetime(2026, 12, 27, 3, 0, tzinfo=timezone.utc)
CANARY = "canary-value-7f3a"
REASON = (L.Reason("llm_unreachable", "runner.trade"),)


@pytest.fixture
def root(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "data").mkdir()
    return tmp_path


def path(root):
    return root / "config" / "settings.yaml"


def bad(old, new):
    text = TEXT.replace(old, new, 1)
    assert text != TEXT
    return text.encode()


FILES = {
    "valid": TEXT.encode(),
    "missing": None,
    "not_utf8": b"\xff" + TEXT.encode(),
    "not_yaml": f"{CANARY}: [\n".encode(),
    "old": bad("schema_version: 10", "schema_version: 6"),
    "new": bad("schema_version: 10", "schema_version: 11"),
    "bad_value": bad("consecutive_gate_reject: 10", f"consecutive_gate_reject: {CANARY}"),
    "bad_check": bad("level: INFO", f"level: {CANARY}"),
    # YAML の解釈器が、YAML の誤りでない例外で落ちる
    "bad_date": TEXT.encode() + f"\n{CANARY}: 2026-13-01\n".encode(),
    "too_deep": TEXT.encode() + b"\nx: " + b"[" * 3000 + b"]" * 3000 + b"\n",
    "bad_tag": TEXT.encode() + b"\nx: !!bool maybe\n",
    # 検証の途中の警告が値を含む
    "warned": bad("level: INFO", f"level: {CANARY}").replace(
        b"drawdown_kill_pct: 2.0", b"drawdown_kill_pct: 98.7654"),
}
RAISED = {"bad_date": ValueError, "bad_tag": KeyError, "too_deep": RecursionError}
ERRORS = {"valid": "", "missing": "afx: settings_invalid: ", "not_utf8": "afx: settings_invalid: ",
          "not_yaml": "afx: settings_invalid: ", "old": "afx: settings_schema_old: ",
          "new": "afx: settings_schema_new: ", "bad_value": "afx: settings_invalid: ",
          "bad_check": "afx: ", "warned": "afx: "}
ERRORS.update({name: "afx: settings_invalid: " for name in RAISED})


def set_record(root, how, file):
    if how == "good":
        L.write_record(root, GOOD, NOW)
    elif how == "same":
        L.write_record(root, (file or b"").decode("utf-8", "replace"), NOW)
    elif how == "old_version":
        L.write_record(root, GOOD.replace("schema_version: 10", "schema_version: 6"), NOW)
    elif how == "fails_check":
        L.write_record(root, GOOD.replace("level: INFO", "level: VERBOSE"), NOW)
    elif how == "wrong_hash":
        L.write_record(root, GOOD, NOW)
        target = root / "data" / L.RECORD_NAME
        target.write_text(target.read_text().replace("控え", "細工"))
    elif how == "not_json":
        (root / "data" / L.RECORD_NAME).write_text("{")
    else:
        assert how == "none"


UNUSABLE = ["none", "same", "old_version", "fails_check", "wrong_hash", "not_json"]


@pytest.mark.parametrize("mark", ["none", "this", "other", "broken"])
@pytest.mark.parametrize("record", ["good", *UNUSABLE])
@pytest.mark.parametrize("file", FILES)
def test_which_settings_are_used(root, file, record, mark, caplog, capfd):
    data = FILES[file]
    if data is not None:
        path(root).write_bytes(data)
    set_record(root, record, data)
    if mark == "this":
        L.write_mark(root, digest(data or b""), REASON)
    elif mark == "other":
        L.write_mark(root, digest("other"), REASON)
    elif mark == "broken":
        (root / "data" / L.MARK_NAME).write_text('{"sha256": 1}')
    before = {p.name: p.read_bytes() for p in (root / "data").iterdir()}

    start = L.choose(root)

    if record == "good" and (file != "valid" or mark == "this"):
        assert start.error == "" and start.running.text == GOOD
        fallback = start.running.fallback
        assert fallback.failed_sha256 == (None if data is None else digest(data))
        assert fallback.recorded_at == NOW and fallback.reasons
        if file == "valid":
            assert fallback.reasons == REASON
        assert CANARY not in repr(start) + L.reason_text(fallback.reasons)
        written = caplog.text + "".join(capfd.readouterr())
        assert CANARY not in written and "98.7654" not in written
    elif file == "valid":
        assert start == L.Start(start.running, "")
        assert (start.running.text, start.running.fallback) == (TEXT, None)
    else:
        assert start.running is None and start.error.startswith(ERRORS[file])
    assert before == {p.name: p.read_bytes() for p in (root / "data").iterdir()}, "決めるだけ"


def test_the_file_in_use_still_gives_its_warnings(root, caplog):
    path(root).write_text(TEXT.replace("drawdown_kill_pct: 2.0", "drawdown_kill_pct: 98.7654"))
    assert L.choose(root).running.settings.risk.drawdown_kill_pct == 98.7654
    assert "98.7654" in caplog.text


def test_a_record_that_only_differs_in_comments_does_not_replace_the_file(root):
    path(root).write_text(TEXT)
    L.write_record(root, "# 前の注\n" + TEXT, NOW)
    L.write_mark(root, digest(TEXT), REASON)
    running = L.choose(root).running
    assert (running.text, running.fallback) == (TEXT, None)
    L.clear_mark(root)
    L.note_failed_start(root, running, RuntimeError(), lambda: RestartCheck(None, True))
    assert L.read_mark(root) is None


def test_the_record_in_use_gives_its_warnings(root, caplog):
    path(root).write_text("broken: [\n")
    L.write_record(root, TEXT.replace("drawdown_kill_pct: 2.0", "drawdown_kill_pct: 98.7654"), NOW)
    assert L.choose(root).running.fallback is not None
    assert "98.7654" in caplog.text


def test_the_client_reaches_the_daemon_when_the_file_cannot_be_read(root):
    api = client.ApiClient(root, Principal.OPERATOR)
    run = root / "data" / "run"
    run.mkdir()
    path(root).write_text(socket_text("file"))
    L.write_record(root, socket_text("record"), NOW)
    (run / "record.sock").touch()
    path(root).chmod(0)
    assert api._configured_socket() == run / "record.sock"


def test_the_client_and_the_status_keep_the_values_of_the_file_out_of_the_log(root, caplog):
    path(root).write_text(TEXT.replace("drawdown_kill_pct: 2.0", "drawdown_kill_pct: 98.7654"))
    client.ApiClient(root, Principal.OPERATOR)
    assert status._settings(root)[0] == "ok"
    assert "98.7654" not in caplog.text


@pytest.mark.parametrize("file", RAISED)
def test_the_status_survives_a_file_the_parser_cannot_finish(root, file):
    path(root).write_bytes(FILES[file])
    assert status._settings(root) == ("invalid", None)


def test_the_record_and_the_mark_are_private_files_and_replaced_whole(root):
    assert L.note_good(root, GOOD, NOW)
    L.write_mark(root, digest("x"), REASON)
    for name in (L.RECORD_NAME, L.MARK_NAME):
        assert stat.S_IMODE((root / "data" / name).stat().st_mode) == 0o600
    assert L.read_record(root) == L.Record(GOOD, digest(GOOD), NOW)
    assert L.read_mark(root) == L.Mark(digest("x"), REASON)
    assert len(list((root / "data").iterdir())) == 2
    assert CANARY not in repr(L.Record(CANARY, "", NOW))


@pytest.mark.parametrize("name, read", [(L.RECORD_NAME, L.read_record), (L.MARK_NAME, L.read_mark)])
@pytest.mark.parametrize("how", ["symlink", "fifo", "directory", "huge", "list", "naive_time"])
def test_an_odd_file_reads_as_nothing(root, name, read, how):
    target = root / "data" / name
    if how == "symlink":
        L.write_record(root, GOOD, NOW)
        L.write_mark(root, digest("x"), ())
        target.rename(root / "real")
        target.symlink_to(root / "real")
    elif how == "fifo":
        os.mkfifo(target)
    elif how == "directory":
        target.mkdir()
    elif how == "huge":
        target.write_bytes(b" " * (L._MAX_BYTES + 1) + b"{}")
    elif how == "list":
        target.write_text("[]")
    else:
        target.write_text(json.dumps(
            {"text": GOOD, "sha256": digest(GOOD) + "0", "at": "2026-12-27T00:00:00"}))
    assert read(root) is None


def test_the_largest_settings_file_fits_the_record(root):
    text = "#" * 1024 * 1024
    L.write_record(root, text, NOW)
    assert L.read_record(root).text == text


def test_a_mark_with_odd_reasons_still_tells_which_file(root):
    (root / "data" / L.MARK_NAME).write_text(json.dumps({"sha256": digest("x"), "reasons": [
        {"code": "A B", "field": "x"}, {"code": "ok"}, 3, {"code": "ok", "field": "f"}]}))
    assert L.read_mark(root) == L.Mark(digest("x"), (L.Reason("ok", "f"),))


@pytest.mark.parametrize("only, left", [(None, False), (digest("x"), False), (digest("y"), True)])
def test_clearing_a_mark(root, only, left):
    L.write_mark(root, digest("x"), REASON)
    L.clear_mark(root, only=only)
    assert (L.read_mark(root) is not None) is left
    L.clear_mark(root, only=only)


def test_a_good_cycle_clears_any_mark_and_a_failure_is_only_reported(root, caplog, monkeypatch):
    L.write_mark(root, digest("x"), REASON)
    assert L.note_good(root, GOOD, NOW) and L.read_mark(root) is None
    monkeypatch.setattr(L.os, "replace", lambda *_a: (_ for _ in ()).throw(OSError(CANARY)))
    assert L.note_good(root, TEXT, NOW) is False
    assert "OSError" in caplog.text and CANARY not in caplog.text
    assert [p.name for p in (root / "data").iterdir()] == [L.RECORD_NAME], "書きかけを残さない"


# ------------------------------------------------------------------ 起動の失敗

FROM_FILE = RunningSettings(TEXT, load_settings_text(TEXT))
RESTARTS, STAYS = lambda: RestartCheck(None, True), lambda: RestartCheck("not_a_unit", False)


def marker_missing():
    return PreflightFailure(time_cutover.MARKER_MISSING, "x", "x")


def test_a_failed_start_is_marked_without_values(root):
    L.write_record(root, GOOD, NOW)
    L.note_failed_start(root, FROM_FILE, RuntimeError(CANARY), RESTARTS)
    assert L.read_mark(root) == L.Mark(digest(TEXT), (L.Reason("start_failed", "RuntimeError"),))
    L.note_failed_start(root, FROM_FILE, PreflightFailure("llm_unreachable", CANARY, "runner"),
                        RESTARTS)
    assert L.read_mark(root).reasons == (L.Reason("llm_unreachable", "runner"),)
    assert CANARY not in (root / "data" / L.MARK_NAME).read_text()
    assert L.choose(root).running.text == GOOD or not path(root).exists()


@pytest.mark.parametrize("case", ["no_record", "same", "on_record", "no_restart", "enroll", "setup",
                                  "running", "marker", "state"])
def test_a_failed_start_that_the_record_cannot_help_is_not_marked(root, case):
    if case != "no_record":
        L.write_record(root, TEXT if case == "same" else GOOD, NOW)
    exc = {"enroll": EnrollInProgress("x"), "setup": SetupInProgress("x"),
           "running": InstanceAlreadyRunning("x"), "marker": marker_missing(),
           "state": StateError("x")}.get(case, RuntimeError("x"))
    running = (RunningSettings(TEXT, FROM_FILE.settings, L.Fallback(None, (), NOW))
               if case == "on_record" else FROM_FILE)
    asked = []

    def check():
        asked.append(1)
        return STAYS() if case == "no_restart" else RESTARTS()
    L.note_failed_start(root, running, exc, check)
    assert L.read_mark(root) is None
    assert bool(asked) is (case == "no_restart"), "控えが無ければ systemd に尋ねない"


def test_marking_never_raises(root, monkeypatch, caplog):
    L.write_record(root, GOOD, NOW)

    def boom(*_a, **_kw):
        raise OSError(CANARY)
    L.note_failed_start(root, FROM_FILE, RuntimeError("x"), boom)
    monkeypatch.setattr(L, "write_mark", boom)
    L.note_failed_start(root, FROM_FILE, RuntimeError("x"), RESTARTS)
    L.note_fallback(root, L.Fallback(digest(TEXT), REASON, NOW))
    assert CANARY not in caplog.text and caplog.text.count("OSError") == 3


# ------------------------------------------------------------------ 初期設定

@pytest.mark.parametrize("old, new, kept", [
    (None, None, True),
    ("account_currency: JPY", "account_currency: USD", False),
    ("starting_balance: 1000000", "starting_balance: 2000000", False),
    ("consecutive_gate_reject: 10", "consecutive_gate_reject: 9", True),
    ("schema_version: 10", "schema_version: 6", False)])
def test_a_record_of_another_account_is_dropped(root, old, new, kept):
    text = TEXT if old is None else TEXT.replace(old, new, 1)
    assert old is None or text != TEXT
    L.write_record(root, text, NOW)
    L.discard_if_account_differs(root, FROM_FILE.settings)
    assert (L.read_record(root) is not None) is kept


@pytest.mark.parametrize("how", ["wizard", "file"])
def test_both_kinds_of_init_drop_the_record_of_another_account(tmp_path, how):
    root = make_root(tmp_path)
    (root / "data").mkdir(exist_ok=True)
    example = (root / "config" / "settings.yaml.example").read_text()
    other = example.replace("starting_balance: 1000000", "starting_balance: 1234567", 1)
    assert other != example
    L.write_record(root, other, NOW)
    if how == "wizard":
        from agentic_fx.setup.wizard import run_wizard
        deps, *_ = make_deps(tmp_path)
        assert run_wizard(root, ScriptedWizardIO(responder=fresh_responder()), deps) == 0
    else:
        assert service.run_init(root) == 0
    assert L.read_record(root) is None


# ------------------------------------------------------------------ 他の読み手

ON, OFF = "discord:\n  enabled: true\n", "discord:\n  enabled: false\n"


@pytest.mark.parametrize("file, record, enabled", [
    (None, ON, True), ("broken: [\n", ON, True), (OFF, ON, False), (None, OFF, False),
    (None, None, None), ("broken: [\n", "broken: [\n", None)])
def test_the_alert_reads_the_record_only_when_the_file_does_not_say(root, file, record, enabled):
    if file is not None:
        path(root).write_text(file)
    if record is not None:
        L.write_record(root, record, NOW)
    assert alert.discord_enabled(root) is enabled


def test_the_alert_survives_a_broken_record(root):
    for raw in (b"{", b"[]", b"\xff", b'{"text": 1}', b"[" * 100_000):
        (root / "data" / L.RECORD_NAME).write_bytes(raw)
        assert alert.discord_enabled(root) is None


def socket_text(name):
    return TEXT.replace("data/run/api.sock", f"data/run/{name}.sock")


def test_the_client_falls_back_to_the_socket_of_the_record(root):
    assert socket_text("a") != TEXT
    api = client.ApiClient(root, Principal.OPERATOR)
    run = root / "data" / "run"
    run.mkdir()
    path(root).write_text(socket_text("file"))
    L.write_record(root, socket_text("record"), NOW)
    assert api._configured_socket() == run / "file.sock", "どちらも無ければ前と同じ"
    (run / "record.sock").touch()
    assert api._configured_socket() == run / "record.sock"
    for text in ("broken: [\n", "x: 2026-13-01\n", "x: !!bool maybe\n", None):
        path(root).unlink() if text is None else path(root).write_text(text)
        assert api._configured_socket() == run / "record.sock"
    path(root).write_text(socket_text("file"))
    (run / "file.sock").touch()
    assert api._configured_socket() == run / "file.sock"


@pytest.mark.parametrize("kind", ["quote", "tab", "duplicate", "raised", "type", "utf8"])
def test_start_failure_never_exposes_settings_values(root, monkeypatch, capsys, kind):
    import traceback

    secret = "private" + "-sample-8347"
    if kind == "quote":
        payload = f'schema_version: 10\nkey: "{secret}\n'.encode()
        line = 2
    elif kind == "tab":
        payload = f"schema_version: 10\n\tkey: {secret}\n".encode()
        line = 2
    elif kind == "duplicate":
        payload = (TEXT + f"\n{secret}: 1\n{secret}: 2\n").encode()
        line = len(TEXT.splitlines()) + 3
    elif kind == "raised":
        payload = f"schema_version: 10\n{secret}: 2026-13-01\n".encode()
        line = 2
    elif kind == "type":
        value = TEXT.replace("consecutive_gate_reject: 10", f"consecutive_gate_reject: {secret}")
        payload = value.encode()
        line = next(i for i, row in enumerate(value.splitlines(), 1) if secret in row)
    else:
        payload = f"schema_version: 10\nkey: {secret}".encode() + b"\xff\n"
        line = 2
    path(root).write_bytes(payload)
    monkeypatch.setattr(service, "ensure_initialized", lambda _root: None)
    monkeypatch.setattr(service, "load_env_file", lambda _path: None)
    try:
        result = L.choose(root)
        error = result.error
        assert result.running is None
        assert service.run_service(root) == 78
        stderr = capsys.readouterr().err
        trace = ""
    except Exception:
        trace = traceback.format_exc()
        error = stderr = ""
    assert secret not in error + stderr + trace
    assert not trace
    assert f"行 {line}" in error and f"行 {line}" in stderr


def test_parser_exception_chain_is_not_propagated(root, monkeypatch):
    from agentic_fx.setup import settings_migrate

    secret = "private" + "-sample-8347"
    path(root).write_text(TEXT)

    def fail(_text):
        try:
            raise ValueError(secret)
        except ValueError as cause:
            raise RuntimeError(secret) from cause

    monkeypatch.setattr(settings_migrate, "classify_schema_version", fail)
    result = L.choose(root)
    assert result.running is None
    assert secret not in result.error


@pytest.mark.parametrize(("new", "field"), [
    ("consecutive_gate_reject: none-such", "consecutive_gate_reject"), ("", "alert")])
def test_start_failure_names_the_item_to_fix(root, new, field):
    old = "consecutive_gate_reject: 10"
    assert old in TEXT
    path(root).write_text(TEXT.replace(old, new))
    result = L.choose(root)
    assert result.running is None
    assert field in result.error and "行 " in result.error
    assert "none-such" not in result.error


def _failure(root, text):
    path(root).write_text(text)
    result = L.choose(root)
    assert result.running is None
    return result.error


def test_a_wrong_indent_is_shown_at_the_line_that_is_wrong(root):
    assert "(行 6, 列 " in _failure(root, "a: 1\nb: 2\nc:\n  d: 1\n  e: 2\n f: 3\n")


def test_an_unclosed_quote_is_shown_with_the_line_where_it_starts(root):
    error = _failure(root, 'schema_version: 10\nkey: "abc\nother: 1\n')
    assert "始まり: 行 2, 列 6" in error


@pytest.mark.parametrize("text", ["", "# only a comment\n", "- a\n- b\n", "word\n"])
def test_a_file_without_items_is_not_blamed_on_the_version(root, text):
    error = _failure(root, text)
    assert "項目がありません" in error and "schema_version" not in error


def test_a_check_across_items_does_not_point_at_the_first_line(root):
    import yaml

    data = yaml.safe_load(TEXT)
    data["risk"]["pair_rules"] = {}
    error = _failure(root, yaml.safe_dump(data))
    assert "pair_rules" in error and "行 1," not in error


def test_a_value_the_start_check_refuses_is_shown_with_its_line(root):
    import re

    text = re.sub(r"(?m)^logging:.*(?:\n[ \t].*)*", "", TEXT) + "\nlogging:\n  level: NONE-SUCH\n"
    error = _failure(root, text)
    line = text.splitlines().index("  level: NONE-SUCH") + 1
    assert "logging.level" in error and f"行 {line}," in error and "NONE-SUCH" not in error
