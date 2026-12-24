"""偽の運用 API を差して ``afx mcp`` を起動する子 process。

引数: 作業 root、詳細の JSON の file、送信の記録の file、確認の期限 (秒)。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from agentic_fx.ops import mcp_confirm, mcp_server
from agentic_fx.ops.client import ApiClient

from tests.ops._mcp_fake import FakeDaemon


def main(root: str, detail: str, record: str, timeout: str) -> int:
    daemon = FakeDaemon(json.loads(Path(detail).read_text(encoding="utf-8")))

    def request(_api, method, path, **kwargs):
        if method == "POST":
            with open(record, "a", encoding="utf-8") as out:
                out.write(json.dumps([path, kwargs.get("body")]) + "\n")
        return daemon.request(method, path, **kwargs)

    ApiClient.request = request
    mcp_confirm.CONFIRM_TIMEOUT_SEC = float(timeout)
    return mcp_server.main(Path(root))


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
