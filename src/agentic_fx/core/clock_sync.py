"""時計の同期の見張り。

時計が進むと作りかけの足を確定とみなすので、kernel が「同期していない」とする状態が
続いたら知らせる。`adjtimex` は読むだけで時計を変えず、取引も止めない。
"""
from __future__ import annotations

import ctypes
import logging
import sqlite3
import time
from datetime import datetime
from typing import Callable

from agentic_fx.activity import ActivityLog, Category
from agentic_fx.store import alert_state

_log = logging.getLogger(__name__)

CODE = "clock_sync_unconfirmed"
UNCONFIRMED_AFTER_SEC = 3600.0
_STA_UNSYNC = 0x40

ADVICE = ("`timedatectl` か `chronyc tracking` で確認してください。chrony は設定に rtcsync が"
          "無いと確認できないことがあります。container や WSL2 では、同期していても確認できない"
          "ことがあります。取引は止めていません")


def status_line(since: str) -> str:
    """status に出す 1 行。`since` は表示用に整えた時刻。"""
    return f"時計の同期を確認できない ({since} から): {ADVICE}"


class _Timeval(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_long)]


class _Timex(ctypes.Structure):
    """`struct timex`。kernel が全体を書き戻すので、末尾の予備まで確保する。"""
    _fields_ = [
        ("modes", ctypes.c_uint), ("offset", ctypes.c_long), ("freq", ctypes.c_long),
        ("maxerror", ctypes.c_long), ("esterror", ctypes.c_long), ("status", ctypes.c_int),
        ("constant", ctypes.c_long), ("precision", ctypes.c_long),
        ("tolerance", ctypes.c_long), ("time", _Timeval), ("tick", ctypes.c_long),
        ("ppsfreq", ctypes.c_long), ("jitter", ctypes.c_long), ("shift", ctypes.c_int),
        ("stabil", ctypes.c_long), ("jitcnt", ctypes.c_long), ("calcnt", ctypes.c_long),
        ("errcnt", ctypes.c_long), ("stbcnt", ctypes.c_long), ("tai", ctypes.c_int),
        ("_reserved", ctypes.c_int * 11),
    ]


def _adjtimex(buf: _Timex) -> int:
    return ctypes.CDLL(None).adjtimex(ctypes.byref(buf))


def read_unsync() -> bool | None:
    """kernel が時計を未同期としているか。読めなければ None (不明)。"""
    try:
        buf = _Timex()                 # modes=0 は読み取りだけ
        if _adjtimex(buf) == -1:
            return None
        return bool(buf.status & _STA_UNSYNC)
    except Exception:  # noqa: BLE001 - adjtimex の無い環境
        return None


class ClockSyncMonitor:
    """未同期が続いた長さを単調時計で測り、状態と 1 回の通知を持つ。

    通知済みの印は `alert_state` に残すので、再起動しても知らせ直さない。
    """

    def __init__(self, *, conn: sqlite3.Connection, activity: ActivityLog,
                 notify: Callable[[str], None],
                 read: Callable[[], bool | None] | None = None,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self._conn = conn
        self._activity = activity
        self._notify = notify
        self._read = read or read_unsync
        self._monotonic = monotonic
        self._lost: tuple[float, datetime] | None = None     # (単調時計, 壁時計)
        self._status: dict | None = None

    def status(self) -> dict | None:
        return self._status

    def observe(self, now: datetime) -> None:
        unsync = self._read()
        if unsync is None:
            # 不明の間に同期が戻ったかもしれないので、続いた時間には数えない
            # (印を書けていない間は、まだ知らせていない扱い)
            if alert_state.get(self._conn, alert_state.CLOCK_SYNC_NOTIFIED_KEY) is None:
                self._lost = self._status = None
            return
        if not unsync:
            self._lost = self._status = None
            if alert_state.get(self._conn, alert_state.CLOCK_SYNC_NOTIFIED_KEY) is not None:
                alert_state.delete(self._conn, alert_state.CLOCK_SYNC_NOTIFIED_KEY)
                self._activity.write(Category.SYSTEM, "clock_sync_restored",
                                     "時計の同期を確認できるようになりました")
            return
        notified = alert_state.get(self._conn, alert_state.CLOCK_SYNC_NOTIFIED_KEY)
        if notified is not None:
            if self._status is None:   # 再起動の前から続いている
                self._status = {"code": CODE, "since": notified}
            return
        if self._lost is None:
            self._lost = (self._monotonic(), now)
        mono, since = self._lost
        if self._monotonic() - mono < UNCONFIRMED_AFTER_SEC:
            return
        self._status = {"code": CODE, "since": since.isoformat()}
        # 印を書けなければ、次の観測でもう一度ここへ来る
        alert_state.set(self._conn, alert_state.CLOCK_SYNC_NOTIFIED_KEY, since.isoformat(),
                        now=now)
        summary = f"時計の同期を 1 時間以上確認できません。{ADVICE}"
        self._notify(f"[agentic-fx] {summary}")
        self._activity.write(Category.SYSTEM, CODE, summary)
