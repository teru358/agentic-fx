"""agentic_fx の worker subprocess が共有する資源上限。

plugin worker と gate の pytest worker が同じ thread 数の上限を使うための 1 箇所。
import 時に numpy / pandas を読まない。
"""
from __future__ import annotations

import resource

#: 起動の直前の機全体の thread 数に足す余裕
NPROC_HEADROOM = 1024
LOADAVG_PATH = "/proc/loadavg"


#: `remember_thread_total()` が覚えた機全体の thread 数
_remembered_total: int | None = None


def _read_thread_total() -> int | None:
    """機全体の thread 数 (loadavg の 4 番目の欄の `/` の右)。読めなければ None。"""
    try:
        with open(LOADAVG_PATH, encoding="ascii") as f:
            total = int(f.read().split()[3].split("/")[1])
    except (OSError, ValueError, IndexError):
        return None
    return total if total > 0 else None


def remember_thread_total() -> None:
    """この後で `/proc` を読めなくなる process が、隔離を掛ける前に 1 度呼ぶ。"""
    global _remembered_total
    _remembered_total = _read_thread_total()


def nproc_limit() -> int | None:
    """worker を起こす直前に親が読む RLIMIT_NPROC の値。掛けないときは None。

    この上限は利用者全体の thread 数で数えるので、固定値にはせず、それ以上である
    機全体の thread 数に余裕を足す。今の値を読めないときは覚えた値を使う。"""
    total = _read_thread_total() or _remembered_total
    if total is None:
        return None  # 数を読めないことを、plugin を起こせない理由にはしない
    limit = total + NPROC_HEADROOM
    hard = resource.getrlimit(resource.RLIMIT_NPROC)[1]
    return limit if hard == resource.RLIM_INFINITY else min(limit, hard)


__all__ = ["LOADAVG_PATH", "NPROC_HEADROOM", "nproc_limit", "remember_thread_total"]
