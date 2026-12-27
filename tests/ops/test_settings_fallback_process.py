"""本物の daemon で、設定 file が使えないときに最後に動いた設定で動く。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone

import pytest

from agentic_fx.setup import last_good
from agentic_fx.setup.settings_exchange import digest

from ._daemon import _no_core, base_env, init_root, set_settings
from .test_settings_restart_process import CHILD, state

NOW = datetime(2026, 12, 27, 3, 0, tzinfo=timezone.utc)
CANARY = "canary-value-7f3a"


@pytest.fixture
def root(tmp_path):
    return init_root(tmp_path / "d", socket_path="data/run/a.sock")


def run(root, mode):
    result = subprocess.run(
        [sys.executable, str(CHILD), str(root), mode], cwd=str(root),
        env={**base_env(), "AFX_TEST_CANARY": CANARY}, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=180, preexec_fn=_no_core)
    assert "DRIVER FAILED" not in result.stdout, result.stdout + result.stderr
    return result


def settings(root):
    return root / "config" / "settings.yaml"


def shown(result, word):
    return json.loads(next(line.split(" ", 1)[1] for line in result.stdout.splitlines()
                           if line.startswith(word + " ")))


def everything_written(root, result):
    logs = "".join(p.read_text(errors="replace") for p in (root / "logs").rglob("*") if p.is_file())
    data = "".join((root / "data" / name).read_text() for name in (last_good.MARK_NAME,)
                   if (root / "data" / name).exists())
    return result.stdout + result.stderr + logs + data


def test_a_broken_file_starts_the_last_good_settings_and_only_protects(root):
    good = settings(root).read_text()
    last_good.write_record(root, good, NOW)
    set_settings(root, alert={"consecutive_gate_reject": CANARY}, account_currency=CANARY)
    broken = settings(root).read_bytes()

    result = run(root, "fallback")

    assert result.returncode == 0, result.stdout + result.stderr
    assert shown(result, "GATES") == ["settings_fallback"] * 3
    [fault] = [f for f in shown(result, "FAULTS") if f["code"].startswith("settings_")]
    assert fault["code"] == "settings_fallback" and fault["new_trades_stopped"] is True
    assert fault["recorded_at"] == NOW.isoformat()
    assert "alert.consecutive_gate_reject" in fault["reason"]
    assert shown(result, "RELEASED") == ["ready"] * 3
    assert last_good.read_mark(root).sha256 == digest(broken)
    log = (root / "logs" / "activity.log").read_text()
    assert "保護だけを続けています" in log and "alert.consecutive_gate_reject" in log
    assert CANARY not in everything_written(root, result)


def test_a_candidate_that_fails_to_build_is_put_back_by_the_second_start(root):
    before = settings(root).read_text()
    last_good.write_record(root, before, NOW)
    assert run(root, "apply").returncode == 77
    candidate = settings(root).read_bytes()

    result = run(root, "crash")
    assert result.returncode == 1 and CANARY in result.stderr, "元の失敗を隠さない"
    assert last_good.read_mark(root).sha256 == digest(candidate)
    assert last_good.read_mark(root).reasons == (last_good.Reason("start_failed", "RuntimeError"),)
    assert settings(root).read_bytes() == candidate

    result = run(root, "settle")
    assert result.returncode == 0, result.stdout + result.stderr
    assert state(root)[0] == ("failed", "handed_off", "start_failed")
    assert settings(root).read_text() == before
    assert os.listdir(root / "config").count("settings.yaml.apply-1") == 0


def test_without_a_record_a_failing_build_leaves_no_mark(root):
    set_settings(root, alert={"consecutive_gate_reject": 7})
    assert run(root, "crash").returncode == 1
    assert last_good.read_mark(root) is None
