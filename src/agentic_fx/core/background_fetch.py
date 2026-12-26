"""取得を一度だけ裏で実行し、時刻付きの結果を受け渡す。"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Protocol

from agentic_fx.core.contracts import Clock, SystemClock


@dataclass(frozen=True, slots=True)
class FetchOutcome:
    value: object
    error: BaseException | None
    started_at: datetime
    finished_at: datetime
    started_mono: float
    finished_mono: float


class FetchCycle(Protocol):
    def start(self) -> None: ...
    @property
    def running(self) -> bool: ...
    def take(self) -> FetchOutcome | None: ...
    def join(self, timeout: float | None) -> bool: ...


class BackgroundFetch:
    def __init__(self, kind: str, work: Callable[[], object], *,
                 monotonic: Callable[[], float] = time.monotonic,
                 clock: Clock | None = None) -> None:
        self.kind = kind
        self._work = work
        self._monotonic = monotonic
        self._clock = clock if clock is not None else SystemClock()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._running = False
        self._outcome: FetchOutcome | None = None

    def start(self) -> None:
        with self._lock:
            if self._running or self._outcome is not None:
                return
            try:
                started_at = self._clock.now()
                started_mono = self._monotonic()
            except BaseException:
                return
            self._running = True
            try:
                self._thread = threading.Thread(
                    target=self._run, args=(started_at, started_mono),
                    name=f"fetch-{self.kind}", daemon=True)
                self._thread.start()
            except BaseException as error:
                self._thread = None
                self._running = False
                self._outcome = FetchOutcome(
                    None, error, started_at, started_at, started_mono, started_mono)

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    def take(self) -> FetchOutcome | None:
        with self._lock:
            outcome, self._outcome = self._outcome, None
            return outcome

    def join(self, timeout: float | None = None) -> bool:
        """終わるのを `timeout` 秒まで待ち、終わったか (始めていなければ True) を返す。"""
        with self._lock:
            thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    def _run(self, started_at: datetime, started_mono: float) -> None:
        value, error = None, None
        try:
            value = self._work()
        except BaseException as exc:
            error = exc
        finished_at, finished_mono = started_at, started_mono
        try:
            finished_at = self._clock.now()
            finished_mono = self._monotonic()
        except BaseException as exc:
            error = exc
        outcome = FetchOutcome(value, error, started_at, finished_at,
                               started_mono, finished_mono)
        with self._lock:
            self._outcome = outcome
            self._running = False
