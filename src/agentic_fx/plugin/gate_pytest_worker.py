"""gate の pytest の子プロセス。共通 launcher (`agentic_fx.runners.launcher`) から
`python -m agentic_fx.plugin.gate_pytest_worker <plugin_dir> <status_fd>` として
exec される。handshake を持たず、親からは argv だけを受け取る。

候補の `plugin.py` / `test_plugin.py` を読む前に、plugin worker と同じ部品で自分を
隔離する (Landlock の読取だけの規則・seccomp `gate/1`・匿名 session keyring)。
隔離か runtime の読込に失敗したら `worker_ready` を送らずに終わり、親はそれを環境側の
失敗にする。pytest・numpy・pandas は隔離の後に読む。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from agentic_fx.plugin import worker_isolation


def _report_status(fd: int, line: str) -> None:
    """親が渡した専用の fd へ、初期化の成功と pytest の終了コードを知らせる。
    書けないときは何もしない (親は知らせが無いものを不合格にする)。"""
    try:
        os.write(fd, (line + "\n").encode("ascii"))
    except OSError:
        pass


def main() -> None:
    sys.dont_write_bytecode = True
    plugin_dir = Path(sys.argv[1]).resolve()
    status_fd = int(sys.argv[2])

    worker_isolation.apply_gate_sandbox(str(plugin_dir))

    import numpy  # noqa: F401
    import pandas  # noqa: F401
    import pytest

    _report_status(status_fd, "worker_ready")

    # `-c /dev/null`: 祖先の inifile を探させない。`--confcutdir`: 祖先の dir
    # (読めない) を collector が辿らないようにする
    rc = pytest.main(["-q", "-p", "no:logging", "-p", "no:cacheprovider",
                      "-p", "no:tmpdir", "-p", "no:faulthandler",
                      "-p", "agentic_fx.plugin.unusable_fixtures",
                      "--capture=sys", "--noconftest", "-c", "/dev/null",
                      "--rootdir", str(plugin_dir),
                      "--confcutdir", str(plugin_dir),
                      str(plugin_dir / "test_plugin.py")])
    _report_status(status_fd, f"pytest_exit={int(rc)}")
    raise SystemExit(int(rc))


if __name__ == "__main__":
    main()
