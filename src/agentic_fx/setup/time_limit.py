"""続けて行う検査の全体に、1 つの期限と停止の合図を掛ける。

通信の timeout は読取りごとなので、少しずつ届く応答は打ち切れない。`within` の中では、
ここの `get` と `run` が残り時間と停止を見て終わる。外では普通の呼出しと同じに働く。
同じ thread の中だけに効く。
"""
from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import httpx

_POLL_SEC = 0.1
#: 応答として読む上限。一覧はこれよりずっと小さい
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class LimitReached(Exception):
    """期限が来たか、停止の合図が立った。"""


class Limit:
    def __init__(self, seconds: float, stop: threading.Event | None = None, *,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self._monotonic, self._stop = monotonic, stop
        self._deadline = monotonic() + seconds

    def left(self) -> float:
        """残りの秒数。停止の合図が立っていれば 0。"""
        if self._stop is not None and self._stop.is_set():
            return 0.0
        return max(0.0, self._deadline - self._monotonic())

    def check(self) -> None:
        if self.left() <= 0:
            raise LimitReached


_active: ContextVar[Limit | None] = ContextVar("agentic_fx_time_limit", default=None)


@contextmanager
def within(limit: Limit) -> Iterator[Limit]:
    token = _active.set(limit)
    try:
        yield limit
    finally:
        _active.reset(token)


def left() -> float:
    """今の期限の残り。期限が無ければ無限。"""
    limit = _active.get()
    return float("inf") if limit is None else limit.left()


def get(url: str, *, timeout: float = 5, headers: dict[str, str] | None = None) -> "httpx.Response":
    import httpx

    if _active.get() is None:
        return httpx.get(url, timeout=timeout, headers=headers)
    client = httpx.Client(timeout=timeout)
    done, outcome = threading.Event(), []

    def read() -> None:
        try:
            with client.stream("GET", url, headers=headers) as response:
                body = bytearray()
                for chunk in response.iter_bytes():
                    body += chunk
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise httpx.ReadError("response is too large", request=response.request)
            outcome.append(httpx.Response(response.status_code, content=bytes(body),
                                          request=response.request))
        except Exception as exc:  # noqa: BLE001 -- 待っている側で投げ直す
            outcome.append(exc)
        finally:
            done.set()

    try:
        # 候補の値を log に出さない印も、この thread に引き継ぐ
        threading.Thread(target=copy_context().run, args=(read,), daemon=True,
                         name="afx-limited-get").start()
        while not done.wait(min(_POLL_SEC, left())):
            if left() <= 0:
                # 接続を閉じるので、残った thread も次の読取りで終わる
                raise httpx.ReadTimeout("time limit reached")
    finally:
        client.close()
    if isinstance(outcome[0], Exception):
        raise outcome[0]
    return outcome[0]


def run(argv: list[str], *, timeout: float) -> subprocess.CompletedProcess:
    """入力を渡さず出力を集める。期限が来たら、子が起こした process も終わらせる。"""
    if _active.get() is None:
        return subprocess.run(argv, capture_output=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
    deadline = time.monotonic() + timeout
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=True) as proc:
        while True:
            remaining = min(deadline - time.monotonic(), left())
            if remaining <= 0:
                with contextlib.suppress(OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                raise subprocess.TimeoutExpired(argv, timeout)
            try:
                out, err = proc.communicate(timeout=min(_POLL_SEC, remaining))
            except subprocess.TimeoutExpired:
                continue
            return subprocess.CompletedProcess(argv, proc.returncode, out, err)
