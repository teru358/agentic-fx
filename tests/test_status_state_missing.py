"""offline status: 導入済みなのに状態ファイルが無いときだけ unavailable + warning 1 行。

導入前 (導入の確認記録が無い・DB だけある) と導入中 (印がある) は今のまま。
readonly で、lock も状態ファイルも作らない。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agentic_fx import status
from tests.status_support import (
    make_db, state_json, write_setup, write_setup_marker, write_state)

WARNING = "warning: kill switch の状態ファイルがありません。docs/operations/bot-and-killswitch.md の『状態ファイルの復旧』"


@pytest.fixture(autouse=True)
def _unit_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(status, "default_unit_dir", lambda: tmp_path / "unit")


def _run(root, capsys):
    rc = status.main(root, run=lambda *_a, **_k: SimpleNamespace(returncode=1, stdout=""))
    return rc, capsys.readouterr().out


def _lock(root):
    path = root / "data" / "instance.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def _state_dir(root):
    (root / "data" / "state").mkdir(parents=True, exist_ok=True)


def test_an_installed_instance_with_no_state_file_is_unavailable_with_one_warning(
        tmp_path, capsys):
    write_setup(tmp_path, "ok")
    _lock(tmp_path)
    rc, out = _run(tmp_path, capsys)
    assert "state: kill_switch=unavailable" in out
    assert out.count("warning: kill switch の状態ファイルがありません") == 1
    assert WARNING in out
    assert rc == 1


def test_the_parent_directory_missing_after_setup_is_the_same(tmp_path, capsys):
    write_setup(tmp_path, "ok")
    (tmp_path / "data" / "state" / "app_state.json").parent.mkdir(parents=True, exist_ok=True)
    _lock(tmp_path)
    _, out = _run(tmp_path, capsys)
    assert "state: kill_switch=unavailable" in out


def test_before_setup_with_only_a_database_stays_clear(tmp_path, capsys):
    make_db(tmp_path)
    _state_dir(tmp_path)
    _lock(tmp_path)
    _, out = _run(tmp_path, capsys)
    assert "state: kill_switch=clear" in out
    assert "状態ファイルがありません" not in out


def test_no_record_and_no_database_stays_clear(tmp_path, capsys):
    _state_dir(tmp_path)
    _lock(tmp_path)
    _, out = _run(tmp_path, capsys)
    assert "state: kill_switch=clear" in out and "状態ファイルがありません" not in out


def test_an_unreadable_setup_record_stays_clear(tmp_path, capsys):
    write_setup(tmp_path, "corrupt")
    _lock(tmp_path)
    _, out = _run(tmp_path, capsys)
    assert "state: kill_switch=clear" in out and "状態ファイルがありません" not in out


def test_setup_in_progress_stays_clear(tmp_path, capsys):
    write_setup(tmp_path, "ok")
    write_setup_marker(tmp_path)
    _lock(tmp_path)
    _, out = _run(tmp_path, capsys)
    assert "state: kill_switch=clear" in out and "状態ファイルがありません" not in out


def test_the_database_alone_does_not_decide_it_after_setup(tmp_path, capsys):
    write_setup(tmp_path, "ok")
    _lock(tmp_path)
    _, out = _run(tmp_path, capsys)
    assert "state: kill_switch=unavailable" in out
    make_db(tmp_path)
    _, with_db = _run(tmp_path, capsys)
    assert "state: kill_switch=unavailable" in with_db


def test_an_existing_state_file_keeps_the_existing_view(tmp_path, capsys):
    write_setup(tmp_path, "ok")
    write_state(tmp_path, state_json())
    _lock(tmp_path)
    _, out = _run(tmp_path, capsys)
    assert "state: kill_switch=clear" in out and "状態ファイルがありません" not in out


def test_it_creates_no_lock_and_no_state_file(tmp_path, capsys):
    write_setup(tmp_path, "ok")
    _lock(tmp_path)
    _run(tmp_path, capsys)
    state_dir = tmp_path / "data" / "state"
    assert not (state_dir / "app_state.json").exists()
    assert not (state_dir / "app_state.json.lock").exists()


def test_an_unknown_instance_lock_keeps_the_existing_unavailable_without_the_warning(
        tmp_path, capsys):
    write_setup(tmp_path, "ok")
    _, out = _run(tmp_path, capsys)
    assert "state: kill_switch=unavailable" in out
    assert "状態ファイルがありません" not in out


def test_a_leftover_reset_marker_does_not_hide_the_missing_file(tmp_path, capsys):
    write_setup(tmp_path, "ok")
    _state_dir(tmp_path)
    (tmp_path / "data" / "state" / "app_state.json.reset-in-progress").write_text(
        "{}", encoding="utf-8")
    _lock(tmp_path)
    rc, out = _run(tmp_path, capsys)
    assert "state: kill_switch=unavailable" in out
    assert WARNING in out
    assert rc == 1
