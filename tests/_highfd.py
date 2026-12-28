"""fd を 1024 以上の番号へ複製する (`select.select` が扱えない番号での動きの試験用)。"""
from __future__ import annotations

import fcntl
import resource
from contextlib import contextmanager
from typing import Iterator

import pytest

HIGH_FD = 1100


@contextmanager
def high_fd_limit() -> Iterator[None]:
    """HIGH_FD 以上の fd を作れる状態にする。

    soft の RLIMIT_NOFILE が足りなければ hard の範囲で上げ、抜けるときに必ず戻す。"""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    need = HIGH_FD + 16
    raised = soft != resource.RLIM_INFINITY and soft < need
    if raised:
        if hard != resource.RLIM_INFINITY and hard < need:
            pytest.fail(f"RLIMIT_NOFILE の hard 上限 {hard} では fd {HIGH_FD} を作れない")
        resource.setrlimit(resource.RLIMIT_NOFILE, (need, hard))
    try:
        yield
    finally:
        if raised:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def dup_high(fd: int) -> int:
    """fd を HIGH_FD 以上へ複製する。閉じるのは呼び出し側。"""
    return fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, HIGH_FD)
