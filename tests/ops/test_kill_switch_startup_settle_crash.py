"""起動時の印の収束 (LATCH) が途中で落ちても、次の起動で同じ結果になる。

子 process を保存前・保存後で印の削除前・削除直後で os._exit させ、親で同じ収束を
もう一度走らせる。世代は必要なときに 1 回だけ進み、印は残らない。
"""
from __future__ import annotations

import resource
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from agentic_fx import service
from agentic_fx.activity import ActivityLog
from agentic_fx.core.paper_dd import DDPolicy
from agentic_fx.store.state import StateStore

CHILD = Path(__file__).with_name("_settle_crash_child.py")


def _crash(path: Path, point: str) -> None:
    result = subprocess.run(
        [sys.executable, str(CHILD), str(path), point],
        capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
        preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_CORE, (0, 0)))
    assert result.returncode == 17, result.stderr[-2000:]


def _seed(tmp_path: Path, *, file_latched: bool) -> tuple[StateStore, int]:
    store = StateStore(tmp_path / "app_state.json")
    store.update(initialized=True, kill_switch_latched=True)
    generation = store.load().kill_switch_generation
    store._write_marker(generation)
    if not file_latched:
        store.save(replace(store._load_unlocked(), kill_switch_latched=False))
    return store, generation


@pytest.mark.parametrize("file_latched", [True, False])
@pytest.mark.parametrize("point,saved,marker_left", [
    ("before_save", False, True), ("after_save", True, True),
    ("after_unlink", True, False)])
def test_a_crash_inside_the_startup_settle_is_finished_by_the_next_startup(
        tmp_path, file_latched, point, saved, marker_left):
    store, generation = _seed(tmp_path, file_latched=file_latched)
    _crash(store._path, point)
    # 落ちた直後の状態: 保存前は元のまま、それ以降は確定済み。印は削除前だけ残る。
    needs_bump = not file_latched
    raised = generation + 1 if needs_bump else generation
    assert store._load_unlocked().kill_switch_generation == (raised if saved
                                                             else generation)
    assert (store.reconcile_marker() is not None) is marker_left
    assert store.load().kill_switch_latched is True  # 取引は止まったまま

    service._settle_kill_switch(store, ActivityLog(tmp_path / "a.log"), DDPolicy.LATCH)
    final = store.load()
    assert final.kill_switch_latched is True
    assert final.kill_switch_generation == raised
    assert store.reconcile_marker() is None
    # もう一度起動しても世代は動かない
    service._settle_kill_switch(store, ActivityLog(tmp_path / "a.log"), DDPolicy.LATCH)
    assert store.load().kill_switch_generation == raised
