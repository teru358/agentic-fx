"""起動時の enroll marker 契約: marker があれば manifest を読む前に固定 reason と専用終了コードで止まる。"""
from __future__ import annotations
from agentic_fx.config import load_settings as _build_app_settings

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from agentic_fx.ops.keys import initialize, key_dir
from agentic_fx.service import build_app, run_init, run_service
from agentic_fx.store.enroll_marker import (
    EXIT_ENROLL_IN_PROGRESS, EnrollInProgress, enroll_marker_path,
)
from agentic_fx.store.setup_marker import EXIT_SETUP_IN_PROGRESS, setup_marker_path
from agentic_fx.store.instance_lock import InstanceAlreadyRunning, acquire_instance_lock

_REPO = Path(__file__).resolve().parents[1]


def _init(root: Path) -> None:
    (root / "config").mkdir(parents=True)
    example = (_REPO / "config" / "settings.yaml.example").read_text(encoding="utf-8")
    (root / "config" / "settings.yaml.example").write_text(example)
    with patch("agentic_fx.service.PriceProvider") as provider, \
         patch("agentic_fx.service._check_llama_swap"):
        provider.return_value.healthcheck.return_value = "yfinance"
        assert run_init(root) == 0
    # 判定が抜けて daemon が起動しても実 llama-swap / bridge に届かないよう、空き loopback port へ向ける。
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    settings = root / "config" / "settings.yaml"
    text = settings.read_text(encoding="utf-8")
    for real in ("http://localhost:8080", "http://localhost:8812"):
        assert real in text
        text = text.replace(real, f"http://127.0.0.1:{port}")
    settings.write_text(text, encoding="utf-8")


def _place_marker(root: Path) -> Path:
    path = enroll_marker_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"feature": "bot", "started_at": "2026-10-10T00:00:00Z"}))
    return path


def _place_setup_marker(root: Path) -> Path:
    path = setup_marker_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"broken content is still a marker")
    return path


def _sealed_key_dir(root: Path, home: Path, monkeypatch) -> Path:
    # 鍵 dir を誰も読めない権限にする。起動経路が manifest に触れれば例外になる。
    monkeypatch.setenv("HOME", str(home))
    directory = key_dir(root)
    initialize(directory, root=root)
    directory.chmod(0o000)
    return directory


def test_exit_code_is_distinct_from_existing_service_codes():
    # 既存の終了コードは 0 / 1 / 2 (未初期化)。systemd の RestartPreventExitStatus で区別できる値にする。
    assert EXIT_ENROLL_IN_PROGRESS == 75
    assert EXIT_ENROLL_IN_PROGRESS not in {0, 1, 2}
    assert EXIT_SETUP_IN_PROGRESS == 76


@pytest.mark.parametrize(("version", "code", "guidance"), [
    (6, "settings_schema_old", "afx init"),
    (11, "settings_schema_new", "afx を更新"),
])
def test_run_service_stops_on_schema_mismatch_before_building(
        tmp_path, monkeypatch, capsys, version, code, guidance):
    from agentic_fx import service
    root = tmp_path / "instance"
    (root / "config").mkdir(parents=True)
    example = (_REPO / "config/settings.yaml.example").read_text(encoding="utf-8")
    (root / "config/settings.yaml").write_text(
        example.replace("schema_version: 10", f"schema_version: {version}", 1), encoding="utf-8")
    monkeypatch.setattr(service, "ensure_initialized", lambda _root: None)
    monkeypatch.setattr(service, "load_env_file", lambda _path: None)
    monkeypatch.setattr(service, "build_app", lambda *a, **k: pytest.fail("build_app called"))
    assert service.run_service(root) == 78
    captured = capsys.readouterr()
    assert captured.err.startswith(f"afx: {code}:")
    assert guidance in captured.err


def test_run_service_passes_the_validated_settings_snapshot_to_build_app(
        tmp_path, monkeypatch):
    from agentic_fx import service
    from agentic_fx.config import Settings
    root = tmp_path / "instance"
    (root / "config").mkdir(parents=True)
    example = (_REPO / "config/settings.yaml.example").read_text(encoding="utf-8")
    (root / "config/settings.yaml").write_text(example, encoding="utf-8")
    monkeypatch.setattr(service, "ensure_initialized", lambda _root: None)
    monkeypatch.setattr(service, "load_env_file", lambda _path: None)
    monkeypatch.setattr(service, "setup_technical_logging", lambda *a, **k: None)
    monkeypatch.setattr(service, "warn_surplus_pair_rules", lambda _settings: None)
    observed = {}

    class StopBuild(Exception):
        pass

    def capture(_root, *, settings, **_kwargs):
        observed["settings"] = settings
        raise StopBuild

    monkeypatch.setattr(service, "build_app", capture)
    with pytest.raises(StopBuild):
        service.run_service(root)
    assert isinstance(observed["settings"], Settings)


def test_build_app_requires_a_validated_settings_snapshot(tmp_path):
    with pytest.raises(TypeError, match="settings"):
        build_app(tmp_path)


