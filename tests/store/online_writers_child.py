"""別 process の書き手 (取込と並べる test 用): 実物の trade_event_sink・待たない接続・5 秒待つ接続。

使い方: python -m tests.store.online_writers_child <db> <止める合図の file> <結果の json>
準備ができたら標準出力に ready を出し、合図の file ができたら止めて結果を書く。"""
from __future__ import annotations

import json
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from agentic_fx.ops.trade_event_sink import TradeEventSink
from agentic_fx.store import alert_state
from agentic_fx.store.db import connect

EVENT = {"state": "placed", "pair": "USDJPY", "side": "long", "entry_type": "market",
         "qty": "1000", "price": "150.123", "sl": "149.5", "tp": None, "origin_code": "cron",
         "mode": "paper", "state_mode": "learning", "reason_code": None}


def main() -> int:
    db, stop_file, out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
    stop = threading.Event()
    result: dict = {}

    def now():
        return datetime.now(timezone.utc)

    def events():
        sink = TradeEventSink(db, wall_clock=now, busy_retry_sec=1.0)
        sink.start()
        n = 0
        while not stop.is_set():
            n += 1
            sink.submit("order_state_changed", f"order:{n}", EVENT)
            stop.wait(0.01)
        sink.stop()
        result["events"] = {"submitted": n, "counters": sink.counters()}

    def writer(name, busy_ms):
        conn = connect(db)
        conn.execute(f"PRAGMA busy_timeout={busy_ms}")
        attempts = failures = 0
        longest = 0.0
        while not stop.is_set():
            began = time.monotonic()
            attempts += 1
            try:
                alert_state.set(conn, alert_state.DAILY_REPORT_KEY, json.dumps({"n": attempts}),
                                now=now())
            except sqlite3.OperationalError:
                failures += 1
                if conn.in_transaction:
                    conn.rollback()
            longest = max(longest, time.monotonic() - began)
            stop.wait(0.02)
        conn.close()
        result[name] = {"attempts": attempts, "failures": failures, "longest": longest}

    threads = [threading.Thread(target=events), threading.Thread(target=writer, args=("nowait", 0)),
               threading.Thread(target=writer, args=("wait5", 5000))]
    for t in threads:
        t.start()
    print("ready", flush=True)
    while not stop_file.exists():
        time.sleep(0.02)
    stop.set()
    for t in threads:
        t.join()
    conn = connect(db)
    result["events"]["stored"] = conn.execute(
        "SELECT COUNT(*) FROM ops_events WHERE code='order_state_changed'").fetchone()[0]
    conn.close()
    out.write_text(json.dumps(result), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
