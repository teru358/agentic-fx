"""agentic_fx の worker subprocess が共有する資源上限。

plugin worker と gate の pytest worker が同じ thread 数の上限を使うための 1 箇所。
import 時に numpy / pandas を読まない。
"""
from __future__ import annotations

import resource

#: 起動の直前の機全体の thread 数に足す余裕
NPROC_HEADROOM = 1024
LOADAVG_PATH = "/proc/loadavg"


def nproc_limit() -> int | None:
    """worker を起こす直前に親が読む RLIMIT_NPROC の値。掛けないときは None。

    この上限は利用者全体の thread 数で数えるので、固定値にはせず、それ以上である
    機全体の thread 数 (loadavg の 4 番目の欄の `/` の右) に余裕を足す。"""
    try:
        with open(LOADAVG_PATH, encoding="ascii") as f:
            total = int(f.read().split()[3].split("/")[1])
    except (OSError, ValueError, IndexError):
        total = 0
    if total <= 0:
        return None  # 数を読めないことを、plugin を起こせない理由にはしない
    limit = total + NPROC_HEADROOM
    hard = resource.getrlimit(resource.RLIMIT_NPROC)[1]
    return limit if hard == resource.RLIM_INFINITY else min(limit, hard)


__all__ = ["LOADAVG_PATH", "NPROC_HEADROOM", "nproc_limit"]
