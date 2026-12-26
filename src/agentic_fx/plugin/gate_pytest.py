"""gate の pytest — 親側ヘルパ。`submit_plugin`/`bless` の `pytest_runner=` 差し替え先。

候補の test の合否は、候補自身が同じ process の中で偽装できる。gate の test は
作った本人の自己確認であって、安全の根拠ではない。安全は隔離 (file を書けない・
通信と他の process に届かない・別の実行ファイルを動かせない)、本物の plugin
worker での評価、人の承認に置く。

隔離を掛けられないときは弱い隔離に落とさず `GateEnvironmentError` にする。子が
`worker_ready` を送る前の失敗は環境側、後の異常終了は候補の不合格。
"""
from __future__ import annotations

import errno
import logging
import os
import re
import resource
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

from agentic_fx.core import worker_limits
from agentic_fx.core.landlock import is_available
from agentic_fx.core.plugin_files import content_hash_bytes
from agentic_fx.plugin.loader import REQUIRED_FILES, artifact_hash_bytes
from agentic_fx.plugin.loader import _MAX_FILE_BYTES
from agentic_fx.plugin.sandbox import _SINGLE_THREAD_ENV
from agentic_fx.plugin.worker_isolation import PluginLoadError, read_plugin_file_bounded
from agentic_fx.runners.launcher import build_launcher_argv

if TYPE_CHECKING:
    from agentic_fx.config import Settings

_STDOUT_TAIL_MAX_BYTES = 65_536
_OUTPUT_LIMIT_BYTES = 8 * 1024 * 1024
_DRAIN_TIMEOUT_SEC = 5

logger = logging.getLogger(__name__)


class CandidateSnapshotError(ValueError):
    pass


class GateEnvironmentError(RuntimeError):
    """環境側の失敗で候補を評価していない。呼び出し元は候補を不合格にしない。"""


# <!-- precheck 2026-08-22: T6-B2 --> 無視リスト: `submit_plugin` の後段
# (`_validate_kind` → kind=strategy/signal で `sandbox.PluginSession` が
# 候補ディレクトリを cwd に plugin.py を import する — `sandbox._build_env`
# は `PYTHONDONTWRITEBYTECODE`/`PYTHONPYCACHEPREFIX` を設定しないため
# `__pycache__/*.pyc` が候補ディレクトリに残る) 由来で生じ得る、承認判断に
# 無関係な副産物のみを許容する。REQUIRED_FILES の完全性検査 (symlink・
# hardlink・サイズ) はこれらのエントリには一切適用しない (無条件に無視
# するだけで「信頼する」わけではない)。
_IGNORED_DIR_NAMES = frozenset({"__pycache__", ".pytest_cache"})


def _is_ignored_entry(name: str, dir_fd: int) -> bool:
    if name.endswith(".pyc"):
        return True
    if name in _IGNORED_DIR_NAMES:
        try:
            st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            return False
        return stat.S_ISDIR(st.st_mode)
    return False


