"""履歴を書く処理 (取込・修復・置換) 同士を直列化する advisory lease。

DB の write transaction を長く持つ代わりに、DB と同じ directory の lock file に
`flock(LOCK_EX | LOCK_NB)` をかける。既定は待たない (取れなければ `HistoryLeaseBusy`)。`wait_sec` で待てる。
取得の順序は lease → (WriterAdmission) → BEGIN。取得 (network) の間は持たない。
scheduler の通常の取引 DB 書込みと読取りは対象外で、履歴 writer 同士だけを排他する。

審査 (履歴を読み続ける側) は `history_shared_lease` で同じ lock file を共有で取る。
審査どうしは並走でき、共有を持つ間は排他の側が取れない (`HistoryLeaseBusy`)。
取得のたびに lock file を別に開き (別の open file description)、子 process には継承
しない。入れ子で内側が放しても外側は保たれる。
"""
from __future__ import annotations

import fcntl
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

LEASE_FILE = "history-mutation.lock"

SHARED_WAIT_SEC = 10.0
_POLL_SEC = 0.05

# 一時 DB (file なし) の共有: 持っている共有の数。排他とは `_memory_state` で相互排除する。
_memory_state = threading.Condition()
_memory_shared = 0
_memory_exclusive = False


class HistoryLeaseBusy(RuntimeError):
    """別の履歴 writer が lease を持っている。"""


def _db_file(conn: sqlite3.Connection) -> Path | None:
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            return Path(row[2]) if row[2] else None
    return None


@contextmanager
def history_mutation_lease(conn: sqlite3.Connection, *,
                           wait_sec: float = 0.0) -> Iterator[None]:
    """`conn` の DB に対する履歴 writer の排他を取る。既定は待たない。`wait_sec` が正なら
    その秒数まで待ち、取れなければ HistoryLeaseBusy。"""
    deadline = time.monotonic() + wait_sec
    db_file = _db_file(conn)
    if db_file is None:                       # 一時 DB (file なし): process 内だけ排他
        global _memory_exclusive
        with _memory_state:
            while _memory_exclusive or _memory_shared:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise HistoryLeaseBusy("history mutation lease is held")
                _memory_state.wait(remaining)
            _memory_exclusive = True
        try:
            yield
        finally:
            with _memory_state:
                _memory_exclusive = False
                _memory_state.notify_all()
        return
    fh = open(db_file.parent / LEASE_FILE, "a")
    try:
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise HistoryLeaseBusy("history mutation lease is held") from exc
                time.sleep(_POLL_SEC)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        fh.close()


@contextmanager
def history_shared_lease(conn: sqlite3.Connection, *,
                         wait_sec: float = SHARED_WAIT_SEC) -> Iterator[None]:
    """審査が履歴を読む間の共有 lease。排他の側が持っている間は最大 `wait_sec` 待ち、
    取れなければ HistoryLeaseBusy。どの終わり方でも放す。"""
    deadline = time.monotonic() + wait_sec
    db_file = _db_file(conn)
    if db_file is None:
        global _memory_shared
        with _memory_state:
            while _memory_exclusive:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise HistoryLeaseBusy("history mutation lease is held")
                _memory_state.wait(remaining)
            _memory_shared += 1
        try:
            yield
        finally:
            with _memory_state:
                _memory_shared -= 1
                _memory_state.notify_all()
        return
    fh = open(db_file.parent / LEASE_FILE, "a")
    try:
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise HistoryLeaseBusy("history mutation lease is held") from exc
                time.sleep(_POLL_SEC)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        fh.close()
