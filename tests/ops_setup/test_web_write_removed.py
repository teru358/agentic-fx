"""web から書込みを無くした後の setup: 旧い版の設定と途中の記録の扱い、読取りの web の設定し直し。

systemd と鍵 dir は fake / tmp を使い、本番の unit・`~/.config/agentic-fx/`・`data/` には触れない。
"""
from __future__ import annotations

import json
import shutil
import tomllib
from pathlib import Path

import pytest

from agentic_fx.entry import main
from agentic_fx.ops.contracts import Principal
from agentic_fx.ops.keys import key_dir, key_file_name
from agentic_fx.ops_setup.feature_config import (WRITE_REMOVED_GUIDANCE, web_access_check, web_live_config,
                                                 write_web_config)
from agentic_fx.ops_setup.interactive import interactive_enable
from agentic_fx.ops_setup.reconfigure import run_ops_reconfigure
from agentic_fx.ops_setup.stages import (WRITE_SWITCH_GUIDANCE, InvalidState, read_stage, run_ops_command,
                                         write_recovery_path)
from agentic_fx.ops_setup.web_setup import SecretPlan, WebOptions, access_line, apply_secret
from web_support import (AUTH_Q, CANDIDATES, KEEP_BASIC_Q, SCOPE_Q, ScriptIO, make_bundle, tree)

PW = "AAECAwQFBgcICQoLDA0ODw"
BASIC = {"port": 8788, "auth": "basic"}


def make(tmp_path, monkeypatch):
    """loopback + Basic 認証で enable 済みの web。"""
    bundle = make_bundle(tmp_path, monkeypatch, enable_web=False, web_values=BASIC)
    apply_secret(bundle.root, SecretPlan("install", PW))
    assert bundle.setup.enable("web").stage == "enabled"
    bundle.systemd.calls.clear()
    return bundle


def toml_path(bundle) -> Path:
    return bundle.xdg / "config" / "ops.toml"


def toml_of(bundle) -> dict:
    return tomllib.loads(toml_path(bundle).read_text())


def add_write_line(bundle, value="true"):
    toml_path(bundle).write_text(toml_path(bundle).read_text() + f"write = {value}\n")


def world(bundle) -> dict:
    return {**bundle.snapshot(), **tree(bundle.xdg)}


def config_file(tmp_path: Path, text: str) -> str:
    path = tmp_path / "t.toml"
    path.write_text(text)
    path.chmod(0o600)
    return str(path)


def reconf(bundle, options, *, io=None):
    io = io or ScriptIO(tty=not options.non_interactive)
    return run_ops_reconfigure(bundle.root, "web", options=options, io=io,
                               setup_factory=lambda _r: bundle.setup,
                               probe_runner=lambda _f: (0, ""), candidates=lambda: CANDIDATES), io


def enable(bundle, *, answers=()):
    return interactive_enable(bundle.root, "web", io=ScriptIO(answers=list(answers)),
                              setup_factory=lambda _r: bundle.setup, probe_runner=lambda _f: (0, ""),
                              candidates=lambda: CANDIDATES)


def put_stage_leftover(bundle, step):
    state = json.loads(bundle.stage_file.read_text())
    state.update(write_target=True, write_principal="ops-web-write", write_step=step,
                 afx_before_stop="active")
    bundle.stage_file.write_text(json.dumps(state))


