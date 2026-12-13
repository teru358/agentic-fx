"""実物の bridge の FastAPI app に偽の MT5 を差して起動する (bridge 側の venv で動かす)。

使い方: python harness.py <bridge dir> <port> <state dir>。`<state dir>/calls` に native 呼出しの数を
追記し、`<state dir>/release` ができるまで `copy_rates_range` は返らない。
"""
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

bridge_dir, port, state = sys.argv[1], int(sys.argv[2]), Path(sys.argv[3])
sys.path.insert(0, bridge_dir)
import uvicorn  # noqa: E402

import bridge_metrics  # noqa: E402
import server  # noqa: E402
from mt5_client import Mt5Client  # noqa: E402

NOW = datetime(2026, 6, 30, 12, tzinfo=timezone.utc)


class FakeMt5:
    TIMEFRAME_M15 = 15

    def copy_rates_range(self, symbol, tf, a, b):
        with open(state / "calls", "a") as f:
            f.write("x\n")
        while not (state / "release").exists():
            threading.Event().wait(0.05)
        return []

    def last_error(self):
        return (1, "fake")

    def symbol_select(self, symbol, enable):
        return True


client = Mt5Client.__new__(Mt5Client)
client._lock = threading.Lock()
client._mt5 = FakeMt5()
client._connected = True
client._now = lambda: NOW
stamp = NOW.timestamp()
client._last_measure_attempt_at = stamp
client._measured_at = stamp
client._measured_offset_sec = 10800
client._match_streak = 3
server._settings = SimpleNamespace(auth_required=False, api_key="", mt5_server="s", mt5_login=1)
server._client = client
server._runtime = SimpleNamespace(dry_run=True, soft_halted=False, is_hard_halted=False,
                                  accepts_new_orders=True)
bridge_metrics.history_slot = bridge_metrics.HistorySlot()
(state / "ready").write_text("1")
uvicorn.run(server.app, host="127.0.0.1", port=port, log_level="warning", lifespan="off")
