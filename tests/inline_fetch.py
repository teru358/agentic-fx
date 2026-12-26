"""取得の子 process の代わりに、同じ process で取得の関数を呼ぶ。

子の中では test の差し替えも外部通信の遮断も効かないので、test では既定でこちらを使う。
依頼の dict と結果は本番と同じく JSON を往復する。
"""
from __future__ import annotations

import json

from agentic_fx.datafeed import guarded_fetch


def execute(request, *, timeout, cancelled):
    from agentic_fx.datafeed import _guarded_child

    if cancelled():
        raise guarded_fetch.FetchCancelled()
    if request["mode"] in guarded_fetch.REQUEST_MODES:
        # 依頼で追加した源の接続は差し替えが効かず、実の名前解決に出る
        raise AssertionError("mark the test with real_fetch_child, or replace fetch_articles")
    result = _guarded_child.handle(json.loads(json.dumps(request)))
    data = _guarded_child._encode(result)
    if cancelled():
        raise guarded_fetch.FetchCancelled()
    return json.loads(data)


def install() -> None:
    """conftest の無い test 用の process から呼ぶ。"""
    guarded_fetch._execute = execute
