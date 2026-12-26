"""thread 数の上限を、`/proc/loadavg` を読めない process でも掛ける。"""
from __future__ import annotations

import resource

import pytest

from agentic_fx.core import worker_limits


@pytest.fixture
def fake_proc(monkeypatch, tmp_path):
    path = tmp_path / "loadavg"
    path.write_text("0.00 0.00 0.00 1/700 12345\n")
    monkeypatch.setattr(worker_limits, "LOADAVG_PATH", str(path))
    monkeypatch.setattr(worker_limits, "_remembered_total", None)
    monkeypatch.setattr(worker_limits.resource, "getrlimit",
                        lambda _r: (resource.RLIM_INFINITY, resource.RLIM_INFINITY))
    return path


def test_the_remembered_total_is_used_when_loadavg_is_unreadable(fake_proc):
    worker_limits.remember_thread_total()
    fake_proc.unlink()

    assert worker_limits.nproc_limit() == 700 + worker_limits.NPROC_HEADROOM


def test_a_readable_loadavg_wins_over_the_remembered_total(fake_proc):
    worker_limits.remember_thread_total()
    fake_proc.write_text("0.00 0.00 0.00 1/900 12345\n")

    assert worker_limits.nproc_limit() == 900 + worker_limits.NPROC_HEADROOM


def test_nothing_readable_and_nothing_remembered_means_no_limit(fake_proc):
    fake_proc.unlink()
    worker_limits.remember_thread_total()

    assert worker_limits.nproc_limit() is None
