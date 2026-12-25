"""親の RPC 1 回ごとの状態と、改善 mission の実行枠。

受理・放棄・保管 file の所有・実行枠の返却はここだけで決める。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Iterable

_log = logging.getLogger("agentic_fx.rpc_call")

_RUNNING, _ACCEPTED, _ABANDONED = "running", "accepted", "abandoned"


class RpcCall:
    """`running` から `accepted` か `abandoned` のどちらかへ 1 回だけ移る。
    handler の終了と、待つ側の諦めの、先に移したほうが勝つ。"""

    def __init__(self, cond: threading.Condition | None = None) -> None:
        self._cond = cond if cond is not None else threading.Condition()
        self._state = _RUNNING
        self._outcome: object = None
        self._removers: list[Callable[[], None]] = []

    @property
    def abandoned(self) -> bool:
        with self._cond:
            return self._state == _ABANDONED

    def is_abandoned(self) -> bool:
        return self.abandoned

    @property
    def outcome(self) -> object:
        """受理した結果。受理していなければ None。"""
        with self._cond:
            return self._outcome

    def accept(self, outcome: object) -> bool:
        with self._cond:
            if self._state != _RUNNING:
                return False
            self._state, self._outcome = _ACCEPTED, outcome
            self._cond.notify_all()
            return True

    def abandon(self) -> bool:
        with self._cond:
            if self._state != _RUNNING:
                return False
            self._state = _ABANDONED
            self._cond.notify_all()
            return True

    def wait(self, timeout: float | None = None) -> bool:
        """受理か放棄に移るまで待つ。時間内に移らなければ False。"""
        with self._cond:
            return self._cond.wait_for(lambda: self._state != _RUNNING, timeout)

    def hold_file(self, remove: Callable[[], None]) -> None:
        """書いた保管 file を預かる。台帳への記録が成功するまで消せる状態で持つ。"""
        with self._cond:
            self._removers.append(remove)

    def keep_files(self) -> None:
        with self._cond:
            self._removers.clear()

    def discard_files(self) -> None:
        with self._cond:
            removers, self._removers = self._removers, []
        for remove in removers:
            try:
                remove()
            except Exception:  # noqa: BLE001 — 後始末の失敗で RPC の経路を止めない
                _log.warning("rpc file cleanup failed", exc_info=True)


class RpcSlot:
    """改善 mission の RPC を同時に 1 本だけ動かす枠。"""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._call: RpcCall | None = None
        self._closed = False

    @property
    def closed(self) -> bool:
        with self._cond:
            return self._closed

    def begin(self) -> RpcCall | None:
        """枠を取る。前の RPC が放棄のまま残っているか、閉じた後は None。"""
        with self._cond:
            # 受理済みの thread は返却の直前なので、返るのを待つ
            self._cond.wait_for(lambda: self._call is None
                                or self._call._state != _ACCEPTED)
            if self._closed or self._call is not None:
                return None
            self._call = RpcCall(self._cond)
            return self._call

    def current(self) -> RpcCall | None:
        with self._cond:
            return self._call

    def release(self, call: RpcCall) -> None:
        with self._cond:
            if self._call is call:
                self._call = None
                self._cond.notify_all()

    def close(self) -> None:
        """mission の終わり。以後は始めず、実行中の RPC は放棄する。"""
        with self._cond:
            self._closed = True
            if self._call is not None:
                self._call.abandon()

    def wait_idle(self, warn_after: Iterable[float],
                  warn: Callable[[float], None]) -> None:
        """枠が返るまで待つ。上限は置かず、`warn_after` 秒を過ぎるたびに知らせる。"""
        started = time.monotonic()
        with self._cond:
            for sec in sorted(set(warn_after)):
                if self._cond.wait_for(
                        lambda: self._call is None,
                        max(0.0, started + sec - time.monotonic())):
                    return
                warn(sec)
            self._cond.wait_for(lambda: self._call is None)