def check_candidate_snapshot(plugin_dir: Path) -> None:
    """`plugin_dir` 直下がちょうど 3 本の通常ファイル (REQUIRED_FILES) で
    あることを dirfd + O_NOFOLLOW で検査する。サブディレクトリ・symlink・
    hardlink (`st_nlink != 1`)・サイズ超過・欠落は全て拒否。ただし
    `__pycache__/`・`*.pyc`・`.pytest_cache/` (`_IGNORED_DIR_NAMES` 判定は
    ディレクトリであることを確認したうえで無視する) は判定対象から除く
    (2026-08-22 検収是正 T6-B2 — `PluginSession` 実行後の再ゲートが
    恒久的に失敗する不具合の修正)。

    **`dir_fd` は `O_DIRECTORY | O_RDONLY` で開く — `O_PATH` ではない。**
    `O_PATH` fd は `openat` 系の `dir_fd=` 引数としては使えるが、
    `os.listdir(fd)`(内部で `fdopendir` を呼ぶ)には使えず `OSError
    (EBADF)` になる (5-D の staging dirfd 検査は `fstat` だけを呼ぶので
    `O_PATH` のままでよいが、ここは `listdir` も要るため区別する)。
    """
    # I2 是正 (verified-codex-round1.md / 設計 §2.3): 候補ディレクトリ自身が
    # 外部ディレクトリへの symlink の場合、`O_NOFOLLOW` 無しでは追従して
    # しまう。`O_DIRECTORY | O_NOFOLLOW` を symlink に当てたときの errno は
    # 実測では ENOTDIR (ELOOP ではない) — 呼び出し元の `match=` は
    # errno 文字列に依存させないこと。
    try:
        dir_fd = os.open(str(plugin_dir),
                         os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise CandidateSnapshotError(
            f"candidate dir is not a regular directory: {plugin_dir} ({exc})"
        ) from exc
    try:
        names = os.listdir(dir_fd)
        relevant_names = {n for n in names if not _is_ignored_entry(n, dir_fd)}
        unexpected = sorted(relevant_names - set(REQUIRED_FILES))
        if unexpected:
            raise CandidateSnapshotError(
                f"unexpected entries in candidate dir: {unexpected}")
        missing = sorted(set(REQUIRED_FILES) - relevant_names)
        if missing:
            raise CandidateSnapshotError(f"missing required files: {missing}")
        for name in REQUIRED_FILES:
            try:
                # O_NONBLOCK: FIFO に差し替えられた名前の open で止まらない
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                             dir_fd=dir_fd)
            except OSError as exc:
                raise CandidateSnapshotError(
                    f"{name}: symlink or unreadable member "
                    f"in candidate dir ({exc})") from exc
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise CandidateSnapshotError(f"{name} is not a regular file")
                if st.st_nlink != 1:
                    raise CandidateSnapshotError(
                        f"{name} has nlink={st.st_nlink} (expected 1 — "
                        "hardlink sharing an external inode is not allowed)")
                if st.st_size > _MAX_FILE_BYTES:
                    raise CandidateSnapshotError(
                        f"{name} exceeds size limit ({_MAX_FILE_BYTES} bytes)")
            finally:
                os.close(fd)
    finally:
        os.close(dir_fd)


class CandidateReadError(OSError):
    """候補の file を、上限内の通常ファイルとして読めない。"""


#: 候補の中身と関係なく起きる読取りの失敗
_ENVIRONMENT_ERRNOS = frozenset({
    errno.EMFILE, errno.ENFILE, errno.EIO, errno.ENOMEM, errno.EINTR})


def environment_read_error(exc: Exception) -> OSError | None:
    """候補と関係なく起きた読取りの失敗なら、その `OSError` を返す。"""
    cause = exc if isinstance(exc, OSError) else exc.__cause__
    if isinstance(cause, OSError) and cause.errno in _ENVIRONMENT_ERRNOS:
        return cause
    return None


def _raise_read_error(exc: Exception) -> NoReturn:
    cause = environment_read_error(exc)
    if cause is not None:
        raise cause
    raise CandidateReadError(str(exc)) from exc


