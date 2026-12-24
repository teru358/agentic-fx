"""`afx plugin bless` は端末で plugin 名を再入力するまで何も書かない。"""
from __future__ import annotations

import argparse
import os
import pty
import select

import pytest

from agentic_fx.backtest import cli
from agentic_fx.entry import main
from agentic_fx.ops.client import Terminal
from agentic_fx.plugin import switch
from tests.fixtures.bless_terminal import FakeTerminal
from tests.plugin.test_switch_floor_modes import (  # noqa: F401
    _fake_pytest_ok, _floor_fail_gate, _ok_gate, _write_strategy_candidate, env)


def _state(root, conn):
    """書き込みの有無を比べるための全体像。"""
    rows = {name: [tuple(r) for r in conn.execute(f"SELECT * FROM {name}")]  # noqa: S608
            for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    files = sorted(str(p.relative_to(root)) for p in (root / "plugins").rglob("*")
                   if "__pycache__" not in p.parts and ".locks" not in p.parts)
    log = root / "logs" / "activity.log"
    return rows, files, log.read_text() if log.exists() else ""


def _bless(env, monkeypatch, terminal, gate=_floor_fail_gate):
    root, plugins_dir, conn, settings = env
    _write_strategy_candidate(plugins_dir / "_human" / "st")
    monkeypatch.setattr(switch, "run_gate_pytest", _fake_pytest_ok)
    monkeypatch.setattr(
        "agentic_fx.plugin.strategy_gate.evaluate_strategy_adoption_gate", gate)
    monkeypatch.setattr(cli, "_open_terminal", lambda: terminal)
    before = _state(root, conn)
    rc = cli._plugin_bless(conn, settings,
                           argparse.Namespace(name="st", from_kind="_human"), root)
    return rc, before, _state(root, conn)


@pytest.mark.parametrize("answer", ["", "s", "st ", " st", "ST", "y", "yes",
                                    lambda: None])
def test_anything_but_the_exact_name_writes_nothing(env, monkeypatch, capsys, answer):
    terminal = FakeTerminal(answer)
    rc, before, after = _bless(env, monkeypatch, terminal)
    assert rc == 1 and after == before and terminal.closed
    assert "取り消しました" in capsys.readouterr().err


def test_the_exact_name_approves_after_showing_the_floor_warning(env, monkeypatch, capsys):
    conn = env[2]
    seen = []
    terminal = FakeTerminal()
    real_ask = terminal.ask

    def ask(prompt, **kwargs):
        # 問うた時点で警告は出ていて、まだ何も書いていない
        seen.append((list(terminal.shown),
                     conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0],
                     kwargs))
        return real_ask(prompt, **kwargs)

    terminal.ask = ask
    rc, _before, after = _bless(env, monkeypatch, terminal)
    assert rc == 0
    (shown, count, kwargs), = seen
    assert count == 0 and "収益性フロア" in shown[0] and "pf=0.5" in shown[0]
    assert kwargs == {"exact": True, "timeout": cli._BLESS_CONFIRM_TIMEOUT_SEC}
    assert conn.execute("SELECT status FROM approval_requests").fetchone()[0] == "approved"
    assert "bless_floor_warning" in after[2]


def test_a_candidate_above_the_floor_is_confirmed_without_a_warning(env, monkeypatch):
    terminal = FakeTerminal()
    rc, _before, _after = _bless(env, monkeypatch, terminal, gate=_ok_gate)
    assert rc == 0 and terminal.shown == [] and len(terminal.prompts) == 1


def test_a_candidate_edited_while_waiting_is_not_approved(env, monkeypatch, capsys):
    root, plugins_dir, conn, _settings = env

    def edit_then_answer():
        (plugins_dir / "_human" / "st" / "plugin.py").write_text("# 差し替え\n")
        return "st"

    rc, before, after = _bless(env, monkeypatch, FakeTerminal(edit_then_answer))
    assert rc == 1 and "candidate_changed" in capsys.readouterr().err
    assert after[0] == before[0]


def test_without_a_terminal_nothing_is_evaluated(env, monkeypatch, capsys):
    called = []
    monkeypatch.setattr(switch, "bless_candidate", lambda *a, **k: called.append(1))
    monkeypatch.setattr(cli, "_open_terminal", lambda: None)
    root, _plugins, conn, settings = env
    rc = cli._plugin_bless(conn, settings,
                           argparse.Namespace(name="st", from_kind="_human"), root)
    assert rc == 1 and called == []
    assert "端末" in capsys.readouterr().err


def test_the_real_factory_refuses_a_non_terminal_stdin(monkeypatch):
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO("st\n"))
    assert cli._open_terminal() is None


def test_the_cli_has_no_option_that_skips_the_confirmation(capsys):
    with pytest.raises(SystemExit) as caught:
        main(["plugin", "bless", "st", "--from", "_human", "--yes"])
    assert caught.value.code == 2 and "--yes" in capsys.readouterr().err


def test_the_terminal_gives_up_after_the_timeout_and_reads_a_whole_line():
    master, slave = pty.openpty()
    try:
        terminal = Terminal(slave)
        assert terminal.ask("? ", exact=True, timeout=0.05) is None
        os.write(master, b"st\n")
        assert terminal.ask("? ", exact=True, timeout=5) == "st"
    finally:
        os.close(master)
        os.close(slave)


def test_input_typed_before_the_question_is_not_an_answer():
    master, slave = pty.openpty()
    try:
        terminal = Terminal(slave)
        os.write(master, b"st\n")
        assert select.select([slave], [], [], 5)[0]
        terminal.discard_input()
        assert terminal.ask("? ", exact=True, timeout=0.05) is None
    finally:
        os.close(master)
        os.close(slave)


def test_the_input_is_discarded_after_the_warning_and_before_the_question(env, monkeypatch):
    calls = []
    terminal = FakeTerminal()
    real_ask = terminal.ask
    terminal.show = lambda text: calls.append("show")
    terminal.discard_input = lambda: calls.append("discard")
    terminal.ask = lambda prompt, **kw: calls.append("ask") or real_ask(prompt, **kw)
    assert _bless(env, monkeypatch, terminal)[0] == 0
    assert calls == ["show", "discard", "ask"]
