"""`afx plugin bless` は端末で plugin 名を再入力するまで何も書かない。"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import pty
import select
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from agentic_fx.backtest import cli
from agentic_fx.entry import main
from agentic_fx.ops.client import Terminal
from agentic_fx.improve_notice_codes import INDICATOR_WARNING_TEXT
from agentic_fx.core.history_epoch import HistoryRepairedError
from agentic_fx.plugin import switch
from agentic_fx.plugin.indicator_pipeline import IndicatorReport
from tests.fixtures.bless_terminal import FakeTerminal
from tests.plugin.test_switch_floor_modes import (  # noqa: F401
    NOW, _fake_pytest_ok, _floor_fail_gate, _ok_gate, _write_strategy_candidate, env)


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


_EXPIRE = """
import sys
from datetime import datetime
from pathlib import Path
from agentic_fx.improve_notice_codes import INDICATOR_WARNING_TEXT
from agentic_fx.plugin import switch
from agentic_fx.plugin.indicator_pipeline import IndicatorReport
from agentic_fx.store.db import connect
conn = connect(Path(sys.argv[1]))
switch.process_expired_approvals(conn, plugins_root=Path(sys.argv[2]),
                                 now=datetime.fromisoformat(sys.argv[3]))
"""


def _flocks_of_this_process() -> list[str]:
    with open("/proc/locks") as fh:
        return [line for line in fh if " FLOCK " in line
                and line.split()[4] == str(os.getpid())]


def _db_path(conn) -> str:
    return next(r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main")


def test_nothing_is_locked_while_waiting_and_another_process_expires(env, monkeypatch):
    _root, plugins_dir, conn, _settings = env
    held_before = _flocks_of_this_process()
    seen = []

    def wait():
        held = [line for line in _flocks_of_this_process() if line not in held_before]
        conn.execute(
            "INSERT INTO approval_requests(kind,payload_json,status,created_at,expires_at) "
            "VALUES ('plugin','{\"name\": \"st\"}','pending',?,?)",
            (NOW.isoformat(), (NOW - timedelta(days=1)).isoformat()))
        conn.commit()
        # 名前の lock が残っていれば、ここで時間切れになる
        subprocess.run([sys.executable, "-c", _EXPIRE, _db_path(conn), str(plugins_dir),
                        NOW.isoformat()], check=True, timeout=60)
        status = conn.execute(
            "SELECT status FROM approval_requests WHERE payload_json='{\"name\": \"st\"}'"
        ).fetchone()[0]
        seen.append((held, conn.in_transaction, status))
        return "st"

    rc, _before, _after = _bless(env, monkeypatch, FakeTerminal(wait))
    assert rc == 0
    assert seen == [([], False, "expired")]


def test_the_lock_probe_sees_a_held_plugin_lock(env):
    _root, plugins_dir, _conn, _settings = env
    before = _flocks_of_this_process()
    with switch._plugin_lock(plugins_dir, "st"):
        assert len(_flocks_of_this_process()) > len(before)


def _insert_op(conn, *, phase="done", name="st"):
    conn.execute(
        "INSERT INTO plugin_deploy_ops(op_kind,name,from_kind,to_kind,from_target,"
        "subject_content_hash,subject_artifact_hash,revoke,force,phase,notify_attempted,"
        "actor,created_at,updated_at,fail_reason) VALUES ('disable_symlink',?,'symlink','absent','x',"
        "'h','a',0,0,?,0,'human_cli',?,?,?)",
        (name, phase, NOW.isoformat(), NOW.isoformat(),
         "syscall_failed" if phase == "needs_retry" else None))
    conn.commit()


def _insert_journal(conn, *, phase, name="st"):
    conn.execute(
        "INSERT INTO plugin_switch_journal(kind,approval_id,name,old_kind,old_target,temp_path,"
        "new_target,switch_required,actor,phase,updated_at) "
        "VALUES ('bless',999,?,'absent',NULL,'t','x',1,'human_cli',?,?)",
        (name, phase, NOW.isoformat()))
    conn.commit()


def _plain_live(plugins_dir, name):
    live = plugins_dir / name
    live.mkdir(exist_ok=True)
    for file in ("plugin.py", "config.yaml", "test_plugin.py"):
        (live / file).write_text(f"# {name} {file}\n")
    return live


def _deps_with(monkeypatch, *extra):
    monkeypatch.setattr(switch, "_dependency_names", lambda _dir, name: [name, *extra])


def _nothing_written(conn, plugins_dir):
    assert conn.execute(
        "SELECT COUNT(*) FROM approval_requests WHERE decided_by='human_cli'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM plugin_switch_journal WHERE approval_id!=999").fetchone()[0] == 0
    assert not (plugins_dir / "st").is_symlink()
    assert not (plugins_dir / ".versions").exists()


def _change_test_file(env, monkeypatch):
    # 承認の内容の hash に入らず、版の hash にだけ入る file
    (env[1] / "_human" / "st" / "test_plugin.py").write_text("# 差し替え\n")


def _live_appears(env, monkeypatch):
    _plain_live(env[1], "st")


def _deployed_and_withdrawn(env, monkeypatch):
    _insert_op(env[2])


def _dependency_edited(env, monkeypatch):
    (env[1] / "dep" / "plugin.py").write_text("# 差し替え\n")


def _dependency_revoked(env, monkeypatch):
    root, plugins_dir, conn, _settings = env
    from agentic_fx.plugin import loader
    conn.execute(
        "INSERT INTO approval_requests(kind,payload_json,status,decided_by,decided_at,created_at)"
        " VALUES ('plugin',?,'rejected','x',?,?)",
        (json.dumps({"name": "dep", "content_hash": loader.content_hash(plugins_dir / "dep")}),
         NOW.isoformat(), NOW.isoformat()))
    conn.commit()


def _unreadable(name):
    def change(env, monkeypatch):
        path = env[1] / "_human" / "st" / name
        path.unlink()
        path.symlink_to("/dev/zero")
    change.__name__ = f"_unreadable_{name}"
    return change


def _history_replaced(env, monkeypatch):
    env[2].execute("INSERT INTO data_migrations(name, applied_at) VALUES ('time_repair_x', ?)",
                   (NOW.isoformat(),))
    env[2].commit()


def _evidence_policy_changed(env, monkeypatch):
    monkeypatch.setattr(switch, "_approval_evidence_check", lambda *_a: argparse.Namespace(
        ok=True, status="changed"))


@pytest.mark.parametrize("plain", [False, True])
@pytest.mark.parametrize("change", [
    _change_test_file, _unreadable("plugin.py"), _unreadable("config.yaml"),
    _unreadable("test_plugin.py"), _deployed_and_withdrawn, _dependency_edited, _dependency_revoked,
    _history_replaced, _evidence_policy_changed])
def test_a_change_while_waiting_stops_the_write(env, monkeypatch, capsys, change, plain):
    _root, plugins_dir, conn, _settings = env
    _plain_live(plugins_dir, "dep")
    _deps_with(monkeypatch, "dep")
    if plain:
        _plain_live(plugins_dir, "st")

    def wait():
        change(env, monkeypatch)
        return "st"

    rc, _before, _after = _bless(env, monkeypatch, FakeTerminal(wait))
    shown = "履歴が直されました" if change is _history_replaced else "candidate_changed"
    assert rc == 1 and shown in capsys.readouterr().err
    _nothing_written(conn, plugins_dir)


def test_a_live_version_that_appears_while_waiting_stops_the_write(env, monkeypatch, capsys):
    def wait():
        _live_appears(env, monkeypatch)
        return "st"

    rc, _before, _after = _bless(env, monkeypatch, FakeTerminal(wait))
    assert rc == 1 and "candidate_changed" in capsys.readouterr().err
    _nothing_written(env[2], env[1])


@pytest.mark.parametrize("insert,phase,message", [
    (_insert_journal, "preparing", "unresolved switch journal"),
    (_insert_op, "needs_retry", "open deploy op")])
def test_an_operation_left_open_while_waiting_stops_the_write(env, monkeypatch, capsys,
                                                              insert, phase, message):
    def wait():
        insert(env[2], phase=phase)
        return "st"

    rc, _before, _after = _bless(env, monkeypatch, FakeTerminal(wait))
    err = capsys.readouterr().err
    assert rc == 1 and message in err and "candidate_changed" not in err
    _nothing_written(env[2], env[1])


def test_the_decision_is_dated_when_it_is_written(env, monkeypatch):
    """評価に 200 秒、確認の答えに 300 秒かかれば、決定の時刻は 500 秒後になる。"""
    clock = [100.0]
    monkeypatch.setattr(switch.time, "monotonic", lambda: clock[0])
    real_gate = switch._run_full_gate

    def slow_gate(*args, **kwargs):
        result = real_gate(*args, **kwargs)
        clock[0] += 200
        return result

    def answer():
        clock[0] += 300
        return "st"

    monkeypatch.setattr(switch, "_run_full_gate", slow_gate)
    start = []
    real = switch.bless_candidate

    def spy(*args, **kwargs):
        start.append(kwargs["now"])
        return real(*args, **kwargs)

    monkeypatch.setattr(switch, "bless_candidate", spy)
    assert _bless(env, monkeypatch, FakeTerminal(answer))[0] == 0
    decided = env[2].execute("SELECT decided_at FROM approval_requests").fetchone()[0]
    assert datetime.fromisoformat(decided) - start[0] == timedelta(seconds=500)


@pytest.mark.parametrize("status", ["invalid", "unavailable"])
def test_evidence_that_does_not_check_out_is_not_approved_even_if_unchanged(
        env, monkeypatch, capsys, status):
    """確認の前後で同じ失敗でも、承認の条件にはしない。"""
    monkeypatch.setattr(switch, "_approval_evidence_check", lambda *_a: argparse.Namespace(
        ok=False, status=status))
    terminal = FakeTerminal()
    rc, _before, _after = _bless(env, monkeypatch, terminal)
    assert rc == 1 and "candidate_changed" in capsys.readouterr().err
    assert terminal.prompts == []
    _nothing_written(env[2], env[1])


def test_evidence_that_stops_checking_out_while_waiting_stops_the_write(env, monkeypatch, capsys):
    real = switch._approval_evidence_check

    def wait():
        monkeypatch.setattr(switch, "_approval_evidence_check", lambda *a: argparse.Namespace(
            ok=False, status=real(*a).status))
        return "st"

    rc, _before, _after = _bless(env, monkeypatch, FakeTerminal(wait))
    assert rc == 1 and "candidate_changed" in capsys.readouterr().err
    _nothing_written(env[2], env[1])


def test_a_history_replaced_during_the_evaluation_is_not_stamped_as_new(env, monkeypatch, capsys):
    """評価が固定した世代と、書込みの時の世代を比べる。"""
    real = switch._run_full_gate

    def gate_then_replace(*args, **kwargs):
        result = real(*args, **kwargs)
        _history_replaced(env, monkeypatch)
        return result

    monkeypatch.setattr(switch, "_run_full_gate", gate_then_replace)
    rc, _before, _after = _bless(env, monkeypatch, FakeTerminal())
    assert rc == 1 and "履歴が直されました" in capsys.readouterr().err
    _nothing_written(env[2], env[1])


def test_the_terminal_is_checked_before_the_database_is_touched(monkeypatch, tmp_path, capsys):
    called = []
    # 手元の設定の版に結果を左右されないよう、例の設定を置いた dir で動かす
    (tmp_path / "config").mkdir()
    example = Path(__file__).parents[2] / "config" / "settings.yaml.example"
    shutil.copy(example, tmp_path / "config" / "settings.yaml")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_open_terminal", lambda: None)
    monkeypatch.setattr(cli, "init_db", lambda *_a, **_k: called.append("init_db"))
    monkeypatch.setattr(cli, "connect", lambda *_a, **_k: called.append("connect"))
    monkeypatch.setattr(cli, "ensure_initialized", lambda *_a: called.append("initialized"))
    assert main(["plugin", "bless", "st", "--from", "_human"]) == 1
    assert called == [] and "承認も配備もしていません" in capsys.readouterr().err


def test_the_indicator_warnings_are_shown_before_the_question(env, monkeypatch):
    real = switch._run_full_gate

    def gate_with_warning(*args, **kwargs):
        meta, content, artifact, outcome = real(*args, **kwargs)
        return meta, content, artifact, dataclasses.replace(
            outcome, indicator_report=IndicatorReport(warnings=("sparse_output",)))

    monkeypatch.setattr(switch, "_run_full_gate", gate_with_warning)
    terminal = FakeTerminal()
    assert _bless(env, monkeypatch, terminal, gate=_ok_gate)[0] == 0
    assert terminal.shown == [INDICATOR_WARNING_TEXT["sparse_output"] + "\n"]


def test_the_epoch_the_gate_read_under_its_lease_is_the_one_compared(env, monkeypatch, capsys):
    def gate(*args, **kwargs):
        return dataclasses.replace(_ok_gate(*args, **kwargs), history_epoch="older")

    rc, _before, _after = _bless(env, monkeypatch, FakeTerminal(), gate=gate)
    assert rc == 1 and "履歴が直されました" in capsys.readouterr().err
    _nothing_written(env[2], env[1])


def test_a_live_that_changes_only_its_shape_while_waiting_stops_the_write(env, monkeypatch, capsys):
    """中身が同じでも、素の dir が版への link に変われば配備の形が違う。"""
    _root, plugins_dir, conn, _settings = env
    live = _plain_live(plugins_dir, "st")

    def wait():
        moved = plugins_dir / "moved"
        live.rename(moved)
        live.symlink_to("moved")
        return "st"

    rc, _before, _after = _bless(env, monkeypatch, FakeTerminal(wait))
    assert rc == 1 and "candidate_changed" in capsys.readouterr().err
    assert conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0


def test_a_candidate_without_its_test_file_gets_the_gate_error(env, monkeypatch, capsys):
    root, plugins_dir, conn, settings = env
    _write_strategy_candidate(plugins_dir / "_human" / "st")
    (plugins_dir / "_human" / "st" / "test_plugin.py").unlink()
    monkeypatch.setattr(cli, "_open_terminal", lambda: FakeTerminal())
    with pytest.raises(ValueError) as caught:
        switch.bless_candidate(conn, name="st", human_dir=plugins_dir / "_human" / "st",
                               settings=settings, now=NOW, decided_by="human_cli")
    assert "test_plugin.py" in str(caught.value)


def test_a_candidate_edited_right_after_the_evaluation_is_not_approved(env, monkeypatch):
    real = switch._run_full_gate

    def gate_then_edit(*args, **kwargs):
        result = real(*args, **kwargs)
        (env[1] / "_human" / "st" / "plugin.py").write_text("# 差し替え\n")
        return result

    monkeypatch.setattr(switch, "_run_full_gate", gate_then_edit)
    terminal = FakeTerminal()
    rc, before, after = _bless(env, monkeypatch, terminal)
    assert rc == 1 and terminal.prompts == [] and after[0] == before[0]


def test_a_submit_judged_under_an_older_epoch_files_no_request(env, monkeypatch):
    _root, plugins_dir, conn, settings = env
    _write_strategy_candidate(plugins_dir / "_staging" / "1" / "st")
    monkeypatch.setattr(switch, "run_gate_pytest", _fake_pytest_ok)
    monkeypatch.setattr(
        "agentic_fx.plugin.strategy_gate.evaluate_strategy_adoption_gate",
        lambda *a, **k: dataclasses.replace(_ok_gate(*a, **k), history_epoch="older"))
    with pytest.raises(HistoryRepairedError):
        switch.submit_candidate(
            conn, name="st", staging_dir=plugins_dir / "_staging" / "1",
            candidate_origin="staging", mission_id=1, backlog_id=None, settings=settings,
            now=NOW)
    assert conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0
