"""別 process で `afx history sync` を 1 回動かす (排他の test 用)。

`run_sync` に偽の bridge を渡し、最初の要求で合図の file を待たせる。
使い方: python -m tests.backtest.history_sync_child <root> <tag> <合図の dir>"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from agentic_fx.backtest import cli, history_sync, history_sync_cli
from tests.backtest.history_sync_support import FakeBridge, T


def main() -> int:
    root, tag, gate = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
    real = history_sync.run_sync
    inner = FakeBridge()
    first = []

    def fetch(url):
        if not first:                       # 取得に入った (run の記録は済んでいる) 合図を出し、go を待つ
            first.append(1)
            (gate / f"{tag}.running").write_text("1")
            deadline = time.monotonic() + 60
            while not (gate / f"{tag}.go").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
        return inner(url)
    history_sync.run_sync = lambda conn, settings, **kw: real(
        conn, settings, fetch=fetch, sleep=lambda _s: None, **kw)
    history_sync_cli._utc_now = lambda: T
    cli.ensure_initialized = lambda _root: None
    parser = argparse.ArgumentParser()
    cli.register_subparsers(parser.add_subparsers(dest="command"))
    return cli.dispatch(parser.parse_args(["history", "sync"]), root)


if __name__ == "__main__":
    sys.exit(main())
