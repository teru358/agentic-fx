"""Mission worker 子プロセス本体 (プラン8) — python -m agentic_fx.mission_worker
として起動される。`runners/worker_runner.py` (親, Task 10) が spawn する唯一の
想定呼び出し元。

**起動順序は厳守** (plugin/worker.py と同じ規律):
1. handshake (最初の 1 行) を読む → **type/seq を検証する** (I2 対応:
   親→子方向専用の `in_seq` トラッカーで `type == "handshake"` かつ
   `seq == 1` を確認。不一致は `ProtocolError` — 以降の `try` 節に含めて
   fail closed で `ready: false` を返す)
2. `_set_pdeathsig` (親死亡時に OS が SIGTERM を配送) → 設定**直後**に
   `os.getppid()` を `expected_parent_pid` と照合し、不一致 (= 設定前に
   親が死んで再親付けされた) なら即終了する (設計書 §4.8 codex I2-4)
3. resource limit (RLIMIT_AS/NOFILE/FSIZE/CORE=0) を設定 — **設定失敗は
   fail closed** (worker_profile="trade" は全項目)。CPU 制限は付けない
   (Mission の消費は LLM 待ちの壁時計であり親の preemption が受け持つ —
   設計書 §4.5)
4. `build_mission_registry` でツール配線を組み立てる (RAG は `_RagRpcProxy`
   を注入。**`out_seq` を先に構築し、`_RagRpcProxy` と `on_message` の
   両方に同一インスタンスを共有させる** — CR-3 対応。独立した
   `SeqTracker` を `_RagRpcProxy` に持たせると、親側 `WorkerRunner` の
   `in_seq` (子→親の全フレーム種別を単一トラッカーで検証) と衝突し、
   RAG 検索ツールの初回呼出しで必ず `ProtocolError` になっていた)
5. `ready` を送出
6. `LocalRunner.run(mission)` を実行 (`on_message` が `event` フレームを
   送出)
7. `result` を送出して終了

**対応 profile は `trade` と `improve` の 2 つ** (プラン8 Task 18 で improve を
追加。それ以外の値は `ready: ok=False` で fail closed する)。上記 1〜7 の流れは
`trade` のもので、`improve` は **DB にも plugin にも触れない別経路**を通る —
`_bootstrap_improve_profile()` で Landlock を適用してから、空の `ToolRegistry()`
で `LocalRunner` を組む (改善ループの実ツールセットはプラン 9)。

`settings.runner.<profile>.backend` は `runner_factory.build_runner()` が
選ぶ (local/claude/codex、trade は codex を `config.py` の
`_trade_backend_not_codex` が起動前に拒否済み — I-1 是正)。CLI backend
(claude/codex) のときは `_start_mcp_dispatcher` で MCP の spool
(`workdir/afx-spool/<nonce>/`) とその dispatcher を `ready` 送出前に用意する。trade は `runner.trade.backend`、improve は
`runner.improve.backend` をそれぞれ見る。

**I4 対応 (実時計)**: 子は Mission 実行中の鮮度判定 (`get_signals` 等)
に `_build_clock()` (既定 `SystemClock()`) を使う。handshake 時刻で
`FixedClock` に固定すると、Mission 後半でも鮮度境界の基準時刻が進まず、
実時刻なら範囲外になったはずの古い signal が残り続ける fail-open になる
(fork レビュー I4)。テストは `mission_worker._build_clock` を
monkeypatch して `FixedClock` を注入できる (seam は残す)。
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import queue
import signal
import sys
import sysconfig
import threading
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, NamedTuple

from agentic_fx.core import improve_isolation
from agentic_fx.core import landlock
from agentic_fx.core import worker_limits
from agentic_fx.core import mission_cleanup as MC
from agentic_fx.core.landlock import _assert_allowlist_excludes_data_dir
from agentic_fx.core.mission_protocol import (
    HANDSHAKE_NONCE_FIELD, MissionNonce, ProtocolError, SeqTracker, encode_frame,
    parse_mission_nonce, read_frame,
)
# precheck 2026-08-22 pass2: RB3 (Step 7d) — factory.build_runner への
# monkeypatch を可能にするため module level import (test 側から
# `mw_mod.runner_factory` として属性差し替え)。
from agentic_fx.runners import factory as runner_factory
# 段A 是正 (2026-08-30): CliRunner の transcript 既定保存先を Landlock の
# rw allowlist へ加える唯一の真実源として import する (別々に導出すると
# 座標がずれて allowlist が空振りする — `_guarded_data_dir` が禁じている
# のとは逆に、こちらは**一致**させたい)。cli_runner.py は mission_worker
# を `run()` 内でしか (遅延) import しないため循環 import にならない。
#
# T1(a) 是正 (test-hygiene 設計書 2026-09-12): 以前はここで
# `_TRANSCRIPT_DIR_DEFAULT as _MISSION_TRANSCRIPT_DIR` という**値コピー**
# import をしていた。`tests/conftest.py` の session fixture が書き換える
# のは `cli_runner` モジュール属性であって、この別名の束縛ではないため、
# `_bootstrap_improve_profile` の mkdir (下記) は monkeypatch を素通り
# して実 `logs/mission-transcripts/` に書いていた。`cli_runner` モジュール
# ごと import し、使用箇所で `cli_runner._TRANSCRIPT_DIR_DEFAULT` を
# **都度参照**する形に変える。
from agentic_fx.runners import cli_runner
from agentic_fx.runners.cli_runner import _normalize_reason
from agentic_fx.core.cli_bin import CliBinNotFound, resolve_cli_bin
# A-4 検収是正 (2026-08-22, B1): McpShimDispatcher の module level import。
# `_start_mcp_dispatcher` から使う。ToolRegistry も同様に module level へ
# 上げる (`_build_improve_registry` の型注釈・既定実装で使うため — 従来
# `_run_improve_mission` 内の関数内 import だったものを引き上げた)。
from agentic_fx.tools import mcp_spool
from agentic_fx.tools.mcp_shim import McpShimDispatcher
from agentic_fx.runners.base import TOOL_BUDGET_ABORT_PREFIX, is_tool_budget_abort
from agentic_fx.tools.registry import ToolRegistry, harness_fault
from agentic_fx.tools.mission_counters import MissionToolCounters
# [indicator-consumption-wiring] T3 Step 3-3: trade worker 分岐が
# `_build_trade_indicator_metas` から呼ぶ。テストが `mission_worker.
# plugin_loader` をモジュール属性として patch する前提でもある
# (循環 import は `uv run python -c "import agentic_fx.mission_worker"`
# で確認済み)。
from agentic_fx.tools import plugin_loader

if TYPE_CHECKING:
    from agentic_fx.core.contracts import Clock

_PR_SET_PDEATHSIG = 1


def _build_clock() -> "Clock":
    """本番は実時計を使う (I4 対応)。テストはこの関数を monkeypatch して
    `FixedClock` を注入できる (seam)。"""
    from agentic_fx.core.contracts import SystemClock
    return SystemClock()


_COUNTED_TRADE_TOOLS = ("get_ohlcv", "get_indicators", "get_econ_reactions")


def new_market_tool_counter() -> tuple[
        Callable[[str, bool, str | None], None], dict[str, int]]:
    """trade mission の tool 呼出し回数の hook と、その回数 dict を返す。

    registry の実行ごとに 1 回数える (引数不正・例外・error 応答も含む)。
    `get_econ_reactions` の回数は、反応統計を見た判断かどうかの判定に使う。"""
    calls = {name: 0 for name in _COUNTED_TRADE_TOOLS}

    def count(name: str, _ok: bool, _error: str | None) -> None:
        if name in calls:
            calls[name] += 1

    return count, calls


def _build_trade_indicator_metas(conn, plugins_dir, settings) -> list:
    """[indicator-consumption-wiring] §2.3: **これは producer とは別の
    composition root** — 子が handshake の `plugins_dir` から
    `approved_plugins` を再実行する。trade LLM 向けの参考情報
    (`get_indicators`) であり、producer との版ずれは許容する
    (strategy の解決はここでは行わない — 第 2 相は strategy にしか
    効かず、`market_tools` は indicator kind しか使わない)。

    `main()` の trade 分岐から呼ぶだけの薄い helper。**切り出しは
    ふるまいを変えない** — 切り出し前の `approved` 変数と同じ値を返す。
    """
    if plugins_dir is None:
        return []
    return [m for m in plugin_loader.approved_plugins(
                conn, plugins_dir, settings=settings).inventory.metas
            if m.kind == "indicator"]


def _improve_result_tool_calls(
        counters: MissionToolCounters, improve_backend: str) -> int | None:
    """A4 10 回目 #71 観測 B (2026-09-11): improve mission 終端 frame へ
    載せる registry tool 呼び出し総数。local backend では `None` (既存の
    local 終端 activity 行の文面を変えない — 「呼べるのに呼ばなかった」を
    判別する動機が無い)。それ以外の backend (claude/codex/opencode) では
    `counters.total_calls` をそのまま返す (0 も含め欠落させない)。"""
    if improve_backend == "local":
        return None
    return counters.total_calls


def _set_pdeathsig(sig: int) -> None:
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    if libc.prctl(_PR_SET_PDEATHSIG, sig, 0, 0, 0) != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, f"prctl(PR_SET_PDEATHSIG) failed: "
                             f"{os.strerror(errno)}")


def _set_resource_limits(*, as_mb: int, nofile: int, fsize_mb: int,
                         fsize_hard_bytes: int | None = None) -> None:
    """worker 自身の rlimit (soft = hard)。`fsize_hard_bytes` は CLI 隔離の経路だけが渡し、
    RLIMIT_FSIZE の hard をそこまで残す (soft は `fsize_mb` のまま)。launcher が mission cgroup の
    中で CLI の artifact を memfd に写すとき soft を hard まで上げ、写した後で 8 MiB に固定する。
    worker 自身は launcher を fork した直後に hard を soft まで下げる
    (`improve_isolation.pin_worker_fsize`)。"""
    import resource

    as_bytes = int(as_mb) * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_AS, (as_bytes, as_bytes))
    resource.setrlimit(resource.RLIMIT_NOFILE, (int(nofile), int(nofile)))
    fsize_bytes = int(fsize_mb) * 1024 * 1024
    fsize_hard = (fsize_bytes if fsize_hard_bytes is None
                  else max(fsize_bytes, int(fsize_hard_bytes)))
    resource.setrlimit(resource.RLIMIT_FSIZE, (fsize_bytes, fsize_hard))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

def _bootstrap_improve_profile(
    *, backend: str, mission_id: str, staging_dir: str,
    source_snapshot_dir: str, claude_bin: str | None, codex_bin: str | None,
    opencode_bin: str | None = None, codex_host_required: bool = True,
) -> None:
    """improve worker profile の bootstrap (プラン8, 設計書 §4.6)。

    `codex_host_required` が偽なのは canary (CLI 役が Python の ELF で、隣に
    code-mode host を持たない) だけ。実 mission では host を exec 閉包に入れる。

    **⚠ CRITICAL: Landlock は不可逆。この関数を呼ぶプロセスの生涯全体が
    制限される。テストから呼ぶ場合は必ず `subprocess` を経由し、
    in-process (pytest プロセス内) で実行してはいけない。**

    **構造的到達不能の 2 層防御**: ①接続情報の非提供 (handshake に
    db_path/plugins_dir が含まれない — `main()` の improve 分岐がこれらを
    一切参照しない) ②Landlock による FS 自己制限 (コードツリー読取 +
    venv/stdlib 読取 (裁定書 F-8/IM-2/P8-04 — 実行に必要な依存解決のため) +
    専用 workdir 読書きのみ allowlist、`data/` は遮断)。

    呼び出し時点の `Path.cwd()` は WorkerRunner が `cwd=` に渡した専用空
    workdir (呼び出し元の責務 — このプロセス自身は検証しない)。

    **Landlock 利用不能な環境では improve worker は起動拒否 (fail
    closed)** — trade profile は Landlock を任意 (RO 接続が主防御) と
    するが, improve profile は Landlock が唯一の FS 境界であるため必須。
    """
    if not landlock.is_available():
        raise RuntimeError(
            "Landlock is not available on this kernel/architecture — "
            "improve worker profile refuses to start without it "
            "(fail closed, 設計書 §4.6)")

    code_root = Path(__file__).resolve().parents[1]
    workdir = Path.cwd()
    venv_root = Path(sys.prefix).resolve()
    stdlib_root = Path(sysconfig.get_paths()["stdlib"]).resolve()
    base_prefix = Path(sys.base_prefix).resolve()
    read_only = [code_root, venv_root, stdlib_root]
    if base_prefix != venv_root:
        read_only.append(base_prefix)
    for sys_path in [Path("/usr/lib"), Path("/usr/share/zoneinfo"), Path("/etc")]:
        if sys_path.exists():
            read_only.append(sys_path)
    if Path("/run/systemd/resolve").exists():
        read_only.append(Path("/run/systemd/resolve"))
    if backend in ("claude", "opencode"):
        # opencode (bun/JSC) は /proc/self/maps 読取に失敗すると SIGABRT
        # (検収実測 2026-08-30: mmap 予約は全て成功した状態で maps/cgroup
        # EACCES 直後に自己 abort)。claude と同じリスク受容 (R10 参照)。
        # codex は /proc 不要 (A4 11 回目で反証、真因は RLIMIT_AS —
        # `tmp/codex-host-probe/findings.md` 2026-09-12)。従来の「codex
        # 0.150.1 の code-mode host も /proc/self/maps を読む」という
        # 主張 (SIGTRAP の引き金だという意味では) は単体切り分けの実測で
        # 否定された — Landlock + env + RLIMIT_AS 4096MB のみで同じ
        # SIGTRAP が再現する。ただし **/proc を外した対照は未実施** で
        # あり「codex に /proc が不要と証明された」わけではない
        # (findings.md 未証明の点 2)。ユーザー裁定 (2026-09-12) により、
        # [mission-prompt-in-argv-readable-via-proc] の露出面をこれ以上
        # 広げないため codex には付与しない。
        read_only.append(Path("/proc"))

    # staging_dir の相互照合 (§2.2): 末尾成分が mission_id と一致するか。
    # dirfd で開き所有者/mode/種別を再検証してから rw に加える。
    staging_path = Path(staging_dir).resolve()
    if staging_path.name != mission_id:
        raise RuntimeError(
            f"staging_dir {staging_path} does not match mission_id "
            f"{mission_id!r} — refusing to start (fail closed, 設計書 §2.2)")
    fd = os.open(str(staging_path), os.O_DIRECTORY | os.O_PATH)
    try:
        st = os.fstat(fd)
        if st.st_uid != os.getuid() or (st.st_mode & 0o777) != 0o700:
            raise RuntimeError(
                f"staging_dir {staging_path} failed re-verification "
                f"(uid/mode) — refusing to start (fail closed)")
    finally:
        os.close(fd)

    # source_snapshot_dir verification (Blocking 10)
    source_snapshot_path = Path(source_snapshot_dir).resolve()
    if (not source_snapshot_path.is_dir()
            or workdir.resolve() not in source_snapshot_path.parents
            and source_snapshot_path != workdir.resolve()):
        raise RuntimeError(
            f"source_snapshot_dir {source_snapshot_path} is not a real "
            f"directory under workdir {workdir} — refusing to start "
            "(fail closed, 設計書 §2.2)")

    closure = _exec_closure_for(
        backend, claude_bin=Path(claude_bin) if claude_bin else None,
        codex_bin=Path(codex_bin) if codex_bin else None,
        # opencode の既定 bin は "~/.opencode/bin/opencode" (チルダ入り)。
        # expanduser しないと後段の .resolve() が workdir 相対に化ける
        # (検収実測 2026-08-30: /tmp/afx-mission-*/~/.opencode/... で ENOENT)
        opencode_bin=(Path(opencode_bin).expanduser()
                      if opencode_bin else None), venv_root=venv_root,
        codex_host_required=codex_host_required)
    execute_dirs = list(closure.dirs)
    # `_exec_closure_for` の docstring どおり base_prefix は呼び出し側
    # (このモジュール) が合成する — venv の `sys.executable` が指す実体
    # (base_prefix 配下の実 python) を exec できないと venv 内 python の
    # 自己 exec が PermissionError になる (5-C 申し送り、Task 6
    # gate_pytest_worker.py の同型パターンと同じ)。
    if base_prefix != venv_root:
        execute_dirs.append(base_prefix)

    # PT_INTERP 解決は **Landlock 適用前・この境界で** 行う (5-C 改訂
    # 2026-08-22, 裁定 A)。非 ELF (`#!/usr/bin/env node` 型のシェバン
    # ラッパ等) は RuntimeError で fail closed — staging の uid/mode
    # 検証と同じ扱い。
    execute_files = landlock.interpreter_files_for(closure.targets)
    execute_files += [f for f in closure.files if f not in execute_files]

    # 段A 是正 (2026-08-30): `CliRunner._save_transcript` の既定保存先
    # (`<repo>/logs/mission-transcripts/`) を rw allowlist に加え、improve
    # profile でも mission transcript を保存できるようにする。Landlock は
    # 「存在しないディレクトリへのルール化」ができないため、適用**前**に
    # ここで pre-create する — 加えるのは `logs/mission-transcripts/`
    # **専用ディレクトリのみ** (`logs/` 全体には広げない、`workdir`/
    # `staging_path` と同じディレクトリ単位の rw 付与)。作成に失敗しても
    # bootstrap 自体は止めない — transcript 保存は診断用の best-effort
    # 機能であり、improve worker の起動可否を左右してはならない
    # (`CliRunner._save_transcript` 側の「保存失敗で mission を落とさない」
    # 規範と対称。作成できなければ rw allowlist にも加えない — 存在しない
    # dir はそもそもルール化できない)。
    # T1(a): `cli_runner._TRANSCRIPT_DIR_DEFAULT` を都度参照する (値コピー
    # にしない) — 同一プロセス内の monkeypatch (`tests/conftest.py`) にも
    # `AGENTIC_FX_MISSION_TRANSCRIPTS_DIR` 環境変数経由の子プロセス隔離
    # (別プロセスで起動される bootstrap probe 用) にも両方追従する。
    #
    # 検収是正 C4 (codex 1 周目 Important, 2026-09-12): 上記の環境変数
    # override は任意の値を受け付けるため、`AGENTIC_FX_MISSION_
    # TRANSCRIPTS_DIR` が `data/` 配下 (例 `data/x/y`) を指すと、下の
    # `mkdir(parents=True)` が **`_assert_allowlist_excludes_data_dir`
    # (272 行) より前に実行される**ため、fail closed で弾かれる前に
    # `data/` 配下のディレクトリが実際に作られてしまっていた (assert 自体
    # は最終的に拒否するが、mkdir という副作用は防げていなかった)。
    # mkdir の**前**に `_guarded_data_dir()` の祖先・一致・子孫であるかを
    # 確認し (`_assert_allowlist_excludes_data_dir` と同じ判定 —
    # 一致/祖先/子孫の 3 方向)、該当すれば mkdir も allowlist 追加もせず
    # skip する。既存の「作成できなければ rw allowlist にも加えない」
    # 規範 (直後の `except OSError` 節) と同じ scope — transcript 保存は
    # 診断用の best-effort 機能であり、improve worker の起動可否を
    # 左右してはならない。
    extra_rw_paths: list[Path] = []
    transcript_dir = cli_runner._TRANSCRIPT_DIR_DEFAULT
    guarded_data_dir = _guarded_data_dir()
    resolved_transcript_dir = transcript_dir.resolve()
    if (resolved_transcript_dir == guarded_data_dir
            or resolved_transcript_dir in guarded_data_dir.parents
            or guarded_data_dir in resolved_transcript_dir.parents):
        # codex 2 周目 Minor M2 (2026-09-12): 旧文言の「(fail closed)」は
        # improve worker の起動そのものを拒否しているように読めるが、
        # ここは transcript 保存 (best-effort 機能) だけを諦めて bootstrap
        # 自体は継続する分岐 — 「fail closed」という語で worker 起動拒否と
        # 誤読されないよう、継続する事実を明示する文言に変更する。
        logging.getLogger("agentic_fx.mission_worker").warning(
            "mission transcript dir (%s) resolves under the guarded data "
            "dir (%s) — protected path excluded; continuing without "
            "transcript persistence (mkdir/rw allowlist skipped, "
            "test-hygiene C4)", resolved_transcript_dir, guarded_data_dir)
    else:
        try:
            transcript_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        else:
            extra_rw_paths.append(transcript_dir)

    _assert_allowlist_excludes_data_dir(
        read_only + [workdir, staging_path] + extra_rw_paths
        + execute_dirs + execute_files,
        guarded_data_dir=_guarded_data_dir())
    # 試験の process の thread 数の上限に使う。掛けた後は `/proc` を読めない backend がある
    worker_limits.remember_thread_total()
    try:
        # `/dev` は directory で許さず、landlock 側の固定表の file 規則だけ
        # (ABI 8 未満はここで起動拒否)
        landlock.restrict_to(
            read_only_paths=read_only,
            read_write_paths=[workdir, staging_path] + extra_rw_paths,
            execute_paths=execute_dirs, execute_file_paths=execute_files,
            device_rules=True)
    except landlock.LandlockUnavailable as e:
        raise RuntimeError(
            f"Landlock restriction failed (syscall error): {e} "
            "(improve worker profile refuses to continue, fail closed)") from e


def _guarded_data_dir() -> Path:
    """遮断対象である `data/` の位置を、**handshake からではなくこのモジュール
    自身の配置から**導く (`<repo>/src/agentic_fx/mission_worker.py` →
    `<repo>/data`)。

    improve worker は接続情報を渡されない (防御層①) ので `root` を知らない。
    それでも「**許可してはいけない場所**」は知ることができる — 知るのが禁止
    なのは到達手段であって、禁止領域の座標ではない。

    **`code_root` から導いてはいけない** (レビュー 1 周目の KAT が「`parents[1]`
    と `parents[2]` で 2 段違うのは紛らわしい」と指摘した点への回答): この
    ガードが塞いでいる事故の 1 つは **`code_root` の計算を誤って広げること**
    そのもの (段0 M14)。`data/` の位置を `code_root` から導くと、`code_root`
    がずれたときにガードの基準も一緒にずれて**検査が空振りする**。両者は
    意図的に独立の式で、`__file__` という同じ 1 点からそれぞれ導く。
    """
    return Path(__file__).resolve().parents[2] / "data"


class ExecClosure(NamedTuple):
    """`_exec_closure_for` の返り値 (プラン10 Task 5 5-C 改訂, 2026-08-22,
    裁定 A)。`dirs` はディレクトリ単位で EXECUTE を与える対象、`targets` は
    exec される実ファイル (PT_INTERP 解決の入力) — 「ディレクトリ単位の
    EXECUTE」と「ファイル単位の EXECUTE」というマスク差 (= セキュリティ上の
    差異) を型に残す。PT_INTERP 解決 (I/O) は `_bootstrap_improve_profile`
    側で行う (`_exec_closure_for` 自身は I/O をしない純関数のまま)。"""
    dirs: list[Path]
    targets: list[Path]
    #: ディレクトリを介さずファイル単位で EXECUTE を与える実ファイル (`targets` の部分集合)
    files: tuple[Path, ...] = ()


def _exec_closure_for(backend: str, *, claude_bin: Path | None,
                      codex_bin: Path | None, venv_root: Path,
                      opencode_bin: Path | None = None,
                      codex_host_required: bool = True) -> ExecClosure:
    """§2.2 の表。**local backend には EXECUTE をディレクトリ単位で `/usr/lib`
    に与えない** — 与えると `/usr/lib` 配下に実体を持つ実行ファイル
    (uutils coreutils 等) がすべて exec 可能になり、shell 遮断が無効化される
    (実測、5-C 改訂 2026-08-22)。動的ローダは**実ファイル 1 個**を
    `execute_file_paths` で付与する (呼び出し側が `targets` から
    `landlock.interpreter_files_for` で解決する)。共有ライブラリの
    mmap(PROT_EXEC) に EXECUTE は不要 (READ_FILE で足りる — `/usr/lib` は
    read_only 側に残す)。

    **claude/codex は従来どおり `/usr/lib` を含む** (裁定 4) — これらは
    §2.1-5 により `/usr/bin` + shell を意図的に許可しており、`/usr/lib` を
    落とすと `git submodule` (`/usr/lib/git-core/`) 等が壊れる一方、
    得られる安全性はほぼ無い。

    I/O はしない (PT_INTERP 解決は呼び出し側)。
    """
    dirs: list[Path] = [venv_root]                     # base_prefix は呼び出し側で合成
    targets: list[Path] = [Path(sys.executable).resolve()]
    files: list[Path] = []
    if backend in ("claude", "codex", "opencode"):
        dirs.append(Path("/usr/bin"))
        if Path("/bin").is_dir() and not Path("/bin").is_symlink():
            dirs.append(Path("/bin"))
        for p in (Path("/usr/lib"), Path("/usr/lib64")):
            if p.exists():
                dirs.append(p)
    if backend == "claude" and claude_bin is not None:
        assert claude_bin.is_absolute(), "claude_bin must be absolute"
        real = claude_bin.resolve()
        dirs.append(real.parent)
        targets.append(real)
    if backend == "codex" and codex_bin is not None:
        real = codex_bin.resolve()
        targets.append(real)
        if not codex_host_required:
            dirs.append(real.parent)
        else:
            files.append(real)
            host = real.parent / "codex-code-mode-host"
            if not host.is_file():
                raise RuntimeError("codex code-mode host is missing")
            targets.append(host)
            files.append(host.resolve())
    if backend == "opencode" and opencode_bin is not None:
        real = opencode_bin.resolve()
        dirs.append(real.parent)
        targets.append(real)
    return ExecClosure(dirs=dirs, targets=targets, files=tuple(files))


class _RagRpcProxy:
    """`news_tools.build(rag)`/`reflection_tools.build(conn, rag, pairs)`
    が要求する duck-type 契約 (`search_news`/`search_reflections`) のみを
    実装する (chromadb PersistentClient は多プロセス同時アクセス非対応 —
    設計書 §4.4)。`tool_rpc` は常に同時 1 件以下、同期ブロッキング待ち
    (設計書 §4.3)。

    `out_seq` (CR-3 対応) — 子→親方向 (`ready`/`event`/`tool_rpc`/
    `result`) の全フレームは `main()` が保持する単一の `SeqTracker` を
    共有する。`_RagRpcProxy` が自前の独立した `SeqTracker` を持つと、
    親側 `WorkerRunner.in_seq` (子→親の全フレーム種別を単一トラッカーで
    検証 — 設計書 §4.3 codex M2-1) の期待値と衝突し、RAG 検索ツールを
    使う Mission が初回呼出しで必ず `ProtocolError` になっていた
    (レビュー CR-3)。

    `in_seq` (I2 対応) — 親→子方向 (`tool_rpc_result`) 専用の受信検証
    トラッカー。`main()` が `handshake` の検証にも同じインスタンスを
    使う (親→子方向は 1 起点で共通)。**この共有の帰結として、本番では
    親が送る最初の `tool_rpc_result` の seq は 2 になる** (seq=1 は
    handshake が消費済み) — Task 10 の親側実装はこれに合わせること。"""

    def __init__(self, write_fn: Callable[[dict], None],
                read_fn: Callable[[], dict | None],
                out_seq: SeqTracker, in_seq: SeqTracker) -> None:
        self._write = write_fn
        self._read = read_fn
        self._out_seq = out_seq
        self._in_seq = in_seq
        self._rpc_counter = 0

    def _call(self, name: str, args: dict) -> Any:
        self._rpc_counter += 1
        rpc_id = str(self._rpc_counter)
        # レビュー 1 周目 (codex I-2): seq は**送出が成功してから**進める。
        # 先に消費すると、write/flush が失敗したときにその seq が wire に
        # 出ないまま欠番になり、次に成功したフレームを親の `SeqTracker` が
        # reject する。
        seq = self._out_seq._expected  # noqa: SLF001 — 送出側は採番に使う
        self._write({"type": "tool_rpc", "seq": seq,
                     "rpc_id": rpc_id, "name": name, "args": args})
        self._out_seq._expected += 1  # noqa: SLF001
        response = self._read()
        if response is None:
            raise RuntimeError("parent closed the pipe while awaiting tool_rpc_result")
        # I2 対応: type/seq を検証してから中身を信用する。
        if response.get("type") != "tool_rpc_result":
            raise ProtocolError(
                f"expected tool_rpc_result, got {response.get('type')!r}")
        self._in_seq.check(response.get("seq"))
        if response.get("rpc_id") != rpc_id:
            raise RuntimeError(
                f"tool_rpc_result rpc_id mismatch: expected {rpc_id}, "
                f"got {response.get('rpc_id')!r}")
        if not response.get("ok"):
            raise RuntimeError(str(response.get("error", "rag rpc failed")))
        return response.get("result")

    def search_news(self, query: str, n: int = 5) -> list[dict]:
        return self._call("search_news", {"query": query, "n": n})

    def search_reflections(self, query: str, n: int = 5) -> list[dict]:
        return self._call("search_reflections", {"query": query, "n": n})


def _make_on_message(protocol_out: Any, out_seq: SeqTracker) -> Callable[[dict], None]:
    """`LocalRunner(on_message=...)` に渡すコールバックを組み立てる
    (I6 対応 — 独立関数に切り出してあるのは単体テストで `os._exit` を
    monkeypatch し、write 失敗時の fail-closed 経路を `main()` 全体を
    実行せずに検証するため)。"""
    def on_message(msg: dict) -> None:
        try:
            _send_frame(protocol_out, out_seq, {"type": "event", "message": msg})
        except Exception:  # noqa: BLE001 — I6 対応 (fail closed)
            # LocalRunner._sink (Task 6) は on_message の例外を握って
            # run() を継続する契約 — しかし event フレームを送れないまま
            # 実行を続けると、親は transcript の一部を永久に受け取れない
            # (レビュー I6)。fail-soft に「継続」させず、このプロセスを
            # 即座に終了する (親は EOF/予期しない終了として Mission を
            # 失敗させる — 既に壊れた状態で run() を続けても無意味)。
            #
            # レビュー 2 周目 (codex) 以降、transport 失敗は
            # `_write_frame_or_die` がプロセスごと落とすため、この節へ
            # 実際に到達するのは **serialize 失敗** (transcript の message
            # が JSON にならない) のとき。その場合 seq は未消費なので
            # 欠番にはならないが、送れなかった事実は変わらないので
            # 同じく fail closed にする。
            os._exit(1)
    return on_message


def _protect_protocol_stdout() -> Any:
    """JSON 行プロトコル専用の書き込み先を確保し、fd 1 (stdout) を fd 2
    (stderr) へ付け替えて返す (`plugin/worker.py:_protect_protocol_stdout`
    と同じパターン — import 済みライブラリの意図しない `print`/警告出力が
    プロトコルの JSON 1 行ストリームに混ざるのを防ぐ)。**何よりも先に**
    (`read_frame` より前) 呼ぶ — import 時の副作用による stdout 汚染も
    ここで防がれる対象に含める。
    """
    protocol_out = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    return protocol_out


def _make_rpc_client(protocol_out: Any, out_seq: SeqTracker,
                     in_seq: SeqTracker,
                     read_fn: Callable[[], dict | None] | None = None,
                     ) -> Callable[[str, dict], Any]:
    """`run_backtest`/`analyze_corr` の親呼び出し RPC client。フレーム
    送受信の規律 (rpc_id 採番・seq 検証・エラー伝播) は `_RagRpcProxy._call`
    (:307-330) と一字一句同じにする。呼び出し元
    (`_build_improve_registry` が組む registry の `rpc_handlers`) は
    `McpShimDispatcher._call_lock` (`tools/mcp_shim.py`) 経由で常に
    同時 1 件以下しか呼ばれない — `_RagRpcProxy` が単一の
    `sys.stdin.buffer` 読取を安全に共有できているのと同じ前提。"""
    rpc_counter = {"n": 0}
    # 隔離の経路では stdin の読み手が 1 本 (`StdinRouter`) で、seq もそこで検査済み
    routed = read_fn is not None

    def broken(error: Exception) -> Exception:
        # 親との経路の故障は候補と無関係。型と文面は変えずに欄だけ足す
        error.tool_fault = harness_fault(
            retryable=False, next_action="この道具は使わず、最終出力を出してください")
        return error

    def call(name: str, args: dict) -> Any:
        rpc_counter["n"] += 1
        rpc_id = str(rpc_counter["n"])
        seq = out_seq._expected  # noqa: SLF001 — 送出側は採番に使う
        _send_frame(protocol_out, out_seq,
                   {"type": "tool_rpc", "rpc_id": rpc_id, "name": name,
                    "args": args})
        response = read_fn() if routed else read_frame(sys.stdin.buffer)
        if response is None:
            raise broken(RuntimeError(
                "parent closed the pipe while awaiting tool_rpc_result"))
        if response.get("type") != "tool_rpc_result":
            raise broken(ProtocolError(
                f"expected tool_rpc_result, got {response.get('type')!r}"))
        if not routed:
            in_seq.check(response.get("seq"))
        if response.get("rpc_id") != rpc_id:
            raise broken(RuntimeError(
                f"tool_rpc_result rpc_id mismatch: expected {rpc_id}, "
                f"got {response.get('rpc_id')!r}"))
        if not response.get("ok"):
            error = RuntimeError(str(response.get("error", "rpc failed")))
            # 原因は親が知っている。無ければ付けない
            error.tool_fault = response.get("fault")
            raise error
        return response.get("result")
    return call


def _build_improve_registry(*, settings: Any, workdir: Path, staging_dir: Path,
                            source_snapshot_dir: Path,
                            rpc_client: Callable[[str, dict], Any],
                            inventory_view: dict | None = None,
                            ) -> tuple[ToolRegistry, MissionToolCounters]:
    """improve profile 用 `ToolRegistry` の構築 (A-4 検収是正、裁定 R-D2)。

    子 ledger は遮断の二重防御用で、親 ledger とは別なので DB に二重記録しない。

    A14 裁定 (2026-08-28、束D検収 verified-local-round1.md §7):
    `rpc_client` を必須引数化した。旧実装は `rpc_client=None` の既定値で
    空 `ToolRegistry()` を返す fail-open 経路を持っていた (Task 4/A-4 段階
    の互換 seam) が、対して `tools/mission_registry.py::build_mission_
    registry` は `rpc_handlers is None` で `ValueError` を送出する
    (fail closed) — 非対称だった。本番の唯一の呼び出し
    (`_run_improve_mission`) は常に `_make_rpc_client(...)` の戻り値を
    渡すため実害は無かったが、既定値を消して呼び出し元に明示させる。"""
    from agentic_fx.loops.improve_rpc_ledger import ImproveRpcLedger
    from agentic_fx.tools.mission_registry import build_mission_registry
    counters = MissionToolCounters(budget=settings.improve.tool_budget)

    child_ledger = ImproveRpcLedger(rpc_timeout_sec_by_kind={
        "run_backtest": settings.improve.backtest_rpc_timeout_sec,
        "analyze_corr": settings.improve.backtest_rpc_timeout_sec})
    registry = build_mission_registry(
        "improve", None, settings, None, None, activity=None,
        staging_dir=staging_dir, source_snapshot_dir=source_snapshot_dir,
        ledger=child_ledger,
        # RPC 契約 (run8 是正 [analyze-corr-rpc-double-unwrap]、2026-09-09): `tool_rpc`
        # フレームの `args` は**親 tooldef のキーワード引数 dict** — 親の
        # `build_ledger_wrapped_rpc_handlers` が `func(**args)` で展開する。
        # run_backtest の子 handler は既に {"name","pair"} (= kwargs) を受けるが、
        # analyze_corr の子 handler は `request` の**中身**を受けるので、ここで
        # `{"request": …}` に包む。包み忘れは本番で 100% TypeError になる
        # (run8 #65: 293/293 失敗)。全 RPC 種別の契約テスト:
        # tests/test_mission_worker.py::test_every_improve_rpc_crosses_child_frame_and_parent_wrapper
        rpc_handlers={"run_backtest": lambda a: rpc_client("run_backtest", a),
                     "analyze_corr": lambda a: rpc_client("analyze_corr", {"request": a})},
        counters=counters, inventory_view=inventory_view, work_dir=workdir)
    return registry, counters


# handshake から受けた mission nonce。main() の間だけ保持し、spool root 名・mission
# cgroup 名・launcher の status protocol の nonce をこの 1 個から導く。
_mission_nonce: MissionNonce | None = None


def _accept_mission_nonce(handshake: dict) -> MissionNonce:
    """handshake の `mission_nonce` を 1 回だけ読む。形式違反は `ProtocolError`。

    キーそのものが無い handshake (field を持たない送り手) では、従来どおり worker が
    作る。WorkerRunner は全 profile で必ず送る。"""
    global _mission_nonce
    if HANDSHAKE_NONCE_FIELD in handshake:
        nonce = parse_mission_nonce(handshake[HANDSHAKE_NONCE_FIELD])
    else:
        nonce = MissionNonce(os.urandom(16).hex())
    _mission_nonce = nonce
    return nonce


def _mission_spool_nonce() -> str:
    """MCP spool root の名前に使う mission nonce (128 bit)。

    main() の中では handshake で受けた値。handshake の外の単体呼び出しでは都度作る。"""
    if _mission_nonce is not None:
        return _mission_nonce.spool_name
    return os.urandom(16).hex()


def _create_mcp_spool_root(workdir: Path) -> mcp_spool.SpoolRoot:
    """`workdir/afx-spool/<nonce>/` を 0700 で新設する。作れなければ
    `SpoolCreateFailed` (`spool_create_failed`) で mission を始めない。
    path は `mcp_spool.mcp_spool_dir` の 1 関数から導出し、CLI に渡す MCP
    設定の引数も同じ値 (`SpoolDispatcher.spool_dir`) を使う。"""
    return mcp_spool.SpoolRoot.create(workdir, _mission_spool_nonce())


def _start_mcp_dispatcher(
    *, workdir: Path, registry: ToolRegistry,
    after_send: Callable[[], None] | None = None,
    spool_root: mcp_spool.SpoolRoot | None = None,
    on_fatal: Callable[[str], None] | None = None,
    on_observe: Callable[[str, list[str]], None] | None = None,
) -> mcp_spool.SpoolDispatcher:
    """MCP の spool dispatcher を起動して返す (設計書 §1.6、spool 契約)。

    spool root の作成は呼び出しスレッドで同期に行い、失敗はそのまま
    `SpoolCreateFailed` で伝える — 黙って進むと CLI は tool 0 個で走る。
    この関数が返った時点で spool directory は在り、dispatcher の thread は
    起動済みなので、呼び出し元が `ready` を送る時点で shim の要求は処理
    される (子は「spool + registry 構築 → ready 送出 → go 待ち」の順)。
    `spool_root` を渡せば (Landlock の前に作った root) それを使う。
    """
    root = spool_root if spool_root is not None else _create_mcp_spool_root(workdir)
    mcp = McpShimDispatcher(registry=registry, allowed=registry.names(),
                            after_send=after_send)
    dispatcher = mcp_spool.SpoolDispatcher(root, mcp.respond, on_fatal=on_fatal)
    mcp.record = dispatcher.record_current
    mcp.on_observe = on_observe
    dispatcher.start()
    return dispatcher


def _mcp_observation_sender(protocol_out: Any, out_seq: SeqTracker | None,
                            ) -> Callable[[str, list[str]], None] | None:
    """成功した MCP 応答を、worker 自身の event として親へ送る。

    CLI の stdout の event は worker がもう一度包んで送るので、ここで送る 1 重の包みの event
    とは親で区別できる (CLI が同じ文字列を出しても観測にならない)。"""
    if protocol_out is None or out_seq is None:
        return None

    def send(kind: str, names: list[str]) -> None:
        try:
            _send_frame(protocol_out, out_seq, {"type": "event", "message": {
                "role": "system",
                "content": json.dumps({"_mcp_observed": {"kind": kind, "tools": names}})}})
        except Exception:  # noqa: BLE001 — 観測の送出失敗で MCP の応答を止めない
            pass
    return send


def _attach_mcp_dispatcher(runner: Any,
                           dispatcher: mcp_spool.SpoolDispatcher) -> None:
    """runner に dispatcher と spool directory を持たせる。CLI runner は
    `mcp_spool_dir` を MCP 設定の引数に使う。"""
    runner._afx_mcp_dispatcher = dispatcher
    runner.mcp_spool_dir = dispatcher.spool_dir


def _stop_mcp_dispatcher(runner: Any) -> None:
    dispatcher = getattr(runner, "_afx_mcp_dispatcher", None)
    if dispatcher is not None:
        dispatcher.stop()


def _spool_failure(runner: Any) -> str | None:
    dispatcher = getattr(runner, "_afx_mcp_dispatcher", None)
    return None if dispatcher is None else dispatcher.failure_reason


def _wait_for_go(in_seq: "SeqTracker", timeout_sec: float) -> bool:
    """`ready` 送出後、`go` フレーム (裁定 RW1) を受信するまで待つ。
    `worker_startup_timeout_sec` 内に届かなければ False を返す — 呼び出し
    元 (`main()`) はこの場合 Mission もツールも実行せず、`result` フレーム
    も送らずに終了する (`go` 前は副作用ゼロ、設計書 §1)。

    `sys.stdin.buffer` の `readline()` はブロッキングであり、かつ
    `BufferedReader` の内部先読みが `select()` の fd 監視をすり抜けうる
    (`go` が届いた時点で既に内部バッファへ読み込まれている可能性がある)
    ため、`select`/`signal.alarm` ではなく**別スレッド + `queue.Queue`**
    でタイムアウトを実装する (`worker_runner.py` の `_wait_with_stop` と
    同じ発想 — daemon thread がタイムアウト後もブロックし続けても、
    プロセス終了時に道連れで消える、FC-1 と同型の許容)。"""
    result_queue: "queue.Queue[dict | None]" = queue.Queue(maxsize=1)

    def _reader() -> None:
        try:
            frame = read_frame(sys.stdin.buffer)
        except ProtocolError:
            frame = None
        result_queue.put(frame)

    threading.Thread(target=_reader, daemon=True,
                     name="afx-mission-go-waiter").start()
    try:
        frame = result_queue.get(timeout=timeout_sec)
    except queue.Empty:
        return False  # worker_startup_timeout_sec 超過 — 副作用ゼロで終了
    if frame is None or frame.get("type") != "go":
        return False  # EOF (親が落ちた) / 不正フレーム — fail closed
    in_seq.check(frame.get("seq"))
    return True


def _run_improve_mission(
    *, settings: Any, workdir: Path, staging_dir: str,
    source_snapshot_dir: str, protocol_out: Any = None, out_seq: Any = None,
    in_seq: Any = None, inventory_view: dict | None = None,
    spool_root: mcp_spool.SpoolRoot | None = None,
    launch: Any = None,
    rpc_read: Callable[[], dict | None] | None = None,
    isolation_fault: Callable[[], str | None] | None = None,
    build_runner: Callable[..., Any] | None = None,
) -> Any:
    """improve profile での runner 構築・Mission 実行 (Step 7d + A-4 検収
    是正 Step 7a/7b)。

    `_build_improve_registry` で registry を組み立て、`_start_mcp_dispatcher`
    で同じ `workdir` の MCP spool に dispatcher を起動してから、factory.build_runner
    経由で backend (local/claude/codex) を選択し runner を構築する。
    unit test は protocol_out/out_seq をデフォルト None で呼び出し、
    monkeypatch で factory.build_runner (と必要なら `_build_improve_registry`)
    を spy/差し替えする。main() は実際の値を渡し、返された runner を run する。

    段 0 申し送り 2: `_start_mcp_dispatcher` の戻り値 (dispatcher) を
    `runner` に紐づけて呼び出し元へ返す — `_run_improve_mission` 自身は
    Mission を実行しない (呼び出し元の `main()` が `runner.run(mission)`
    する) ため、dispatcher の close は呼び出し元の責務。旧実装は戻り値を
    破棄しており、参照が dispatcher の daemon thread (bound method)
    だけになるため、GC のタイミングに dispatcher の生死が暗黙に依存していた。
    `runner._afx_mcp_dispatcher` に保持することで、既存の `runner = ...`
    呼び出し側 (テスト含む) の呼び出し形は変えずに済む。

    :param settings: Settings インスタンス
    :param workdir: Mission 実行用 workdir (Landlock rw 許可範囲)
    :param protocol_out: stdout プロトコル出力 (main で生成、フレーム送信用)
    :param out_seq: SeqTracker インスタンス (protocol_out 送信時に採番用)
    :param spool_root: Landlock の前に作った MCP spool root (省略時は
        ここで作る)
    :return: AgentRunner インスタンス (`_afx_mcp_dispatcher` 属性に
        `SpoolDispatcher`、`mcp_spool_dir` 属性に spool directory を保持する)
    """
    rpc_client = _make_rpc_client(protocol_out, out_seq, in_seq, read_fn=rpc_read)
    registry, counters = _build_improve_registry(
        settings=settings, workdir=workdir, staging_dir=Path(staging_dir),
        source_snapshot_dir=Path(source_snapshot_dir), rpc_client=rpc_client,
        inventory_view=inventory_view)
    spool_fatal: list[str] = []

    def on_spool_fatal(reason: str) -> None:
        # spool の異常 (`spool_flood`) は mission failure。CLI を止めるため
        # budget 打ち切りと同じ abort 経路を使い、理由は spool 側を優先する。
        spool_fatal.append(reason)
        counters.abort_event.set()

    dispatcher = _start_mcp_dispatcher(
        workdir=workdir, registry=registry,
        after_send=counters.fire_if_pending, spool_root=spool_root,
        on_fatal=on_spool_fatal, on_observe=_mcp_observation_sender(protocol_out, out_seq))
    on_message = _make_on_message(protocol_out, out_seq)

    def abort_reason() -> str:
        # 隔離の障害 (supervisor / proxy / afx の deadline) を最優先にする
        fault = isolation_fault() if isolation_fault is not None else None
        if fault is not None:
            return fault
        if spool_fatal:
            return spool_fatal[0]
        return f"{TOOL_BUDGET_ABORT_PREFIX}{counters.abort_trigger or ''}"

    extra = {"launch": launch} if launch is not None else {}
    runner = (build_runner or runner_factory.build_runner)(
        "improve", settings, registry, workdir=workdir,
        on_message=on_message,
        # precheck 2026-08-22 pass2: RB3 (裁定 R1 の 2 段配線のうち後段) — CLI
        # (claude/codex) が spawn した子の pgid を、既存の out_seq フレーム
        # 送出経路 (_send_frame) に相乗りさせて親 (WorkerRunner) へ通知する。
        # local backend では build_runner がこの引数を無視するため無害。
        cli_started_sink=lambda pgid: _send_frame(
            protocol_out, out_seq, {"type": "cli_started", "pgid": pgid}),
        abort_event=counters.abort_event,
        abort_reason_fn=abort_reason,
        after_tool_call=counters.fire_if_pending, **extra)
    _attach_mcp_dispatcher(runner, dispatcher)
    runner._afx_mission_counters = counters
    return runner


# M1 是正 (プラン10 束D round1、verified-codex-round1.md、2026-08-28):
# `_wait_for_go` の完全重複定義 (`656a5dc` での再転写混入、`5723ad8` の
# 初出が正) をここで削除した。使用点 (`main()`) は前方の定義 (裁定名
# 「RW1」を明記した docstring の方) を束縛する。挙動・テストとも不変
# (本文は完全同一、差分は docstring 1 行のみだった)。


def main(*, build_runner: Callable[..., Any] | None = None) -> None:
    """`build_runner` は improve の runner の組み立ての差し替え (試験だけが渡す)。"""
    protocol_out = _protect_protocol_stdout()

    # I2 対応: 親→子方向 (handshake/tool_rpc_result) 専用の受信検証
    # トラッカー。handshake は常に seq=1 (親の唯一の起動時送出)。
    in_seq = SeqTracker()
    # CR-3 対応: 子→親方向の ready/event/tool_rpc/result は 1 起点の単一
    # カウンタを共有する (設計書 §4.3 codex M2-1、親側 WorkerRunner.in_seq
    # がそう検証する)。レビュー 1 周目 (codex I-2) で `main()` の先頭へ
    # 移動した — 外側 `except` からも採番できる必要があるため。
    out_seq = SeqTracker()
    ready_sent = False
    market_tool_calls: dict[str, int] | None = None
    # 隔離の経路で起こす stdin の読み手 (daemon thread)
    router = None
    #: router を起こした経路の終了 code (main を抜けようとしている例外から決める)
    exit_code = 0
    global _mission_nonce, _isolation_close_failed
    _mission_nonce = None
    _isolation_close_failed = False
    try:
        # レビュー 1 周目 (codex I-1): handshake の読み取りを `try` の**内側**
        # へ移した。旧実装は `try` の外で `read_frame` を呼んでいたため、
        # 不正 JSON の handshake が `ProtocolError` を素通しさせて traceback
        # で異常終了し、**`ready: ok=False` を一切返さなかった** (親からは
        # 起動 timeout と区別がつかない)。EOF (None) は従来どおり正常終了。
        handshake = read_frame(sys.stdin.buffer)
        if handshake is None:
            return
        if handshake.get("type") != "handshake":
            raise ProtocolError(
                f"expected handshake, got {handshake.get('type')!r}")
        in_seq.check(handshake.get("seq"))
        _accept_mission_nonce(handshake)

        expected_parent_pid = handshake["expected_parent_pid"]
        _set_pdeathsig(signal.SIGTERM)
        if os.getppid() != expected_parent_pid:
            # 設計書 §4.8 codex I2-4: prctl 設定前に親が死んで再親付け
            # されたレース。ready を送らずに即終了する (親の起動 timeout
            # がこれを検出する)。
            return
        settings_dict = handshake["settings"]
        worker_profile = handshake["worker_profile"]
        if worker_profile == "improve":
            improve_backend = settings_dict["runner"]["improve"]["backend"]
            codex_host_required = True
            if improve_backend == "claude":
                configured_claude_bin = settings_dict["runner"]["claude"]["bin"]
                claude_bin = None
                codex_bin = None
                # 検収是正 (2026-08-30): opencode_bin の代入漏れ — この分岐
                # だけ未代入だと backend=claude が UnboundLocalError で死ぬ
                opencode_bin = None
            elif improve_backend == "codex":
                claude_bin = None
                codex_bin = settings_dict["runner"]["codex"]["bin"]
                opencode_bin = None
            elif improve_backend == "opencode":
                claude_bin = None
                codex_bin = None
                opencode_bin = settings_dict["runner"]["opencode"]["bin"]
            else:
                claude_bin = None
                codex_bin = None
                opencode_bin = None
            # afx が admission を通したときだけ、CLI を隔離の下で起こす
            isolation_spec = None
            if improve_isolation.HANDSHAKE_FIELD in handshake:
                isolation_spec = improve_isolation.parse_isolation_field(
                    handshake[improve_isolation.HANDSHAKE_FIELD])
                if isolation_spec.backend != improve_backend:
                    raise ProtocolError("isolation backend differs from runner.improve.backend")
                # cgroup・spool・launcher の nonce は afx が発行した 1 個から導く (worker が作らない)
                if HANDSHAKE_NONCE_FIELD not in handshake:
                    raise ProtocolError(f"isolation requires {HANDSHAKE_NONCE_FIELD}")
                if isolation_spec.kind == improve_isolation.KIND_CANARY:
                    # canary の CLI 役は Python の ELF (試験 script を -c で渡す)。
                    # 隣に code-mode host は無いので、codex でも host を要求しない
                    codex_host_required = False
                    canary_bin = os.path.realpath(sys.executable)
                    claude_bin = canary_bin if improve_backend == "claude" else None
                    codex_bin = canary_bin if improve_backend == "codex" else None
                    opencode_bin = canary_bin if improve_backend == "opencode" else None
            if improve_backend == "claude" and claude_bin is None:
                claude_bin = resolve_cli_bin(configured_claude_bin)
                if claude_bin is None:
                    raise CliBinNotFound(configured_claude_bin)
                settings_dict["runner"]["claude"]["bin"] = str(claude_bin)
            # MCP の spool root は Landlock を掛ける前に作り、dirfd を保持する。
            spool_root = _create_mcp_spool_root(Path.cwd())
            isolation = None
            if isolation_spec is not None:
                artifact_bin = {"claude": claude_bin, "codex": codex_bin,
                                "opencode": opencode_bin}[improve_backend]
                # mission cgroup・artifact fd・proxy listener・NETLINK_SOCK_DIAG も Landlock の前
                isolation = improve_isolation.WorkerIsolation.prepare(
                    isolation_spec, _mission_nonce, str(artifact_bin))
            _bootstrap_improve_profile(
                backend=improve_backend,
                mission_id=handshake["mission_id"],
                staging_dir=handshake["staging_dir"],
                source_snapshot_dir=handshake["source_snapshot_dir"],
                claude_bin=claude_bin, codex_bin=codex_bin,
                opencode_bin=opencode_bin, codex_host_required=codex_host_required)
            # 検収実測 (2026-08-30): opencode (bun/JSC) は `run` 時に巨大な
            # 仮想アドレス予約を行う (strace 実測: 8GB 一括 (gigacage)、
            # 16GB 制限下では 128GB 一括の arena 予約が ENOMEM → SIGABRT)。
            # 予約は仮想アドレスのみで実メモリ消費ではないが、この規模では
            # RLIMIT_AS は封じ込めとして機能しない — opencode backend の
            # ときだけ 256GB へ引き上げる (実質的な暴走抑止は NOFILE/FSIZE/
            # timeout が担う)。他 backend の既定 4096MB は緩めない。
            # codex 0.150.1 の code-mode host (V8) は 12〜14 GB の仮想アド
            # レスを予約する。4096 MB では `Failed to reserve the virtual
            # address space for the V8 sandbox` → int3 SIGTRAP、
            # `tmp/codex-host-probe/findings.md` 2026-09-12。
            as_mb = settings_dict["worker"]["child_as_mb"]
            if improve_backend in ("opencode", "codex"):
                as_mb = max(as_mb, 262144)
            # 隔離の経路では launcher が artifact を memfd に写せるよう FSIZE の hard を残す
            fsize_kw = ({"fsize_hard_bytes": isolation.spec.artifact.size}
                        if isolation is not None else {})
            _set_resource_limits(
                as_mb=as_mb,
                nofile=settings_dict["worker"]["child_nofile"],
                fsize_mb=settings_dict["worker"]["child_fsize_mb"], **fsize_kw)
            from agentic_fx.config import Settings
            settings = Settings.model_validate(settings_dict)
            from agentic_fx.runners.base import Mission

            workdir = Path.cwd()
            mission = Mission(**handshake["mission"])
            router = channel = None
            stop_box: dict[str, str] = {}
            if isolation is not None:
                channel = MC.WorkerCleanupChannel(
                    lambda f: _send_frame(protocol_out, out_seq, f))
                isolation.start()
                if isolation_spec.kind == improve_isolation.KIND_CANARY:
                    from agentic_fx.core import improve_canary
                    build_runner = improve_canary.canary_runner_factory(isolation)

            def isolation_fault() -> str | None:
                return _isolation_fault_reason(isolation, stop_box)

            runner = _run_improve_mission(
                settings=settings, workdir=workdir,
                staging_dir=handshake["staging_dir"],
                source_snapshot_dir=handshake["source_snapshot_dir"],
                protocol_out=protocol_out, out_seq=out_seq, in_seq=in_seq,
                inventory_view=handshake.get("inventory_view"),
                spool_root=spool_root,
                launch=isolation.launcher(channel) if isolation is not None else None,
                isolation_fault=isolation_fault,
                rpc_read=(lambda: router.read_rpc()) if isolation is not None else None,
                build_runner=build_runner)
            if isolation is not None:
                isolation.dispatcher = runner._afx_mcp_dispatcher
                abort_event = runner._afx_mission_counters.abort_event
                # supervisor / proxy の障害と afx の deadline は CLI を止める契機
                isolation.on_fault(lambda _r: abort_event.set())

                def on_router_stop(why: str) -> None:
                    stop_box.setdefault("reason", why)
                    abort_event.set()

                router = improve_isolation.StdinRouter(
                    sys.stdin.buffer, in_seq, deliver=channel.deliver, on_stop=on_router_stop)
                router.start()

            _send_frame(protocol_out, out_seq, {
                "type": "ready", "ok": True,
                # レビュー2周目 Important 3: 子が実際に受領・相互照合を通した3値を
                # ready event へ乗せて返す (診断用途、trade profile では付与しない)。
                "run_context": {
                    "mission_id": handshake["mission_id"],
                    "staging_dir": handshake["staging_dir"],
                    "source_snapshot_dir": handshake["source_snapshot_dir"],
                },
            })
            ready_sent = True
            # precheck 2026-08-23 wave3: RW1/RW6 — go 前は副作用ゼロ。
            # runner.run(mission) (= LLM 起動) は go を受けてから呼ぶ。
            if router is not None:
                got_go = router.wait_go(settings.worker.worker_startup_timeout_sec)
            else:
                got_go = _wait_for_go(in_seq, settings.worker.worker_startup_timeout_sec)
            if not got_go:
                _close_isolation(isolation)
                return  # timeout/EOF/不正フレーム — result も送らず終了
            try:
                try:
                    result = runner.run(mission)
                    counters = runner._afx_mission_counters
                    if is_tool_budget_abort(result.reason):
                        summary = counters.summary()
                        if summary not in result.reason:
                            result.reason = _normalize_reason(
                                f"{result.reason} {summary}")
                    # A4 10 回目 #71 観測 B (2026-09-11): registry tool
                    # 呼び出し総数 (`MissionToolCounters.total_calls`) を
                    # 終端行に載せる — local backend では付けない (local
                    # は「呼べるのに呼ばなかった」を判別する動機が無く、
                    # 既存の local 終端 activity の文面を変えない)。
                    tool_calls = _improve_result_tool_calls(
                        counters, improve_backend)
                    spool_failure = _spool_failure(runner)
                    if spool_failure is not None:
                        result.status = "failed"
                        result.output = None
                        result.reason = spool_failure
                    _finish_isolation(isolation, protocol_out, out_seq)
                    if isolation is not None and isolation.fault is not None:
                        # supervisor / proxy の障害は CLI の結果によらず mission の失敗
                        result.status = "failed"
                        result.output = None
                        result.reason = improve_isolation.classified(isolation.fault)
                    _send_frame(protocol_out, out_seq, {
                        "type": "result",
                        "status": result.status, "output": result.output,
                        "reason": result.reason,
                        # M4: 追撃回収経由の provenance を worker protocol
                        # へ伝搬する (getattr で安全に — 旧 runner が
                        # `recovered` 属性を持たない場合も既定 False)。
                        "recovered": getattr(result, "recovered", False),
                        "tool_calls": tool_calls,
                        # 観測 B (2): CLI backend の stderr 既知致命
                        # パターン検知 (`CliRunner._detect_stderr_fatal`)。
                        # LocalRunner の結果には存在しない属性なので
                        # getattr で安全に既定 None。
                        "stderr_fatal": getattr(result, "stderr_fatal", None),
                        "failure_class": getattr(result, "failure_class", None)})
                except Exception as exc:  # noqa: BLE001
                    _finish_isolation(isolation, protocol_out, out_seq)
                    _send_frame(protocol_out, out_seq, {
                        "type": "result", "status": "failed", "output": None,
                        "error": f"{type(exc).__name__}: {exc}"})
            finally:
                # 段 0 申し送り 2: `_run_improve_mission` が保持した
                # dispatcher を Mission 終了時 (成功/失敗いずれの経路でも)
                # に止める。`ready` 前後の送出順序はここでは一切
                # 触れない — spool→ready→go の順序は
                # `_start_mcp_dispatcher`/上の `_send_frame` 呼び出し順の
                # ままで、stop は `runner.run()` 完了後の後始末のみ。
                # 隔離の経路では dispatcher は cleanup の系列 (`populated 0` の後) が止める
                if isolation is None:
                    _stop_mcp_dispatcher(runner)
                else:
                    _close_isolation(isolation)
            return
        if worker_profile != "trade":
            raise RuntimeError(
                f"unsupported worker_profile in this plan: {worker_profile!r}")
        _set_resource_limits(
            as_mb=settings_dict["worker"]["child_as_mb"],
            nofile=settings_dict["worker"]["child_nofile"],
            fsize_mb=settings_dict["worker"]["child_fsize_mb"])

        from agentic_fx.config import Settings
        settings = Settings.model_validate(settings_dict)
        from agentic_fx.datafeed import bridge_observe
        bridge_observe.set_default_caller("mission")

        # R2/B6 (設計書 §2.2): trade worker は handshake の credentials を
        # os.environ へ setenv する — datafeed コード (price_provider.py/
        # sources.py) が TWELVEDATA_API_KEY/MT5_BRIDGE_API_KEY を env
        # 直接参照するため。improve 分岐では行わない (裁定書 F-9 の遮断維持)。
        for _cred_key, _cred_value in (handshake.get("credentials") or {}).items():
            os.environ[_cred_key] = _cred_value

        from agentic_fx.store.db import connect_readonly
        from agentic_fx.tools.mission_registry import build_mission_registry
        from agentic_fx.activity import ActivityLog

        conn = connect_readonly(Path(handshake["db_path"]))
        # I4 対応: 本番は実時計を使う (handshake["now"] で FixedClock に
        # 固定すると、Mission 後半でも鮮度判定の基準時刻が進まず
        # get_signals 等の鮮度検証が fail-open になる — レビュー I4)。
        clock = _build_clock()
        # 子は自身の scratch workdir に activity.log を持つ (§4.6 のとおり
        # econ.upcoming() は self.activity に触れないため実際には書かれ
        # ないが、EconCalendar のコンストラクタ契約を満たすためだけに
        # 必要 — mission_registry.py の docstring 参照)。
        activity = ActivityLog(Path.cwd() / "activity.log")
        plugins_dir = (Path(handshake["plugins_dir"])
                       if handshake.get("plugins_dir") else None)
        approved = _build_trade_indicator_metas(conn, plugins_dir, settings)

        count_market_tool_result, market_tool_calls = new_market_tool_counter()

        # CR-3 対応: `main()` 冒頭で構築した out_seq を、_RagRpcProxy と
        # on_message (event フレーム送出) の両方に**同一インスタンス**で
        # 共有させる。
        registry = build_mission_registry(
            "trade", conn, settings, clock,
            _RagRpcProxy(
                lambda frame: _write_frame_or_die(protocol_out, frame),
                lambda: read_frame(sys.stdin.buffer),
                out_seq, in_seq),
            activity=activity, indicator_plugins=approved, readonly=True,
            on_tool_result=count_market_tool_result)

        from agentic_fx.runners.base import Mission

        mission = Mission(**handshake["mission"])

        on_message = _make_on_message(protocol_out, out_seq)

        # I-1 是正: trade も improve と同じ factory.build_runner 経由で
        # backend (local/claude) を選ぶ (config.py の
        # `_trade_backend_not_codex` が codex を既に拒否済み)。CLI
        # backend (claude) のときは improve と同形で MCP の spool と
        # dispatcher を `ready` 送出前に用意する — CLI に渡す
        # `--mcp-config` の spool が処理されることを保証するため (CLI を
        # ツール 0 個で走らせない)。
        trade_dispatcher = None
        # spool の異常 (`spool_flood`) では CLI を止める。budget の abort 経路は
        # trade に無いので、専用の abort_event を runner に渡して止める。
        trade_abort = threading.Event()
        trade_spool_fatal: list[str] = []

        def on_trade_spool_fatal(reason: str) -> None:
            trade_spool_fatal.append(reason)
            trade_abort.set()

        if settings.runner.trade.backend != "local":
            trade_dispatcher = _start_mcp_dispatcher(
                workdir=Path.cwd(), registry=registry,
                on_fatal=on_trade_spool_fatal)
        runner = runner_factory.build_runner(
            "trade", settings, registry, workdir=Path.cwd(),
            on_message=on_message,
            cli_started_sink=lambda pgid: _send_frame(
                protocol_out, out_seq, {"type": "cli_started", "pgid": pgid}),
            abort_event=trade_abort,
            abort_reason_fn=lambda: (
                trade_spool_fatal[0] if trade_spool_fatal else "aborted"))
        if trade_dispatcher is not None:
            _attach_mcp_dispatcher(runner, trade_dispatcher)

        _send_frame(protocol_out, out_seq, {"type": "ready", "ok": True})
        ready_sent = True

        try:
            try:
                result = runner.run(mission)
                spool_failure = _spool_failure(runner)
                if spool_failure is not None:
                    result.status = "failed"
                    result.output = None
                    result.reason = spool_failure
                _send_frame(protocol_out, out_seq, {
                    "type": "result",
                    "status": result.status, "output": result.output,
                    "reason": result.reason,
                    "market_tool_calls": dict(market_tool_calls)})
            except Exception as exc:  # noqa: BLE001 — 必ず result を送る
                _send_frame(protocol_out, out_seq, {
                    "type": "result", "status": "failed", "output": None,
                    "error": f"{type(exc).__name__}: {exc}",
                    "market_tool_calls": dict(market_tool_calls)})
        finally:
            _stop_mcp_dispatcher(runner)
    except Exception as exc:  # noqa: BLE001 — ready 送出前の失敗も報告する
        try:
            # レビュー 1 周目 (codex I-2): 旧実装は無条件に
            # `{"type": "ready", "seq": 1, ...}` を送っていた。`ready`
            # (seq=1) を送出**済み**でこの節に到達する経路が実在する
            # (内側 except 自身の送出が失敗した場合) ため、親の
            # `SeqTracker` から見て seq=1 の**重複**になっていた。
            # 送出済みなら `result: failed` として報告する。
            if ready_sent:
                frame = {
                    "type": "result", "status": "failed", "output": None,
                    "error": f"{type(exc).__name__}: {exc}"}
                if market_tool_calls is not None:
                    frame["market_tool_calls"] = dict(market_tool_calls)
                _send_frame(protocol_out, out_seq, frame)
            else:
                frame = {
                    "type": "ready", "ok": False,
                    "error": f"{type(exc).__name__}: {exc}"}
                if isinstance(exc, CliBinNotFound):
                    frame["reason"] = "bin_not_found"
                _send_frame(protocol_out, out_seq, frame)
        except Exception:  # noqa: BLE001 — パイプが壊れていれば諦める
            pass
    except BaseException as exc:
        # SystemExit・KeyboardInterrupt など。router を起こした経路では下の finally が
        # interpreter を通さずに終えるので、終了 code (と interpreter が出すはずの stderr) を
        # ここで決めておく。router の無い経路は interpreter に任せる
        if router is not None:
            exit_code = _exit_code_for(exc)
        raise
    finally:
        _mission_nonce = None
        if router is not None:
            # 読み手の thread は stdin の BufferedReader の lock を握ったまま read で止まって
            # いる。このまま interpreter を終えると finalization がその lock を取れず abort
            # (SIGABRT) する。frame は書くたびに flush 済みなので、ここで直ちに終わる
            if exit_code == 0 and _isolation_close_failed:
                exit_code = 1
            _exit_with_router_running(exit_code)


#: 隔離の資源を閉じられなかった (router を起こした経路の終了 code を 1 にする)
_isolation_close_failed = False
#: 隔離の資源を閉じられなかったときに stderr へ出す固定 reason
ISOLATION_CLOSE_FAILED = "isolation_close_failed"


def _close_isolation(isolation: Any) -> bool:
    """隔離の資源を閉じる。失敗は stderr に固定 reason を 1 行出して False (例外は上げない)。"""
    global _isolation_close_failed
    if isolation is None:
        return True
    try:
        isolation.close()
    except Exception as e:  # noqa: BLE001
        _isolation_close_failed = True
        try:
            sys.stderr.write(f"mission_worker: {ISOLATION_CLOSE_FAILED}: {type(e).__name__}\n")
            sys.stderr.flush()
        except (OSError, ValueError):
            pass
        return False
    return True


def _exit_code_for(exc: BaseException) -> int:
    """main を抜けようとしている例外の終了 code (interpreter が終えるときと同じ値)。

    SystemExit は code (None は 0、int でなければ stderr に出して 1)、KeyboardInterrupt は
    130、それ以外は traceback を stderr に出して 1。"""
    if isinstance(exc, SystemExit):
        code = exc.code
        if code is None:
            return 0
        if isinstance(code, int) and not isinstance(code, bool):
            return code
        try:
            sys.stderr.write(f"{code}\n")
        except (OSError, ValueError):
            pass
        return 1
    if isinstance(exc, KeyboardInterrupt):
        return 130
    try:
        traceback.print_exception(exc, file=sys.stderr)
    except (OSError, ValueError):
        pass
    return 1


def _exit_with_router_running(code: int = 0) -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    os._exit(code)


def _write_frame_or_die(protocol_out: Any, frame: dict) -> None:
    """1 フレームを protocol stream へ書く。**transport 失敗なら即プロセス終了**。

    レビュー 2 周目 (codex): `write`/`flush` の例外は「フレームが wire に
    1 バイトも出ていない」ことを**保証しない**。部分書込みの後に失敗して
    いれば、同じ seq で別フレームを送り直すと `{"type":...` の途中に別の
    JSON が連結されて**行が壊れる**。flush がデータを相手へ渡した後に失敗
    したのなら、親は既に最初のフレームを受理しており、再送は**重複**に
    なる。どちらが起きたかは呼び出し側から判定できない。

    したがって transport 失敗は回復不能として扱い、**再送せずに子を即座に
    終了する** (fail closed)。親は EOF / 異常終了として Mission を失敗
    させる — これは `_make_on_message` (I6) が既に採っている方針と同じ。

    serialize 失敗 (`encode_frame` の `TypeError` 等) は**ここへ来る前に**
    送出され、ストリームには触れない。呼び出し側はその場合だけ同じ seq で
    別フレームを送り直してよい。
    """
    line = encode_frame(frame)  # serialize 失敗はここ (wire 未接触 → 再送可)
    try:
        protocol_out.write(line)
        protocol_out.flush()
    except Exception:  # noqa: BLE001 — 配信有無が不明なので回復を試みない
        os._exit(1)


def _isolation_fault_reason(isolation: Any, stop_box: dict) -> str | None:
    """CLI を止めた隔離の理由 (`<分類>: <固定 reason>`)。supervisor / proxy の障害を先に、
    stdin の読み手の停止 (afx の deadline・parent の EOF) を次に見る。"""
    if isolation is None:
        return None
    if isolation.fault is not None:
        return improve_isolation.classified(isolation.fault)
    reason = stop_box.get("reason")
    return improve_isolation.classified(reason) if reason is not None else None


def _finish_isolation(isolation: Any, protocol_out: Any, out_seq: SeqTracker) -> None:
    """隔離の資源を閉じ、観測 (固定語と数) を transcript の event として 1 行残す。

    result より前に送る (afx は result の後の frame を読まない)。"""
    if isolation is None:
        return
    if not _close_isolation(isolation):
        raise RuntimeError(ISOLATION_CLOSE_FAILED)
    try:
        _send_frame(protocol_out, out_seq, {"type": "event", "message": {
            "role": "system",
            "content": json.dumps({"_improve_isolation": isolation.report.as_dict()},
                                  default=str)}})
    except (TypeError, ValueError):
        pass


#: 子→親の送出 (seq の採番と書込み) を直列にする。CLI の出力の event、tool_rpc、cleanup の
#: 要求と ACK は別々の thread から送られる
_SEND_LOCK = threading.Lock()


def _send_frame(protocol_out: Any, out_seq: SeqTracker, frame: dict) -> None:
    """子→親のフレームを 1 件送出する (`seq` はここで採番して付す)。

    **カウンタは送出が成功してから進める** (レビュー 1 周目 codex I-2)。
    旧実装 (`_next_seq`) は serialize/write/flush より**前**に消費していた
    ため、送出が失敗するとその seq が wire に出ないまま欠番になり、次に
    成功したフレームを親の `SeqTracker` が `ProtocolError` として reject
    した。実測: `runner.run()` の戻り値が壊れていて result フレームの
    構築中に落ちると、wire 上は `ready(1)` の次が `result(3)` になった。

    「送出が成功していないなら seq を進めない」が安全なのは **serialize
    失敗のときだけ** — transport 失敗は `_write_frame_or_die` がプロセス
    ごと落とすため、そもそも呼び出し側に戻らない (レビュー 2 周目 codex)。

    `SeqTracker` を採番器として流用する意図は Task 7 本文のとおり
    (「次に来る/送り出すべき値」の意味が受信検証と送信採番で一致する)。
    """
    with _SEND_LOCK:
        payload = dict(frame)
        payload["seq"] = out_seq._expected  # noqa: SLF001 — 送出側は採番に使う
        _write_frame_or_die(protocol_out, payload)
        out_seq._expected += 1  # noqa: SLF001


if __name__ == "__main__":
    main()