def test_marker_path_sits_next_to_ops_stage_files(tmp_path):
    assert enroll_marker_path(tmp_path) == tmp_path / "data" / "ops" / "enroll_in_progress"


def test_build_app_with_marker_refuses_before_touching_lock_or_keys(tmp_path, monkeypatch):
    root = tmp_path / "instance"
    _init(root)
    directory = _sealed_key_dir(root, tmp_path / "home", monkeypatch)
    _place_marker(root)
    try:
        with patch("agentic_fx.service.acquire_instance_lock") as lock:
            with pytest.raises(EnrollInProgress):
                build_app(root, settings=_build_app_settings(Path(root) / "config" / "settings.yaml"))
        lock.assert_not_called()
    finally:
        directory.chmod(0o700)


def test_build_app_with_setup_marker_refuses_before_touching_lock_or_keys(tmp_path, monkeypatch):
    root = tmp_path / "instance"
    (root / "config").mkdir(parents=True)
    shutil.copy(_REPO / "config" / "settings.yaml.example", root / "config" / "settings.yaml")
    _place_setup_marker(root)
    with patch("agentic_fx.service.acquire_instance_lock") as lock:
        from agentic_fx.store.setup_marker import SetupInProgress
        with pytest.raises(SetupInProgress):
            build_app(root, settings=_build_app_settings(Path(root) / "config" / "settings.yaml"))
    lock.assert_not_called()


def test_build_app_with_marker_and_held_flock_refuses_as_enroll_in_progress(tmp_path, monkeypatch):
    root = tmp_path / "instance"
    _init(root)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    _place_marker(root)
    held = acquire_instance_lock(root / "data")
    try:
        with pytest.raises(EnrollInProgress):
            build_app(root, settings=_build_app_settings(Path(root) / "config" / "settings.yaml"))
    finally:
        held.close()


def test_marker_placed_while_flock_is_held_turns_lock_failure_into_enroll_in_progress(tmp_path, monkeypatch):
    # marker の確認と flock 取得の間に enable が marker を置いて flock を握った場合。
    root = tmp_path / "instance"
    _init(root)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    held = acquire_instance_lock(root / "data")
    import agentic_fx.service as service_module
    real = service_module.acquire_instance_lock

    def place_then_try(data_dir):
        _place_marker(root)
        return real(data_dir)

    try:
        with patch("agentic_fx.service.acquire_instance_lock", side_effect=place_then_try):
            with pytest.raises(EnrollInProgress):
                build_app(root, settings=_build_app_settings(Path(root) / "config" / "settings.yaml"))
    finally:
        held.close()


def test_marker_placed_right_after_lock_is_acquired_releases_lock_and_refuses(tmp_path, monkeypatch):
    root = tmp_path / "instance"
    _init(root)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    import agentic_fx.service as service_module
    real = service_module.acquire_instance_lock

    def lock_then_place(data_dir):
        handle = real(data_dir)
        _place_marker(root)
        return handle

    with patch("agentic_fx.service.acquire_instance_lock", side_effect=lock_then_place):
        with pytest.raises(EnrollInProgress):
            build_app(root, settings=_build_app_settings(Path(root) / "config" / "settings.yaml"))
    # 拒否した側は flock を手放している (enable 側が取得できる)。
    acquire_instance_lock(root / "data").close()


def test_setup_marker_placed_right_after_lock_releases_lock_and_refuses(tmp_path, monkeypatch):
    root = tmp_path / "instance"
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    import agentic_fx.service as service_module
    real = service_module.acquire_instance_lock

    def lock_then_place(data_dir):
        handle = real(data_dir)
        _place_setup_marker(root)
        return handle

    from agentic_fx.store.setup_marker import SetupInProgress
    with patch("agentic_fx.service.acquire_instance_lock", side_effect=lock_then_place):
        with pytest.raises(SetupInProgress):
            service_module._acquire_lock_unless_enrolling(root)
    acquire_instance_lock(root / "data").close()


def test_without_marker_held_flock_keeps_the_existing_failure(tmp_path, monkeypatch):
    root = tmp_path / "instance"
    _init(root)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    held = acquire_instance_lock(root / "data")
    try:
        with pytest.raises(InstanceAlreadyRunning):
            build_app(root, settings=_build_app_settings(Path(root) / "config" / "settings.yaml"))
    finally:
        held.close()


def test_run_service_with_marker_returns_75_and_writes_one_reason_line(tmp_path, monkeypatch, capsys):
    root = tmp_path / "instance"
    _init(root)
    directory = _sealed_key_dir(root, tmp_path / "home", monkeypatch)
    _place_marker(root)
    capsys.readouterr()
    try:
        # 判定が抜けた場合に daemon が待ち続けないよう、停止済みの event を渡す。
        stopped = threading.Event()
        stopped.set()
        assert run_service(root, daemon=True, _stop_event=stopped) == EXIT_ENROLL_IN_PROGRESS
    finally:
        directory.chmod(0o700)
    err = capsys.readouterr().err
    assert err.splitlines() == ["afx: enroll_in_progress"]


