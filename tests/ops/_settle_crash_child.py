"""起動時の印の収束 (LATCH) の途中で process を落とす子。

usage: _settle_crash_child.py <app_state.json> <point>
point: before_save (確定の保存の前) / after_save (保存の後・印の削除の前) /
after_unlink (印の削除の直後・activity の前)
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from agentic_fx import service
from agentic_fx.activity import ActivityLog
from agentic_fx.core.paper_dd import DDPolicy
from agentic_fx.store.state import StateStore


def main() -> int:
    path, point = Path(sys.argv[1]), sys.argv[2]
    store = StateStore(path, must_exist=True)
    if point == "before_save":
        store.save = lambda *a, **k: os._exit(17)
    elif point == "after_save":
        store._remove_marker = lambda *a, **k: os._exit(17)
    elif point == "after_unlink":
        original = store._remove_marker

        def remove_then_die(*a, **k):
            original(*a, **k)
            os._exit(17)

        store._remove_marker = remove_then_die
    service._settle_kill_switch(store, ActivityLog(path.parent / "child.log"),
                                DDPolicy.LATCH)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
