"""承認前の設定の候補を扱う間、技術 log に値を出さない。

候補の検査は起動と同じ関数を通り、その警告は設定の値を含む。どの logger が書くかは
検査の一覧とともに変わるので、logger ごとの filter でなく、record を作る所で文を伏せる。
同じ thread の中だけに効く。
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

WITHHELD = "設定の候補の検査の記録 (内容は伏せた)"
_active: ContextVar[bool] = ContextVar("agentic_fx_candidate_logs", default=False)
_lock = threading.Lock()


def _install() -> None:
    with _lock:
        inner = logging.getLogRecordFactory()
        if getattr(inner, "withholds_candidate", False):
            return

        def factory(name, level, fn, lno, msg, args, exc_info, func=None, sinfo=None, **kwargs):
            if _active.get():
                msg, args, exc_info, sinfo = WITHHELD, (), None, None
            return inner(name, level, fn, lno, msg, args, exc_info, func, sinfo, **kwargs)

        factory.withholds_candidate = True
        logging.setLogRecordFactory(factory)


@contextmanager
def withheld() -> Iterator[None]:
    _install()
    token = _active.set(True)
    try:
        yield
    finally:
        _active.reset(token)