def put_recovery_file(bundle, raw=b'{"version": 1, "afx_before_stop": "active"}\n'):
    path = write_recovery_path(bundle.root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    path.chmod(0o600)


def put_leftover(bundle, kind):
    if kind == "recovery":
        put_recovery_file(bundle)
    elif kind == "broken-recovery":
        put_recovery_file(bundle, b"{not json")
    elif kind == "one-key":
        state = json.loads(bundle.stage_file.read_text())
        bundle.stage_file.write_text(json.dumps(dict(state, write_target=True)))
    else:
        put_stage_leftover(bundle, kind)


LEFTOVERS_OF_A_SWITCH = ["staged", "stopped", "keyed", "configured", "recovery", "broken-recovery", "one-key"]


# ---------------------------------------------------------------- 旧い版の切替が途中の記録

@pytest.mark.parametrize("kind", LEFTOVERS_OF_A_SWITCH)
def test_a_switch_left_by_the_old_version_stops_every_entry_and_changes_nothing(
        tmp_path, monkeypatch, capsys, kind):
    bundle = make(tmp_path, monkeypatch)
    put_leftover(bundle, kind)
    before = world(bundle)
    for call in (lambda: bundle.setup.enable("web"), lambda: bundle.setup.disable("web"),
                 lambda: bundle.setup.enable("bot")):
        with pytest.raises(InvalidState) as caught:
            call()
        assert caught.value.reason == "write_switch_pending"
        assert caught.value.detail == WRITE_SWITCH_GUIDANCE
    assert enable(bundle).rc != 0
    options = WebOptions(non_interactive=True, secret_action="keep",
                         config_file=config_file(tmp_path, 'port = 9000\nauth = "basic"\n'))
    assert reconf(bundle, options)[0] != 0
    assert "write_switch_pending" in capsys.readouterr().err
    assert world(bundle) == before and bundle.systemd.calls == []
    assert "旧い版へ戻し" in WRITE_SWITCH_GUIDANCE


@pytest.mark.parametrize("kind", ["stopped", "recovery"])
def test_status_says_a_switch_is_left_over(tmp_path, monkeypatch, capsys, kind):
    bundle = make(tmp_path, monkeypatch)
    monkeypatch.setattr("agentic_fx.ops_setup.stages.OpsSetup", lambda _root: bundle.setup)
    assert run_ops_command(bundle.root, "status", "web") == 0
    assert "write_switch" not in capsys.readouterr().out
    put_leftover(bundle, kind)
    assert run_ops_command(bundle.root, "status", "web") == 0
    assert " write_switch=leftover" in capsys.readouterr().out


# ---------------------------------------------------------------- 設定の write

def test_a_false_write_in_the_live_file_is_ignored(tmp_path, monkeypatch):
    bundle = make(tmp_path, monkeypatch)
    add_write_line(bundle, "false")
    check = web_access_check(bundle.root)
    assert check.reason is None
    assert "write=" not in access_line(bundle.root, read_stage(bundle.root, "web"))
    assert bundle.setup.disable("web").stage == "disabled"
    assert bundle.setup.enable("web").stage == "enabled"


def test_a_true_write_in_the_live_file_stops_enable_with_the_way_to_fix_it(tmp_path, monkeypatch, capsys):
    bundle = make(tmp_path, monkeypatch)
    add_write_line(bundle)
    assert web_live_config(bundle.root) == "write_removed"
    assert web_access_check(bundle.root).reason == "write_removed"
    before = world(bundle)
    result = enable(bundle)
    assert result.rc != 0 and result.reason_code == "write_removed"
    assert world(bundle) == before and bundle.systemd.calls == []
    with pytest.raises(InvalidState) as caught:
        bundle.setup.enable("web")
    assert (caught.value.reason, caught.value.detail) == ("write_removed", WRITE_REMOVED_GUIDANCE)
    for needed in ("write の行を消し", "ops-web)", "afx keys revoke ops-web-write"):
        assert needed in WRITE_REMOVED_GUIDANCE


def test_a_true_write_in_the_live_file_does_not_block_disable(tmp_path, monkeypatch):
    bundle = make(tmp_path, monkeypatch)
    add_write_line(bundle)
    assert bundle.setup.disable("web").stage == "disabled"


@pytest.mark.parametrize("where", ["live", "config-file"])
def test_reconfigure_refuses_a_true_write_before_changing_anything(tmp_path, monkeypatch, capsys, where):
    bundle = make(tmp_path, monkeypatch)
    text = 'port = 9000\nauth = "basic"\n'
    if where == "live":
        add_write_line(bundle)
    else:
        text += "write = true\n"
    before = world(bundle)
    options = WebOptions(non_interactive=True, secret_action="keep",
                         config_file=config_file(tmp_path, text))
    assert reconf(bundle, options)[0] != 0
    assert "write_removed" in capsys.readouterr().err
    assert world(bundle) == before
    assert all(call[0] in ("show", "is_active", "is_stopped") for call in bundle.systemd.calls)


@pytest.mark.parametrize("flag", ["--write", "--no-write"])
def test_the_write_flags_are_gone_from_the_command_line(flag, capsys):
    try:
        main(["ops", "web", "enable", "--help"])
    except SystemExit:
        pass
    shown = capsys.readouterr().out
    assert "--non-interactive" in shown and flag not in shown
    assert main(["ops", "web", "enable", flag]) == 2
    assert "setup_input_required" in capsys.readouterr().err


# ---------------------------------------------------------------- 読取りの web の設定し直し

def test_reconfigure_checks_the_read_key(tmp_path, monkeypatch, capsys):
    bundle = make(tmp_path, monkeypatch)
    path = key_dir(bundle.root) / key_file_name(Principal.OPS_WEB)
    path.write_text("0" * 64 + "\n")
    path.chmod(0o600)
    options = WebOptions(non_interactive=True, secret_action="keep",
                         config_file=config_file(tmp_path, 'port = 9000\nauth = "basic"\n'))
    assert reconf(bundle, options)[0] == 1
    assert "afx keys rotate ops-web を実行し" in capsys.readouterr().err


def test_a_local_reconfigure_asks_the_auth_with_the_current_one_as_default(tmp_path, monkeypatch, capsys):
    bundle = make(tmp_path, monkeypatch)
    rc, io = reconf(bundle, WebOptions(), io=ScriptIO(answers=["", "", "", "1"]))
    assert rc == 0, capsys.readouterr().err
    assert io.asked == ["port", SCOPE_Q, AUTH_Q, KEEP_BASIC_Q]
    assert io.defaults[2] == (AUTH_Q, "2") and toml_of(bundle)["auth"] == "basic"


def test_reconfigure_drops_a_false_write_line(tmp_path, monkeypatch, capsys):
    bundle = make(tmp_path, monkeypatch)
    add_write_line(bundle, "false")
    options = WebOptions(non_interactive=True, secret_action="keep",
                         config_file=config_file(tmp_path, 'port = 9000\nauth = "basic"\nwrite = false\n'))
    assert reconf(bundle, options)[0] == 0, capsys.readouterr().err
    assert "write" not in toml_of(bundle) and toml_of(bundle)["port"] == 9000


def test_an_interactive_repair_of_a_broken_file_asks_every_question(tmp_path, monkeypatch, capsys):
    bundle = make(tmp_path, monkeypatch)
    toml_path(bundle).write_text("not = [toml")
    rc, io = reconf(bundle, WebOptions(), io=ScriptIO(answers=["", "", "2", "1"]))
    assert rc == 0, capsys.readouterr().err
    assert len(io.asked) >= 3
    assert "write" not in toml_of(bundle)


@pytest.mark.parametrize("how", ["key_dir_gone", "manifest_corrupt", "ops_toml_unreadable"])
def test_disable_stops_the_web_even_when_the_keys_or_the_config_cannot_be_read(
        tmp_path, monkeypatch, capsys, how):
    bundle = make(tmp_path, monkeypatch)
    if how == "key_dir_gone":
        shutil.rmtree(key_dir(bundle.root))
    elif how == "manifest_corrupt":
        (key_dir(bundle.root) / ".ready").write_text("{broken")
    else:
        toml_path(bundle).chmod(0o666)
    monkeypatch.setattr("agentic_fx.ops_setup.stages.OpsSetup", lambda _root: bundle.setup)
    assert run_ops_command(bundle.root, "disable", "web") == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "web: disabled" and captured.err == ""
    assert read_stage(bundle.root, "web")["stage"] == "disabled"
    assert any(c[0] == "stop" for c in bundle.systemd.calls)


@pytest.mark.parametrize("state, reason", [("true-write", "write_removed"),
                                           ("switch-left", "write_switch_pending")])
def test_enable_with_new_settings_is_refused_before_the_file_is_rewritten(
        tmp_path, monkeypatch, state, reason):
    # disable の後の enable は設定を書き直せる。write の行を黙って落とすと書込み用の鍵が残る
    bundle = make(tmp_path, monkeypatch)
    assert bundle.setup.disable("web").stage == "disabled"
    bundle.systemd.calls.clear()
    if state == "true-write":
        add_write_line(bundle)
    else:
        put_recovery_file(bundle)
    before = world(bundle)
    options = WebOptions(non_interactive=True, secret_action="keep",
                         config_file=config_file(tmp_path, 'port = 9000\nauth = "basic"\n'))
    result = interactive_enable(bundle.root, "web", io=ScriptIO(tty=False), options=options,
                                setup_factory=lambda _r: bundle.setup, probe_runner=lambda _f: (0, ""),
                                candidates=lambda: CANDIDATES)
    assert (result.rc, result.reason_code) == (1, reason)
    assert world(bundle) == before


@pytest.mark.parametrize("interactive", [False, True])
def test_a_refusal_leaves_the_files_a_death_left_in_place(tmp_path, monkeypatch, capsys, interactive):
    bundle = make(tmp_path, monkeypatch)
    add_write_line(bundle)
    left = bundle.xdg / "secret" / (".web.password." + "a" * 32 + ".tmp")
    left.write_text("x")
    left.chmod(0o600)
    before = world(bundle)
    if interactive:
        result = enable(bundle)
    else:
        result, _ = reconf(bundle, WebOptions())
    assert (result.rc if interactive else result) == 1 and left.exists() and world(bundle) == before


def test_disabling_a_never_enabled_web_is_still_refused_while_a_switch_is_left(tmp_path, monkeypatch):
    bundle = make_bundle(tmp_path, monkeypatch, enable_web=False, web_values=BASIC)
    put_recovery_file(bundle)
    before = world(bundle)
    with pytest.raises(InvalidState) as caught:
        bundle.setup.disable("web")
    assert caught.value.reason == "write_switch_pending" and world(bundle) == before


@pytest.mark.parametrize("shape", ["switch-stopped", "switch-configured", "recovery-never-enabled",
                                   "recovery-disabled"])
def test_a_switch_that_also_left_its_marker_is_refused_and_reported(tmp_path, monkeypatch, capsys, shape):
    # 旧い版の切替は、途中の記録を書いてから afx を止める marker を置き、marker を消してから記録を消す
    if shape == "recovery-never-enabled":
        bundle = make_bundle(tmp_path, monkeypatch, enable_web=False, web_values=BASIC)
    else:
        bundle = make(tmp_path, monkeypatch)
    if shape == "recovery-disabled":
        assert bundle.setup.disable("web").stage == "disabled"
    if shape.startswith("recovery"):
        put_recovery_file(bundle)
    else:
        put_stage_leftover(bundle, shape.removeprefix("switch-"))
    bundle.setup._place_marker("web")
    bundle.systemd.calls.clear()
    before = world(bundle)
    for call in (lambda: bundle.setup.enable("web"), lambda: bundle.setup.disable("web"),
                 lambda: bundle.setup.enable("bot")):
        with pytest.raises(InvalidState) as caught:
            call()
        assert caught.value.reason == "write_switch_pending"
    assert enable(bundle).rc == 1
    assert reconf(bundle, WebOptions())[0] == 1
    assert world(bundle) == before and bundle.systemd.calls == []
    capsys.readouterr()
    monkeypatch.setattr("agentic_fx.ops_setup.stages.OpsSetup", lambda _root: bundle.setup)
    assert run_ops_command(bundle.root, "status", "web") == 0
    assert " write_switch=leftover" in capsys.readouterr().out
