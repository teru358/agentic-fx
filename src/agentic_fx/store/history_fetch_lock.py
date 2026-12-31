"""bridge から履歴を取る処理を同時に 1 つへ絞る advisory lock。

手動の `afx history sync`・`afx history import --source mt5` と、daemon の参照銘柄の自動取得・
見取り図の価格の取得の 1 回が、取得の前から終わりまで持つ。DB と同じ directory の lock file への `flock(LOCK_EX)`
で、取得のたびに別に開く (別の open file description)。process が落ちれば OS が放す。
Dukascopy の取込と衝突の解決は bridge を使わないので取らない。書込みどうしの排他は
`history-mutation.lock` (`history_lease`) が受け持つ。
"""
from __future__ import annotations

import fcntl
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

FETCH_LOCK_FILE = "history-fetch.lock"

#: 自動の取得の 1 回の上限 (参照銘柄の履歴・見取り図の価格)
REFERENCE_ROUND_LIMIT_SEC = 600.0
MARKET_MAP_ROUND_LIMIT_SEC = 600.0
#: 手動の取得が、ほかの取得の終わりを待つ最長。lock は順番待ちをしないので、自動の 2 つが
#: 続けて取っても待ち切れる長さにする (余りは、上限の間際に始めた要求と書込みの分)
MANUAL_WAIT_SEC = REFERENCE_ROUND_LIMIT_SEC + MARKET_MAP_ROUND_LIMIT_SEC + 120.0
_POLL_SEC = 0.1


class HistoryFetchBusy(RuntimeError):
    """別の履歴の取得が fetch lock を持っている。"""


@contextmanager
def history_fetch_lock(db_dir: Path, *, wait_sec: float = 0.0,
                       on_wait: Callable[[], None] | None = None,
                       monotonic: Callable[[], float] = time.monotonic,
                       sleep: Callable[[float], None] = time.sleep) -> Iterator[None]:
    """`db_dir` の fetch lock を排他で取る。既定は待たない。

    `wait_sec` が正なら最長その秒数まで待ち、待ち始めに `on_wait` を 1 回呼ぶ。取れなければ
    HistoryFetchBusy。どの終わり方でも放す。"""
    db_dir.mkdir(parents=True, exist_ok=True)
    deadline = monotonic() + wait_sec
    fh = open(db_dir / FETCH_LOCK_FILE, "a")
    try:
        announced = False
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if wait_sec > 0 and not announced and on_wait is not None:
                    announced = True
                    on_wait()
                if monotonic() >= deadline:
                    raise HistoryFetchBusy("history fetch lock is held") from exc
                sleep(_POLL_SEC)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        fh.close()
