"""手動の同期どうし・同期と取込・同期と時刻修復の排他 (実 process)。"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentic_fx.backtest import cli, time_repair
from agentic_fx.store.db import connect
from agentic_fx.store.history_fetch_lock import HistoryFetchBusy, history_fetch_lock
from agentic_fx.store.instance_lock import acquire_instance_lock
from tests.backtest.test_history_sync_cli import (  # noqa: F401  (autouse の fixture を取り込む)
    _args, _resolve_takes_root, _seeded_root)

REPO = Path(__file__).resolve().parents[2]


def _child(root, tag, gate, stderr_path):
    return subprocess.Popen(
        [sys.executable, "-m", "tests.backtest.history_sync_child", str(root), tag, str(gate)],
        cwd=REPO, stdout=subprocess.DEVNULL, stderr=open(stderr_path, "w"))


def _wait_for(predicate, timeout=60.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_two_syncs_started_together_run_one_after_the_other_and_neither_run_is_interrupted(tmp_path):
    root = _seeded_root(tmp_path)
    gate = tmp_path / "gate"
    gate.mkdir()
    err_a, err_b = tmp_path / "a.err", tmp_path / "b.err"
    a = _child(root, "a", gate, err_a)
    b = None
    try:
        assert _wait_for(lambda: (gate / "a.running").exists())      # A が取得を始めた
        b = _child(root, "b", gate, err_b)
        assert _wait_for(lambda: "最長" in err_b.read_text(encoding="utf-8"))   # B は待ち始めの 1 行を出す
        time.sleep(0.5)
        assert not (gate / "b.running").exists()                      # A が持つ間、B は取得に入らない
        (gate / "a.go").write_text("1")
        assert a.wait(timeout=120) == 0
        assert _wait_for(lambda: (gate / "b.running").exists())       # A が終わって B が入る
        (gate / "b.go").write_text("1")
        assert b.wait(timeout=120) == 0
    finally:
        for proc in (a, b):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=30)
    conn = connect(root / "data" / "agentic.db")
    try:
        statuses = [r[0] for r in conn.execute("SELECT status FROM history_sync_runs")]
    finally:
        conn.close()
    assert len(statuses) == 2 and "interrupted" not in statuses and "running" not in statuses


def test_a_sync_that_is_killed_leaves_no_lock_and_the_next_one_marks_its_run_interrupted(tmp_path):
    root = _seeded_root(tmp_path)
    gate = tmp_path / "gate"
    gate.mkdir()
    a = _child(root, "a", gate, tmp_path / "a.err")
    try:
        assert _wait_for(lambda: (gate / "a.running").exists())
        with pytest.raises(HistoryFetchBusy):
            with history_fetch_lock(root / "data"):
                pass
        os.kill(a.pid, signal.SIGKILL)
        a.wait(timeout=30)
    finally:
        if a.poll() is None:
            a.kill()
            a.wait(timeout=30)
    with history_fetch_lock(root / "data"):                          # 落ちた process の lock は残らない
        pass
    (gate / "b.go").write_text("1")
    b = _child(root, "b", gate, tmp_path / "b.err")
    try:
        assert b.wait(timeout=120) == 0
    finally:
        if b.poll() is None:
            b.kill()
            b.wait(timeout=30)
    conn = connect(root / "data" / "agentic.db")
    try:
        statuses = sorted(r[0] for r in conn.execute("SELECT status FROM history_sync_runs"))
    finally:
        conn.close()
    assert len(statuses) == 2 and statuses.count("interrupted") == 1 and "running" not in statuses


def test_a_sync_that_cannot_get_the_lock_in_time_ends_with_history_fetch_busy(
        tmp_path, monkeypatch, capsys):
    root = _seeded_root(tmp_path)
    monkeypatch.setattr(cli, "ensure_initialized", lambda _r: None)
    monkeypatch.setattr("agentic_fx.backtest.history_sync_cli.MANUAL_WAIT_SEC", 0.3)
    with history_fetch_lock(root / "data"):
        rc = cli.dispatch(_args("sync"), root)
    err = capsys.readouterr().err
    assert rc == 1 and "history_fetch_busy" in err and "最長" in err
    conn = connect(root / "data" / "agentic.db")
    try:
        assert conn.execute("SELECT COUNT(*) FROM history_sync_runs").fetchone()[0] == 0
    finally:
        conn.close()


def test_an_mt5_import_waits_for_a_running_sync_but_a_dukascopy_import_does_not(
        tmp_path, monkeypatch, capsys):
    from tests.backtest.test_history_sync_cli import IMPORT_ARGV
    root = _seeded_root(tmp_path)
    monkeypatch.setattr(cli, "ensure_initialized", lambda _r: None)
    monkeypatch.setattr("agentic_fx.backtest.history_sync_cli.MANUAL_WAIT_SEC", 0.3)
    monkeypatch.setattr(cli, "_history_import", lambda conn, settings, args, **kw: 0)
    with history_fetch_lock(root / "data"):
        assert cli.dispatch(_args(*IMPORT_ARGV, "--source", "mt5"), root) == 1
        assert "history_fetch_busy" in capsys.readouterr().err
        assert cli.dispatch(_args(*IMPORT_ARGV, "--source", "dukascopy"), root) == 0


def test_resolve_does_not_take_the_fetch_lock(tmp_path, monkeypatch, capsys):
    from tests.backtest.test_history_sync_cli import _populate, _root
    root = _root(tmp_path)
    _populate(root)
    monkeypatch.setattr(cli, "ensure_initialized", lambda _r: None)
    with history_fetch_lock(root / "data"):
        rc = cli.dispatch(_args("conflicts", "resolve", "1", "--action", "keep-existing",
                                "--reason", "x"), root)
    assert rc == 0


# ---- repair-time --apply -----------------------------------------------------------

def _apply_args(tmp_path):
    plan = tmp_path / "plan.json"
    plan.write_text('{"bridge_check": {"windows": ' + str([0] * 24) + '}}', encoding="utf-8")
    return SimpleNamespace(apply=True, out=None, plan=plan, confirm="x")


def _spy_apply(monkeypatch):
    calls = []
    monkeypatch.setattr(time_repair, "apply_plan", lambda *a, **kw: calls.append(1))
    return calls


def test_repair_apply_is_refused_while_a_sync_or_an_mt5_import_holds_the_fetch_lock(
        tmp_path, monkeypatch):
    root = _seeded_root(tmp_path)
    calls = _spy_apply(monkeypatch)
    with history_fetch_lock(root / "data"):
        with pytest.raises(time_repair.RepairError) as err:
            cli._history_repair_time(None, _apply_args(tmp_path), root, None)
    assert err.value.exit_code == 1 and "history_fetch_busy" in str(err.value)
    assert calls == []
    acquire_instance_lock(root / "data").close()                      # instance lock も残さない
    cli._history_repair_time(None, _apply_args(tmp_path), root, None)  # 空いていれば進む
    assert calls == [1]
    with history_fetch_lock(root / "data"):                            # 終わった後は fetch lock も残らない
        pass


def test_repair_apply_is_refused_while_the_daemon_holds_the_instance_lock(tmp_path, monkeypatch):
    root = _seeded_root(tmp_path)
    calls = _spy_apply(monkeypatch)
    holder = acquire_instance_lock(root / "data")
    try:
        with pytest.raises(time_repair.RepairError) as err:
            cli._history_repair_time(None, _apply_args(tmp_path), root, None)
    finally:
        holder.close()
    assert err.value.exit_code == 1 and calls == []


def test_a_sync_cannot_start_while_a_repair_holds_the_fetch_lock(tmp_path, monkeypatch, capsys):
    root = _seeded_root(tmp_path)
    monkeypatch.setattr(cli, "ensure_initialized", lambda _r: None)
    monkeypatch.setattr("agentic_fx.backtest.history_sync_cli.MANUAL_WAIT_SEC", 0.3)
    seen = []

    def apply_plan(*a, **kw):
        seen.append(cli.dispatch(_args("sync"), root))
    monkeypatch.setattr(time_repair, "apply_plan", apply_plan)
    cli._history_repair_time(None, _apply_args(tmp_path), root, None)
    assert seen == [1] and "history_fetch_busy" in capsys.readouterr().err
