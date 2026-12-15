"""scheduler の接続 (`conn_core`) を core_lock の外で使った製品側の箇所を集める test 用の見張り。

この接続は scheduler と判断の thread が共有する。lock の外の読取りが、別 thread の
`BEGIN` と最初の書込みの間に入ると transaction が読取りで始まり、その瞬間に別の接続が
書込み中だと、書込みは busy_timeout を待たずに SQLITE_BUSY で失敗する。
"""
from __future__ import annotations

import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from agentic_fx.store.db import GuardedConnection

_SRC = str(Path(sys.modules["agentic_fx"].__file__).resolve().parent)


@contextmanager
def watch_core_conn(app):
    """with の間に見つけた箇所の list を返す (test が直接触った分は数えない)。"""
    found: list[str] = []

    def note() -> None:
        if app.core_lock._is_owned():
            return
        frame = sys._getframe(2)
        chain = []
        while frame is not None:
            name = frame.f_code.co_filename
            if name.startswith(_SRC) and not name.endswith("store/db.py"):
                chain.append(f"{name[len(_SRC) + 1:]}:{frame.f_lineno}")
            frame = frame.f_back
        if chain:
            found.append(" < ".join(chain[:5]))

    def wrap(name):
        real = getattr(GuardedConnection, name)

        def method(self, *args, **kwargs):
            if self is app.conn_core:
                note()
            return real(self, *args, **kwargs)
        return patch.object(GuardedConnection, name, method)

    with wrap("execute"), wrap("commit"), wrap("rollback"):
        yield found