@pytest.mark.parametrize("settings", [b"", b"not: [valid", b"schema_version: old\n"])
def test_setup_marker_stops_before_initialization_env_or_settings(tmp_path, monkeypatch, capsys, settings):
    root = tmp_path / "instance"
    (root / "config").mkdir(parents=True)
    (root / "config" / "settings.yaml").write_bytes(settings)
    _place_setup_marker(root)
    calls: list[str] = []
    monkeypatch.setattr("agentic_fx.service.ensure_initialized", lambda _root: calls.append("init"))
    monkeypatch.setattr("agentic_fx.service.load_env_file", lambda _path: calls.append("env"))
    monkeypatch.setattr("agentic_fx.service.load_settings", lambda _path: calls.append("settings"))

    assert run_service(root, daemon=True) == EXIT_SETUP_IN_PROGRESS
    assert calls == []
    assert capsys.readouterr().err.splitlines() == ["afx: setup_in_progress"]


def test_setup_marker_metadata_permission_error_stops_before_initialization_env_or_settings(
        tmp_path, monkeypatch, capsys):
    import agentic_fx.store.setup_marker as setup_marker

    calls: list[str] = []
    monkeypatch.setattr(setup_marker.os, "lstat", lambda _path: (_ for _ in ()).throw(PermissionError()))
    monkeypatch.setattr("agentic_fx.service.ensure_initialized", lambda _root: calls.append("init"))
    monkeypatch.setattr("agentic_fx.service.load_env_file", lambda _path: calls.append("env"))
    monkeypatch.setattr("agentic_fx.service.load_settings", lambda _path: calls.append("settings"))

    assert run_service(tmp_path, daemon=True) == EXIT_SETUP_IN_PROGRESS
    assert calls == []
    assert capsys.readouterr().err.splitlines() == ["afx: setup_in_progress"]


def test_enroll_marker_precedes_setup_marker(tmp_path, capsys):
    _place_marker(tmp_path)
    _place_setup_marker(tmp_path)
    assert run_service(tmp_path, daemon=True) == EXIT_ENROLL_IN_PROGRESS
    assert capsys.readouterr().err.splitlines() == ["afx: enroll_in_progress"]


def test_real_afx_process_with_marker_exits_75_with_one_stderr_line(tmp_path):
    root = tmp_path / "instance"
    _init(root)
    home = tmp_path / "home"
    home.mkdir()
    with patch.dict(os.environ, {"HOME": str(home)}):
        directory = key_dir(root)
        initialize(directory, root=root)
    directory.chmod(0o000)
    _place_marker(root)
    try:
        child = subprocess.run(
            [sys.executable, "-c",
             "import resource, sys; resource.setrlimit(resource.RLIMIT_CORE, (0, 0));"
             "from agentic_fx.entry import main; sys.exit(main(['--daemon']))"],
            cwd=root, capture_output=True, text=True, timeout=60,
            env={**os.environ, "HOME": str(home)})
    finally:
        directory.chmod(0o700)
    assert child.returncode == 75, child.stderr
    assert child.stderr.splitlines() == ["afx: enroll_in_progress"]


def test_refusal_after_lock_releases_lock_while_the_error_is_still_held(tmp_path, monkeypatch):
    root = tmp_path / "instance"
    _init(root)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    import agentic_fx.service as service_module
    real = service_module.acquire_instance_lock

    def lock_then_place(data_dir):
        handle = real(data_dir)
        _place_marker(root)
        return handle

    with patch("agentic_fx.service.acquire_instance_lock", side_effect=lock_then_place):
        with pytest.raises(EnrollInProgress) as caught:
            build_app(root, settings=_build_app_settings(Path(root) / "config" / "settings.yaml"))
    # 例外 (traceback が frame を掴む) が生きている間も flock は閉じられている。
    assert caught.value is not None
    acquire_instance_lock(root / "data").close()


@pytest.mark.parametrize("kind", ["empty", "garbage", "dangling_symlink", "directory"])
def test_marker_in_any_form_refuses_start(tmp_path, monkeypatch, kind):
    from agentic_fx.store.enroll_marker import enroll_marker_present

    root = tmp_path / "instance"
    path = enroll_marker_path(root)
    path.parent.mkdir(parents=True)
    if kind == "empty":
        path.write_bytes(b"")
    elif kind == "garbage":
        path.write_bytes(b"\x00not json")
    elif kind == "dangling_symlink":
        path.symlink_to(tmp_path / "missing")
    else:
        path.mkdir()

    assert enroll_marker_present(root)


def test_run_service_rejects_invalid_utf8_settings(tmp_path, monkeypatch, capsys):
    from agentic_fx import service
    root = tmp_path / "instance"
    (root / "config").mkdir(parents=True)
    (root / "config/settings.yaml").write_bytes(b"\xff")
    monkeypatch.setattr(service, "ensure_initialized", lambda _root: None)
    monkeypatch.setattr(service, "load_env_file", lambda _path: None)
    monkeypatch.setattr(service, "build_app", lambda *a, **k: pytest.fail("build_app called"))
    assert service.run_service(root) == 78
    assert "afx: settings_invalid:" in capsys.readouterr().err
