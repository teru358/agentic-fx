"""scheduler の tick から起こし、専用の 1 本の thread で bridge から取る処理の共通部分。

`poll` は待たず送出しない。停止の合図で待ちを中断でき、`join` で終了を確かめられる。要求は
1 回の実行の中で直列で、開始の間隔を空け、実行の時間の上限を超える待ちはしない。
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from agentic_fx._safe_error import safe_error_text


@dataclass
class RequestRound:
    """1 回の実行の開始時刻と、直前の要求の開始時刻と、打ち切った理由 (最初の 1 つ)。"""
    started: float
    last_start: float | None = None
    reason: str | None = None

    def end(self, reason: str) -> None:
        if self.reason is None:
            self.reason = reason


@contextmanager
def immediate_write(conn: sqlite3.Connection):
    """1 つの書込みの transaction。ほかの書き手が DB を持っていれば待たずに失敗する
    (書込みの枠の中で待つと、保護の書込みがその後ろに並ぶ)。"""
    previous_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    try:
        conn.execute("PRAGMA busy_timeout=0")
        conn.execute("BEGIN IMMEDIATE")
        yield
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.execute(f"PRAGMA busy_timeout={int(previous_timeout)}")


class PolledTick:
    """派生は `run_once` と `_next_after` (終わった後の次の予定) を持つ。"""

    thread_name = "polled-tick"
    log_name = "polled tick"
    log = logging.getLogger(__name__)

    def __init__(self, *, write_scope: Callable | None = None,
                 stop_event: threading.Event | None = None,
                 clock: Callable[[], datetime] | None = None,
                 monotonic: Callable[[], float] = time.monotonic,
                 wait: Callable[[float], bool] | None = None) -> None:
        self._write_scope = write_scope
        self._stop_event = stop_event if stop_event is not None else threading.Event()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._monotonic = monotonic
        self._wait_for = wait
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._next_due: datetime | None = None

    def run_once(self) -> bool:
        raise NotImplementedError

    def _next_after(self, settled: bool) -> datetime:
        raise NotImplementedError

    def poll(self, now: datetime) -> None:
        """thread が止まっていて次の予定を過ぎていれば起こす。待たず、送出しない。"""
        try:
            if self._stopped():
                return
            with self._lock:
                if self._thread is not None and self._thread.is_alive():
                    return
                if self._next_due is not None and now < self._next_due:
                    return
                thread = threading.Thread(target=self._main, name=self.thread_name,
                                          daemon=True)
                self._thread = thread
                thread.start()
        except Exception as exc:  # noqa: BLE001 - 発注の tick を巻き込まない
            self.log.warning("%s poll failed: %s", self.log_name, safe_error_text(exc))

    def join(self, timeout: float | None = None) -> bool:
        with self._lock:
            thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    def _stopped(self) -> bool:
        return self._stop_event.is_set()

    def _wait(self, seconds: float) -> bool:
        """停止の合図で中断できる待ち。止められたら True。"""
        if self._wait_for is not None:
            return self._wait_for(seconds)
        return self._stop_event.wait(seconds)

    def _main(self) -> None:
        settled = False
        try:
            settled = self.run_once()
        except Exception as exc:  # noqa: BLE001
            self.log.warning("%s run failed: %s", self.log_name, safe_error_text(exc))
        finally:
            with self._lock:
                self._next_due = self._next_after(settled)

    def _scope(self):
        return self._write_scope() if self._write_scope is not None else nullcontext()

    def _gate_within(self, conn: sqlite3.Connection, ctx: RequestRound,
                     limit: float) -> str | None:
        """要求の直前に見る: 停止の合図・開場中・outage が ready・残り時間。始められれば None。
        派生は `_is_open` と `_state_fn` を持つ。"""
        if self._stopped():
            return "stopped"
        if not self._is_open(self._clock()):
            return "market_closed"
        try:
            if self._state_fn(conn) != "ready":
                return "not_ready"
        except Exception:  # noqa: BLE001 - 読めなければ始めない
            return "not_ready"
        if self._monotonic() - ctx.started >= limit:
            return "time_budget"
        return None

    def _pace_within(self, ctx: RequestRound, spacing: float, limit: float) -> bool:
        """前の要求の開始から `spacing` 秒空ける。停止・時間切れで待てなければ回を終えて True。"""
        if ctx.last_start is None:
            return False
        wait = spacing - (self._monotonic() - ctx.last_start)
        if wait <= 0:
            return False
        if self._monotonic() + wait - ctx.started >= limit:
            ctx.end("time_budget")
            return True
        if self._wait(wait):
            ctx.end("stopped")
            return True
        return False
