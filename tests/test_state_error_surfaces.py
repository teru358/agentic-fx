"""状態ファイルを読めない間の shell・splash・ctl の表示 (build_app の実配線 + 実 file)。

paper の daemon は常に record_only なので、`record_only: true` + `state_error` の組で確かめる。
LATCH の組 (record_only でない) は shell・splash を直接組んで確かめる。"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentic_fx import service as service_mod
from agentic_fx.config import load_settings
from agentic_fx.core.contracts import FixedClock
from agentic_fx.core.paper_broker import PaperBroker
from agentic_fx.ops import client
from agentic_fx.ops.contracts import Principal
from agentic_fx.store.db import connect, init_db
from agentic_fx.store.state import AppState, StateLockTimeout, StateStore

from tests.test_app_state_wiring import _build, _state_path
from tests.test_commands import _commands

NOW = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
SETTINGS = load_settings(Path(__file__).resolve().parents[1] / "config" / "settings.yaml.example")
MISSING_HEAD = "kill switch: 不明 (状態ファイルがありません)"
UNREADABLE_HEAD = "kill switch: 不明 (状態ファイルが読めません)"
STOPPED = "新規発注・指値約定・判断の起動を止めています。建玉の保護は続いています"
RECOVERY = "『状態ファイルの復旧』"
BREAK = {"missing": None, "unreadable": "{"}
HEADS = {"missing": MISSING_HEAD, "unreadable": UNREADABLE_HEAD}


def _break(root, how):
    path = _state_path(root)
    if BREAK[how] is None:
        path.unlink()
    else:
        path.write_text(BREAK[how], encoding="utf-8")


@pytest.fixture
def app(tmp_path, monkeypatch):
    built = _build(tmp_path)
    monkeypatch.setattr(type(built.outage), "state", property(lambda self: "ready"))
    monkeypatch.setattr(service_mod, "_splash_setup_section", lambda app: "")
    yield built
    built.close()


def _assert_unknown_text(text, how):
    assert HEADS[how] in text
    assert STOPPED in text and RECOVERY in text
    assert "記録のみ (paper)" not in text
    assert "kill switch: ok" not in text and "LATCHED" not in text


# ------------------------------------------------------- build_app の実配線 (paper)

@pytest.mark.parametrize("how", ["missing", "unreadable"])
def test_the_real_shell_status_shows_unknown_before_record_only(app, tmp_path, how):
    assert app.commands.record_only is True
    _break(tmp_path, how)
    text = app.commands.dispatch("status")
    assert text.splitlines()[1] == HEADS[how]
    _assert_unknown_text(text, how)
    assert "残高" in text


@pytest.mark.parametrize("how", ["missing", "unreadable"])
def test_the_real_splash_shows_unknown_and_does_not_raise(app, tmp_path, how):
    _break(tmp_path, how)
    splash = service_mod.build_splash(app)
    _assert_unknown_text(splash, how)
    assert "=== agentic-fx ===" in splash and "pairs:" in splash


@pytest.mark.parametrize("how", ["missing", "unreadable"])
@pytest.mark.parametrize("form", ["killswitch reset", "killswitch reset 3"])
def test_the_real_shell_reset_says_unknown_and_changes_nothing(app, tmp_path, how, form):
    _break(tmp_path, how)
    path = _state_path(tmp_path)
    before = path.read_bytes() if how == "unreadable" else None
    text = app.commands.dispatch(form)
    assert HEADS[how] in text and "ラッチされていません" not in text
    assert "記録のみです" not in text
    assert text.endswith("(何も変えていません)")
    if before is None:
        assert not path.exists()
    else:
        assert path.read_bytes() == before


@pytest.mark.parametrize("how", ["missing", "unreadable"])
def test_the_real_status_dto_goes_through_the_ctl_formatter_as_unknown(app, tmp_path, how):
    _break(tmp_path, how)
    data = app.ops.status(Principal.OPERATOR)
    assert data["kill_switch"] == {"state_error": how, "record_only": True}
    text = client.format_status(data)
    assert text.splitlines()[0] == HEADS[how]
    _assert_unknown_text(text, how)


def test_repeated_status_and_shell_reads_leave_the_files_alone(app, tmp_path):
    _break(tmp_path, "unreadable")
    before = _state_path(tmp_path).read_bytes()
    for _ in range(3):
        app.commands.dispatch("status")
        app.ops.status(Principal.OPERATOR)
    assert _state_path(tmp_path).read_bytes() == before


def test_a_healthy_real_shell_still_says_record_only(app):
    text = app.commands.dispatch("status")
    assert "kill switch: 記録のみ (paper)" in text and "不明" not in text.split("\n")[1]


# ---------------------------------------------------- shell (直組み): LATCH と lock

def _shell(tmp_path, *, record_only):
    conn, state, activity, cmds = _commands(tmp_path)
    state.update(initialized=True)
    store = StateStore(state._path, must_exist=True)
    cmds.state = store
    if not record_only:
        class _Latch(PaperBroker):
            pass
        cmds.broker = _Latch(conn, SETTINGS, FixedClock(NOW))
    return cmds, store


@pytest.mark.parametrize("how", ["missing", "unreadable"])
def test_a_latch_shell_status_and_reset_also_say_unknown(tmp_path, how):
    cmds, store = _shell(tmp_path, record_only=False)
    assert cmds.record_only is False
    if how == "missing":
        store._path.unlink()
    else:
        store._path.write_text("{", encoding="utf-8")
    status = cmds.dispatch("status")
    assert HEADS[how] in status and STOPPED in status
    assert "kill switch: ok" not in status and "LATCHED" not in status
    for form in ("killswitch reset", "killswitch reset 1"):
        out = cmds.dispatch(form)
        assert HEADS[how] in out and "ラッチされていません" not in out
        assert out.endswith("(何も変えていません)")


def test_a_lock_wait_failure_keeps_the_existing_handling_in_the_shell(tmp_path):
    cmds, store = _shell(tmp_path, record_only=True)

    def timeout(*args, **kwargs):
        raise StateLockTimeout("busy")

    store.load = timeout
    with pytest.raises(StateLockTimeout):
        cmds._status()


def test_a_latch_splash_shows_unknown_and_does_not_look_at_the_marker(tmp_path, monkeypatch):
    monkeypatch.setattr(service_mod, "_splash_setup_section", lambda app: "")
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    store = StateStore(tmp_path / "s.json", must_exist=True)
    store.save(AppState(initialized=True))
    store._path.unlink()
    commands = SimpleNamespace(broker=PaperBroker(conn, SETTINGS, FixedClock(NOW)),
                               record_only=False)
    app = SimpleNamespace(state=store, commands=commands, conn_shell=conn, settings=SETTINGS)
    splash = service_mod.build_splash(app)
    assert MISSING_HEAD in splash and STOPPED in splash