def hashes_of(plugin_dir: Path) -> tuple[str, str]:
    """`(content_hash, artifact_hash)` を返す。候補の現在の内容を、symlink を追わず、
    通常ファイルだけ、大きさの上限つきで読む (plugin worker の読取りと同じ)。
    候補のせいで読めないものは `CandidateReadError`、環境の失敗は元の `OSError`。"""
    try:
        dir_fd = os.open(str(plugin_dir),
                         os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        _raise_read_error(exc)
    try:
        plugin_py, config_yaml, test_plugin = (
            read_plugin_file_bounded(dir_fd, name, limit=_MAX_FILE_BYTES)
            for name in ("plugin.py", "config.yaml", "test_plugin.py"))
    except PluginLoadError as exc:
        _raise_read_error(exc)
    finally:
        os.close(dir_fd)
    return (content_hash_bytes(plugin_py, config_yaml),
            artifact_hash_bytes(plugin_py, config_yaml, test_plugin))


@dataclass(frozen=True)
class GateResult:
    passed: bool
    returncode: int
    stdout_tail: str
    duration_sec: float
    # 監査だけが読む構造化情報。既定は「識別できない」。`passed` の判定には使わない。
    worker_ready: bool = False
    pytest_exit: int | None = None
    hash_changed: bool = False
    # 親が子を止めた理由 ("timeout" / "output_limit")。自分で終わったら None
    stop_reason: str | None = None


_STATUS_READY = "worker_ready"
_STATUS_EXIT = "pytest_exit="
_STATUS_MAX_BYTES = 4096


def _read_worker_status(read_fd: int) -> tuple[bool, int | None]:
    """worker が専用の fd へ書いた状態 (初期化の成功と pytest の終了コード) を読む。
    読み取れない・形が違うものは「識別できない」として扱う。"""
    try:
        os.set_blocking(read_fd, False)
        raw = b""
        while len(raw) < _STATUS_MAX_BYTES:
            try:
                chunk = os.read(read_fd, _STATUS_MAX_BYTES - len(raw))
            except (BlockingIOError, InterruptedError):
                break
            if not chunk:
                break
            raw += chunk
    except OSError:
        return False, None
    ready, exit_code = False, None
    for line in raw.decode("ascii", errors="replace").splitlines():
        if line == _STATUS_READY:
            ready = True
        elif line.startswith(_STATUS_EXIT):
            try:
                exit_code = int(line[len(_STATUS_EXIT):])
            except ValueError:
                continue
    return ready, exit_code


def _read_output(fd: int, tail: bytearray, deadline: float,
                 limit: int | None) -> str:
    """`fd` を読みながら末尾だけを `tail` に残す。終わった理由
    ("eof" / "timeout" / "limit") を返す。"""
    total = 0
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout"
            if not selector.select(remaining):
                continue
            chunk = os.read(fd, 65_536)
            if not chunk:
                return "eof"
            total += len(chunk)
            tail += chunk
            del tail[:-_STDOUT_TAIL_MAX_BYTES]
            if limit is not None and total > limit:
                return "limit"


def _wait_gate_worker(proc, timeout: float) -> tuple[str, int, str | None]:
    """gate worker の出力を読み、終了を待つ。期限か出力量の上限を越えたら process
    group ごと止めて回収し、終了コード -1 と止めた理由を返す。"""
    deadline = time.monotonic() + timeout
    tail = bytearray()
    note = ""
    stop_reason = None
    fd = proc.stdout.fileno()
    reason = _read_output(fd, tail, deadline, _OUTPUT_LIMIT_BYTES)
    if reason == "eof":
        try:
            proc.wait(timeout=max(deadline - time.monotonic(), 0))
        except subprocess.TimeoutExpired:
            reason = "timeout"
    if reason == "eof":
        returncode = proc.returncode
        proc.stdout.close()
    else:
        returncode = -1
        stop_reason = "output_limit" if reason == "limit" else "timeout"
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        if reason == "limit":
            note = "\n[gate_pytest] output limit exceeded"
        # 出力の pipe を持ったまま別の session に逃げた子がいても、待ち続けない
        if _read_output(fd, tail, time.monotonic() + _DRAIN_TIMEOUT_SEC, None) != "eof":
            note += "\n[gate_pytest] gate timeout: stdout holder survived"
        proc.stdout.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    text = tail.decode("utf-8", errors="replace").replace("\r\n", "\n")
    return text + note, returncode, stop_reason


def _stop_and_reap(proc) -> None:
    """process group を止め、直接の子を回収する。失敗しても例外を出さない。"""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        if proc.stdout is not None:
            proc.stdout.close()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        pass


@dataclass(frozen=True)
class _WorkerRun:
    output: str
    returncode: int
    worker_ready: bool
    pytest_exit: int | None
    stop_reason: str | None = None

    @property
    def passed(self) -> bool:
        return self.returncode == 0 and self.pytest_exit == 0


def _lowered_to_hard(name: str, value: int) -> int:
    hard = resource.getrlimit(getattr(resource, name))[1]
    return value if hard == resource.RLIM_INFINITY else min(value, hard)


def _run_worker(plugin_dir: Path, *, settings: "Settings",
                worker_dir: Path | None = None) -> _WorkerRun:
    """候補 1 件を隔離した子で回す。起こせない・`worker_ready` が届かないときは
    `GateEnvironmentError`。`worker_dir` は `run_gate_pytest` を参照。"""
    rlimits = {
        "RLIMIT_AS": (settings.plugin.sandbox_memory_mb * 1024 * 1024,) * 2,
        "RLIMIT_NOFILE": (settings.plugin.sandbox_nofile,) * 2,
        "RLIMIT_FSIZE": (settings.plugin.sandbox_fsize_mb * 1024 * 1024,) * 2,
    }
    if worker_dir is not None:
        # 改善 worker の上限より上には上げられない
        rlimits = {name: (_lowered_to_hard(name, value),) * 2
                   for name, (value, _) in rlimits.items()}
    nproc = worker_limits.nproc_limit()
    if nproc is not None:
        rlimits["RLIMIT_NPROC"] = (nproc, nproc)
    plugin_dir = plugin_dir.resolve()
    # cwd は候補 dir
    argv = build_launcher_argv(
        os.getpid(),
        [sys.executable, "-m", "agentic_fx.plugin.gate_pytest_worker",
         str(plugin_dir)],
        rlimits=rlimits)
    # BLAS/OpenMP の thread ごとの事前確保が RLIMIT_AS を食い潰すので 1 本に固定する
    # `PYTHONSAFEPATH`: launcher (`-c`) と worker (`-m`) は候補 dir を cwd に起きる。
    # cwd を import 元にすると、候補の `*.pyc` が隔離の前に動く
    env = {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONSAFEPATH": "1", **_SINGLE_THREAD_ENV}
    try:
        status_r, status_w = os.pipe()
        argv = [*argv, str(status_w)]
        try:
            proc = subprocess.Popen(argv, cwd=str(plugin_dir), env=env,
                                    stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    start_new_session=True, pass_fds=(status_w,))
        except BaseException:
            os.close(status_r)
            raise
        finally:
            os.close(status_w)
        try:
            output, returncode, stop_reason = _wait_gate_worker(
                proc, settings.plugin.pytest_timeout_sec)
            worker_ready, pytest_exit = _read_worker_status(status_r)
        except BaseException:
            # 割込みや想定外の例外でも、子を止めて回収し、状態の pipe を閉じてから伝える
            _stop_and_reap(proc)
            raise
        finally:
            os.close(status_r)
    except OSError as exc:
        raise GateEnvironmentError(
            f"gate pytest worker could not be run: {exc}") from exc
    if not worker_ready:
        # ここまでに候補の code は動いていない
        logger.warning("gate pytest worker failed before worker_ready "
                       "(returncode=%s): %s", returncode, output[-2000:])
        raise GateEnvironmentError(
            "gate pytest worker could not be isolated or started "
            f"(returncode={returncode}) — refusing to run")
    return _WorkerRun(output, returncode, worker_ready, pytest_exit, stop_reason)


# --- 見本 --------------------------------------------------------------------------
#
# Python や numpy の更新で新しい syscall が要るようになると、正しい候補まで落ちる。
# それを候補の失敗にしないために、最初の gate の前に、同じ経路で見本を回す。

_SAMPLE_PLUGIN = """\
import numpy as np
import pandas as pd


def compute(df, params):
    close = df["close"]
    mean = close.rolling(3).mean()
    ewm = close.ewm(span=5, adjust=False).mean()
    hourly = close.resample("1h").last()
    joined = pd.concat([mean, ewm, close.diff(), close.shift(1)], axis=1).dropna()
    slope = np.polyfit(np.arange(len(joined)), joined.iloc[:, 1].to_numpy(), 1)[0]
    return {"mean": float(mean.iloc[-1]), "slope": float(slope), "hours": len(hourly),
            "std": float(np.std(np.where(close > 0, close, np.nan)))}
"""

_SAMPLE_TEST = """\
import os
import socket

import numpy as np
import pandas as pd
import pytest

from plugin import compute


def test_compute():
    index = pd.date_range("2024-01-01", periods=120, freq="1min", tz="UTC")
    out = compute(pd.DataFrame({"close": np.linspace(1.0, 2.0, 120)}, index=index), {})
    assert out["hours"] == 2 and out["slope"] > 0 and out["std"] > 0


def test_expected_failure():
    assert compute.__name__ == "not compute"


def test_denied():
    with pytest.raises(PermissionError):
        open("/dev/shm/afx-gate-sample-%d" % os.getpid(), "w")
    with pytest.raises(PermissionError):
        socket.socket()
    with pytest.raises(PermissionError):
        if os.fork() == 0:
            os._exit(0)
    with pytest.raises(PermissionError):
        os.kill(os.getppid(), 0)
"""

#: 見本が期待どおりだったか。成功だけを覚え、失敗は次の gate で測り直す。
_sample_passed = False
# 同時に来た最初の gate は、見本を 1 本ずつ回す (成功の後の thread は回さない)
_sample_lock = threading.Lock()


def _ensure_sample_passed(settings: "Settings",
                          worker_dir: Path | None = None) -> None:
    global _sample_passed
    if _sample_passed:
        return
    with _sample_lock:
        if _sample_passed:
            return
        try:
            _check_sample(settings, worker_dir)
        except OSError as exc:
            raise GateEnvironmentError(
                f"gate pytest sample could not be prepared: {exc}") from exc
        _sample_passed = True


def _check_sample(settings: "Settings", worker_dir: Path | None) -> None:
    with tempfile.TemporaryDirectory(prefix="afx-gate-sample-",
                                     dir=worker_dir) as sample_s:
        sample = Path(sample_s)
        (sample / "plugin.py").write_text(_SAMPLE_PLUGIN, encoding="utf-8")
        (sample / "config.yaml").write_text("kind: indicator\n", encoding="utf-8")
        (sample / "test_plugin.py").write_text(_SAMPLE_TEST, encoding="utf-8")
        run = _run_worker(sample, settings=settings, worker_dir=worker_dir)
    if (run.returncode != 1 or run.pytest_exit != 1
            or not re.search(r"\b1 failed, 2 passed\b", run.output)):
        logger.warning("gate pytest sample did not behave as expected "
                       "(returncode=%s): %s", run.returncode, run.output[-4000:])
        raise GateEnvironmentError(
            "gate pytest sample did not behave as expected "
            f"(returncode={run.returncode}) — the sandbox or the runtime is broken; "
            "no candidate was judged")


def _readable_hashes(plugin_dir: Path) -> tuple[str, str] | None:
    """候補が読めないものに変わっていれば None。環境の失敗は `GateEnvironmentError`。"""
    try:
        return hashes_of(plugin_dir)
    except CandidateReadError:
        return None
    except OSError as exc:
        raise GateEnvironmentError(f"candidate could not be read: {exc}") from exc


def _changed_result(run: _WorkerRun | None, duration: float) -> GateResult:
    """試験の前後で候補が読めない・変わったときの不合格。`run` が None なら子は
    評価していない。"""
    output = run.output if run is not None else ""
    return GateResult(
        passed=False, returncode=run.returncode if run is not None else -1,
        stdout_tail=output + "\n[gate_pytest] candidate content changed during test run "
                             "(hash mismatch) — rejecting",
        duration_sec=duration,
        worker_ready=run.worker_ready if run is not None else False,
        pytest_exit=run.pytest_exit if run is not None else None,
        hash_changed=True,
        stop_reason=run.stop_reason if run is not None else None)


def run_gate_pytest(plugin_dir: Path, *, settings: "Settings",
                    worker_dir: Path | None = None) -> GateResult:
    """候補の test を隔離した子で回す。

    `worker_dir` は改善 worker の中から呼ぶときの作業 dir。与えると見本をそこに作り、
    子の資源の上限を今の process の hard 上限以下に下げる。"""
    if not is_available():
        raise GateEnvironmentError(
            "Landlock is not available on this kernel/architecture — "
            "gate pytest refuses to run without it (fail closed)")

    check_candidate_snapshot(plugin_dir)
    _ensure_sample_passed(settings, worker_dir)
    before = _readable_hashes(plugin_dir)
    if before is None:
        return _changed_result(None, 0.0)

    started = time.monotonic()
    try:
        run = _run_worker(plugin_dir, settings=settings, worker_dir=worker_dir)
    except GateEnvironmentError:
        # 改善中は agent が試験の間に候補を消せて、そのときも子は隔離に失敗する。
        # それは環境の失敗ではない。親の gate では環境の失敗を優先する
        if worker_dir is None or _readable_hashes(plugin_dir) == before:
            raise
        return _changed_result(None, time.monotonic() - started)
    duration = time.monotonic() - started

    if _readable_hashes(plugin_dir) != before:
        return _changed_result(run, duration)

    return GateResult(passed=run.passed, returncode=run.returncode,
                      stdout_tail=run.output, duration_sec=duration,
                      worker_ready=run.worker_ready, pytest_exit=run.pytest_exit,
                      stop_reason=run.stop_reason)
