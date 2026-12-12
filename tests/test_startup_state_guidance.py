"""起動の入口 (ensure_initialized): 状態ファイルが無い・読めないときは案内して rc 2。"""
import json
import os

import pytest

from agentic_fx.service import ensure_initialized


def _path(root):
    return root / "data" / "state" / "app_state.json"


def _write(root, text):
    path = _path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _refused(root, capsys):
    with pytest.raises(SystemExit) as caught:
        ensure_initialized(root)
    assert caught.value.code == 2
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    return captured.err


def test_a_missing_file_says_so_and_names_the_recovery_section_and_init(tmp_path, capsys):
    err = _refused(tmp_path, capsys)
    assert "状態ファイルがありません" in err
    assert "docs/operations/bot-and-killswitch.md の『状態ファイルの復旧』" in err
    assert "afx init" in err
    assert "初期化が完了していません" not in err


@pytest.mark.parametrize("content", ["{not json", "[]", '{"initialized": true}', "[" * 100_000])
def test_a_broken_file_says_so_without_a_traceback_and_without_recommending_init(
        tmp_path, capsys, content):
    _write(tmp_path, content)
    err = _refused(tmp_path, capsys)
    assert "状態ファイルが読めません" in err
    assert "『状態ファイルの復旧』" in err
    assert "afx init" not in err


@pytest.mark.skipif(os.geteuid() == 0, reason="root は権限で止まらない")
@pytest.mark.parametrize("denied", ["file", "lock"])
def test_a_permission_failure_is_told_apart_from_a_broken_file(tmp_path, capsys, denied):
    _write(tmp_path, json.dumps({"initialized": True, "kill_switch_latched": False}))
    target = _path(tmp_path)
    if denied == "lock":
        target = target.with_name(target.name + ".lock")
        target.touch()
    target.chmod(0)
    err = _refused(tmp_path, capsys)
    assert "状態ファイルが読めません (PermissionError)。" in err
    assert str(tmp_path) not in err


def test_an_uninitialised_file_keeps_the_existing_sentence_and_rc(tmp_path, capsys):
    _write(tmp_path, json.dumps({"initialized": False, "kill_switch_latched": False}))
    err = _refused(tmp_path, capsys)
    assert "初期化が完了していません。先に `uv run afx init` を実行してください。" in err


def test_an_initialised_file_passes(tmp_path):
    _write(tmp_path, json.dumps({"initialized": True, "kill_switch_latched": False}))
    ensure_initialized(tmp_path)


def test_the_guard_does_not_create_a_state_file(tmp_path, capsys):
    _refused(tmp_path, capsys)
    assert not _path(tmp_path).exists()
