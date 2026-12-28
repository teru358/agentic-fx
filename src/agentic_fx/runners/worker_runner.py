"""WorkerRunner — Mission 実行を preemption 可能な使い捨て子プロセスへ
隔離する AgentRunner 実装 (プラン8, 設計書 §3.1/§4.1/§4.3/§4.7)。

親→子の spawn/handshake、子→親の event/tool_rpc/result 受信、
timeout エスカレーション (SIGTERM→grace→SIGKILL) をすべてこのクラスの
`run()` 呼び出し 1 回に閉じる。preemption 後も `MissionResult(status=
"timeout")` を返し、既存の 4 終端契約 (completed/failed/timeout/
max_turns) に in-band で乗る (呼び出し元は他の AgentRunner 実装と
区別なく扱える)。
"""
from __future__ import annotations

import json
import math
import os
import queue
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Mapping

from agentic_fx.core.contracts import Clock
from agentic_fx.core.rpc_call import RpcCall, RpcSlot
from agentic_fx.core.improve_repeat import FAILURE_CLASSES as _FAILURE_CLASSES
from agentic_fx.core.mission_ceiling import (DISPATCHER_JOIN_MARGIN_SEC, KILL_WAIT_SEC, READER_JOIN_SEC)
from agentic_fx.core import mission_cleanup as MC
from agentic_fx.core.mission_protocol import (
    CLEANUP_ACK, CLEANUP_DEADLINE, CLEANUP_REQUEST, HANDSHAKE_NONCE_FIELD, MissionNonce,
    ProtocolError, SeqTracker, encode_frame, read_frame, write_frame,
)
from agentic_fx.plugin.sandbox import _build_env
from agentic_fx.runners.base import AgentRunner, Mission, MissionResult
from agentic_fx.store.rag import Rag
from agentic_fx.tools.improve_rpc_tools import RpcOutcome, RpcPublicError
from agentic_fx.tools.registry import harness_fault

import logging

_log = logging.getLogger("agentic_fx.worker_runner")

#: cleanup deadline の送信で stdin の lock と書込み可を待つ上限 (それぞれ)。worker が stdin を
#: 読まない・別の書き手が詰まっているときは送らずに SIGKILL と再 wait の経路へ進む
#: (deadline は親の時計で決まっているので、送れなくても後始末の期限は変わらない)
_DEADLINE_SEND_WAIT_SEC = 0.5

#: mission の終わりで RPC の thread を待つとき、最初の警告を出すまでの秒数
_RPC_IDLE_WARN_SEC = 15.0

_DATA_PROVIDER_ENV_ALLOWLIST = ("TWELVEDATA_API_KEY", "MT5_BRIDGE_API_KEY")
_MAX_CREDENTIALS_FILE_BYTES = 64 * 1024


def _mission_worker_env(worker_profile: str) -> dict[str, str]:
    """R10-①: trade 資格情報も env では渡さない。全 profile 共通で
    `plugin/sandbox.py:_build_env()` の最小 env のみ返す。

    **意図的にこれ以外の env は足さない** (`test_mission_worker_env_
    delegates_entirely_to_build_env` が「委譲が集合一致であること」を
    pin している — R10-① の裏返し: 子へ渡す env を最小に保つこと自体が
    情報漏えい対策)。test-hygiene 是正で一度
    `AGENTIC_FX_MISSION_TRANSCRIPTS_DIR` を条件付きで足す案を検討したが
    この pin と正面衝突したため撤回した。実 mission_worker 子プロセスの
    transcript 保存先隔離が必要なテストは、`_mission_worker_env` を
    monkeypatch する側 (テストコード) の責務とする。"""
    return _build_env()


class _CredentialsCopyError(Exception):
    pass


def _copy_credentials_file(src_path: str, dest: Path) -> None:
    """認証原本を検査してから `dest` へコピーする。通常ファイル
    (symlink 不可)・所有者 == 実 uid・group/other に権限なし・
    サイズ ≤ 64 KiB を満たさなければ `_CredentialsCopyError`。"""
    src = Path(src_path).expanduser()
    try:
        fd = os.open(str(src), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as e:
        raise _CredentialsCopyError(f"cannot open credentials file: {e}") from e
    try:
        st = os.fstat(fd)
        if not _stat_is_regular(st):
            raise _CredentialsCopyError("credentials file is not a regular file")
        if st.st_uid != os.getuid():
            raise _CredentialsCopyError("credentials file is not owned by this uid")
        if st.st_mode & 0o077:
            raise _CredentialsCopyError(
                "credentials file is readable/writable by group or other")
        if st.st_size > _MAX_CREDENTIALS_FILE_BYTES:
            raise _CredentialsCopyError("credentials file exceeds size limit")
        data = os.read(fd, st.st_size + 1)
    finally:
        os.close(fd)
    dest.write_bytes(data)
    dest.chmod(0o600)


def _stat_is_regular(st: os.stat_result) -> bool:
    import stat as _stat
    return _stat.S_ISREG(st.st_mode)


#: 子が SIGTERM で終わったとき、停止の合図が親に届くのを待つ秒数。unit の停止は親子へ
#: 同時に SIGTERM を送るので、子の終了が合図より先に見えることがある
_STOP_SIGNAL_WAIT_SEC = 1.0


class _Stopped(queue.Empty):
    """期限の前に、停止の合図で待ちを打ち切った。"""


class _CleanupWake(Exception):
    """worker の cleanup 要求で待ちを打ち切る (cleanup protocol の経路だけ)。"""


def _take_until(q: queue.Queue, deadline: float | None) -> tuple[str, object]:
    """reap の後、reader が渡した終端 (result / eof など) を deadline まで待って取る。"""
    remaining = 0.0 if deadline is None else deadline - time.monotonic()
    try:
        return q.get(timeout=max(0.0, remaining))
    except queue.Empty:
        return ("eof", None)


class WorkerRunner(AgentRunner):
    def __init__(self, *, root: Path, settings, clock: Clock, rag: Rag,
                worker_profile: str = "trade",
                run_context: object | None = None,
                on_rpc_leak: Callable[[], None] | None = None,
                on_ready: Callable[[dict], None] | None = None,
                rpc_handlers: dict[str, Callable] | None = None,
                rpc_timeout_sec_by_kind: Mapping[str, float] | None = None,
                on_rpc_begin: Callable[[str], bool] | None = None,
                on_rpc_accepted: Callable[[str, dict, RpcOutcome], bool | None] | None = None,
                on_rpc_released: Callable[[str], None] | None = None,
                on_rpc_failed: Callable[[str, Exception], None] | None = None,
                rpc_slot: RpcSlot | None = None,
                stop_event: threading.Event | None = None,
                on_event: Callable[[dict], None] | None = None,
                cleanup_protocol: MC.CleanupProtocol | None = None,
                isolation: dict | None = None) -> None:
        # cleanup protocol (単一の absolute cleanup deadline と direct-parent reap) は改善
        # mission の隔離構成だけの経路。既定 (None) は従来の終了経路のまま
        if cleanup_protocol is not None and worker_profile == "trade":
            raise ValueError("cleanup protocol is not used by the trade profile")
        self._cleanup = cleanup_protocol
        # 改善 mission の CLI 隔離の指示 (afx が admission を通したときだけ)。handshake に
        # そのまま載せる。隔離は cleanup protocol (mission cgroup の後始末) を前提にする
        if isolation is not None and (cleanup_protocol is None or worker_profile != "improve"):
            raise ValueError("isolation requires the improve profile and the cleanup protocol")
        self._isolation = isolation
        self._root = root
        self._settings = settings
        self._clock = clock
        self._rag = rag
        self._worker_profile = worker_profile
        self._run_context = run_context
        self._on_rpc_leak = on_rpc_leak
        self._on_ready = on_ready
        self._rpc_handlers = rpc_handlers
        self._rpc_timeout_sec_by_kind = dict(rpc_timeout_sec_by_kind or {})
        self._on_rpc_begin = on_rpc_begin
        self._on_rpc_accepted = on_rpc_accepted
        self._on_rpc_released = on_rpc_released
        self._on_rpc_failed = on_rpc_failed
        # 渡されたとき (改善 mission) だけ、RPC を 1 本ずつ動かし、mission の終わりで放棄する
        self._rpc_slot = rpc_slot
        self._stop_event = stop_event
        # 子が流す event frame (CLI の stdout 1 行ごと) を呼び出し側が観測する口。例外は握る
        self._on_event = on_event

    def close(self) -> None:
        """no-op — 各 Mission が自分の子プロセスを spawn/reap するため
        永続資源を持たない (LocalRunner との対称性のための空実装)。"""

    def run(self, mission: Mission) -> MissionResult:
        return self._run_mission(mission)

    def _run_mission(self, mission: Mission) -> MissionResult:
        w = self._settings.worker
        with tempfile.TemporaryDirectory(prefix="afx-mission-") as base:
            workdir = Path(base)
            (workdir / "home").mkdir(mode=0o700)
            (workdir / "tmp").mkdir(mode=0o700)
            (workdir / "cfg").mkdir(mode=0o700)

            # 裁定 R-D3: `run_context.source_snapshot_dir` は「スナップ
            # ショットの出所」を指すに留まる (Task 10 が用意する)。子側
            # (`_bootstrap_improve_profile`, R7) は「workdir 配下の実在
            # dir」を要求するため、出所をそのまま handshake へ載せると
            # 本物の run_context では常に fail closed する。workdir 作成
            # 直後に出所を `workdir/source` へ実体化し、handshake には
            # この実体化先を載せる (`ready` の `run_context` 反射も同値)。
            materialized_source: Path | None = None
            if self._run_context is not None:
                origin = Path(str(self._run_context.source_snapshot_dir))
                # `Path.is_dir()` は symlink を辿って解決するため、
                # symlink かどうかは先に独立して検査する (辿った先が実在
                # ディレクトリだと `is_dir()` 単独では symlink を見逃す)。
                if origin.is_symlink() or not origin.is_dir():
                    return MissionResult(
                        "failed", None, [],
                        reason="source_snapshot_dir origin is missing or "
                               "is a symlink (R-D3 fail closed)")
                materialized_source = workdir / "source"
                shutil.copytree(origin, materialized_source, symlinks=False)

            credentials: dict[str, str] = {}
            if self._worker_profile == "trade":
                for key in _DATA_PROVIDER_ENV_ALLOWLIST:
                    value = os.environ.get(key)
                    if value is not None:
                        credentials[key] = value

            # I-1 是正: 認証ファイルのコピーは worker_profile ではなく
            # backend で条件化する (profile 不問)。trade+claude/codex も
            # improve と同じ CLI 認証を必要とするため。
            choice = getattr(self._settings.runner, self._worker_profile, None)
            if choice is not None and choice.backend == "claude":
                try:
                    _copy_credentials_file(
                        self._settings.runner.claude.credentials_file,
                        workdir / "cfg" / ".credentials.json")
                except _CredentialsCopyError:
                    return MissionResult(
                        "failed", None, [],
                        reason="claude credentials copy failed "
                               "(参照: 起動時検査/認証原本の要件)")
            elif (choice is not None and choice.backend == "codex"
                  and self._settings.runner.codex.provider == "chatgpt"):
                try:
                    _copy_credentials_file(
                        self._settings.runner.codex.auth_file,
                        workdir / "cfg" / "auth.json")
                except _CredentialsCopyError:
                    return MissionResult(
                        "failed", None, [],
                        reason="codex auth copy failed")
            elif choice is not None and choice.backend == "opencode":
                try:
                    source_config = Path("~/.config/opencode").expanduser()
                    destination = workdir / "home" / ".config" / "opencode"
                    destination.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(source_config / "node_modules",
                                    destination / "node_modules", symlinks=False)
                    shutil.copy2(source_config / "package.json", destination / "package.json")
                    shutil.copytree(Path("~/.cache/opencode").expanduser(),
                                    workdir / "home" / ".cache" / "opencode",
                                    symlinks=False)
                except (OSError, shutil.Error):
                    return MissionResult("failed", None, [],
                                         reason="opencode runtime assets copy failed")

            run_context_fields: dict[str, object] = {}
            if self._run_context is not None:
                run_context_fields = {
                    # precheck 2026-08-22 pass2: RB2 — mission_id は
                    # ImproveRunContext 上は int が正 (missions_store.start
                    # の戻り値)。子側 (mission_worker.py) は str 前提
                    # (staging_dir の末尾成分と Path.name で比較するため、
                    # Path.name は必ず str) なので、handshake 組み立てで
                    # ここだけ str() を掛ける。
                    "mission_id": str(self._run_context.mission_id),
                    "staging_dir": str(self._run_context.staging_dir),
                    # 裁定 R-D3: 出所ではなく実体化先 (workdir/source) を
                    # 載せる。
                    "source_snapshot_dir": str(materialized_source),
                    # [indicator-consumption-wiring] T5a Step 5-1c (P3):
                    # 子 worker tool (`list_deployed_plugins`) が読む
                    # JSON-safe view。親が prepare() 時に 1 回だけ生成した
                    # ものをそのまま透通する。
                    "inventory_view": self._run_context.inventory_view,
                }

            proc = subprocess.Popen(
                [sys.executable, "-m", "agentic_fx.mission_worker"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, cwd=str(workdir),
                env=_mission_worker_env(self._worker_profile),
                start_new_session=True)
            return self._run_with_child(
                proc, mission, w, credentials=credentials,
                run_context_fields=run_context_fields)

    # ---- 内部 -------------------------------------------------------

    def _run_with_child(self, proc, mission: Mission, w,
                        credentials: dict[str, str] | None = None,
                        run_context_fields: dict[str, object] | None = None) -> MissionResult:
        stdin_lock = threading.Lock()
        stdin_state = {"closed": False}
        # 裁定 RW1: `go` フレームの送出 (on_ready 完了後) と
        # `tool_rpc_result` の送出 (dispatcher_loop) は同じ親→子 seq 系列
        # (handshake=1 起点) に相乗りするため、カウンタを共有する。
        out_seq_holder = {"n": 0}
        in_seq = SeqTracker()  # 子→親方向の受信検証
        ready_queue: "queue.Queue[dict]" = queue.Queue(maxsize=1)
        done_queue: "queue.Queue[tuple[str, object]]" = queue.Queue(maxsize=1)
        dispatch_queue: "queue.Queue[dict]" = queue.Queue()
        transcript: list[dict] = []
        state = {"bytes": 0, "truncated": False}
        cli_pgid_holder: dict[str, int] = {}
        cleanup = self._cleanup
        # mission nonce は隔離の構成 (cleanup protocol) のときだけ作って handshake に載せる。
        # worker はここから spool root 名・mission cgroup 名・launcher の status protocol の
        # nonce を導く。既定の経路と trade の handshake は nonce を持たない (worker が自前で作る)
        nonce = MissionNonce(os.urandom(16).hex()) if cleanup is not None else None
        issuer = MC.DeadlineIssuer() if cleanup is not None else None
        issue_lock = threading.Lock()
        cleanup_requested = threading.Event()
        cleanup_state: dict[str, object] = {"done": False, "trigger": None}
        ack_state = {"seen": False}

        def write_numbered(build: Callable[[int], dict],
                           fallback: Callable[[int], dict] | None = None) -> bool:
            """親→子の seq の採番と書込みを同じ lock の中で行う (seq は書かれた順に増える)。
            stdin が閉じていれば書かずに False。`build` の frame を符号化できなければ
            `fallback` の frame を同じ seq で書く。"""
            with stdin_lock:
                if stdin_state["closed"]:
                    return False
                seq = out_seq_holder["n"] + 2  # handshake=1 済み
                try:
                    data = encode_frame(build(seq))
                except (TypeError, ValueError):
                    if fallback is None:
                        raise
                    data = encode_frame(fallback(seq))
                out_seq_holder["n"] += 1
                proc.stdin.write(data)
                proc.stdin.flush()
                return True

        def send_deadline(deadline: float) -> str | None:
            """cleanup_deadline を詰まらずに送る。送れたら None、送れなければ理由。

            lock は短く試み、書込みは書込み可を短く待ってから non-blocking で行う (frame は
            PIPE_BUF より小さいので、書ければ全体が 1 回で書かれる)。"""
            if not stdin_lock.acquire(timeout=_DEADLINE_SEND_WAIT_SEC):
                return "stdin_lock_busy"
            try:
                if stdin_state["closed"]:
                    return "stdin_closed"
                seq = out_seq_holder["n"] + 2
                data = encode_frame({"type": CLEANUP_DEADLINE, "seq": seq, "deadline": deadline})
                fd = proc.stdin.fileno()
                # select.select は fd 番号が 1024 以上で ValueError になる。読み手が居ない
                # (POLLERR) ・fd が無効 (POLLNVAL) でも戻り、下の操作が理由を返す
                poller = select.poll()
                poller.register(fd, select.POLLOUT)
                if not poller.poll(math.ceil(_DEADLINE_SEND_WAIT_SEC * 1000)):
                    return "stdin_full"
                blocking = os.get_blocking(fd)
                os.set_blocking(fd, False)
                try:
                    written = os.write(fd, data)
                except BlockingIOError:
                    return "stdin_full"
                finally:
                    os.set_blocking(fd, blocking)
                out_seq_holder["n"] += 1
                return None if written == len(data) else "short_write"
            except (OSError, ValueError) as e:
                return type(e).__name__
            finally:
                stdin_lock.release()

        def issue_deadline(trigger: str) -> float:
            """deadline を 1 回だけ発行し、cleanup の最初の操作より前に worker へ送る。"""
            assert cleanup is not None and issuer is not None
            with issue_lock:
                deadline, new = issuer.issue(trigger)
                if not new:
                    return deadline
                cleanup.record("issued", trigger=trigger, deadline=deadline)
                why = send_deadline(deadline)
                if why is None:
                    cleanup.record("deadline_sent", ok=True)
                else:
                    cleanup.record("deadline_sent", ok=False, why=why)
                return deadline

        def finish_cleanup(trigger: str) -> None:
            """発行 → ACK 非依存の wait → SIGKILL → 再 wait → hook。1 mission に 1 回。"""
            assert cleanup is not None
            if cleanup_state["done"]:
                return
            cleanup_state["done"] = True
            cleanup.record("finish", trigger=trigger)
            deadline = issue_deadline(trigger)
            reaped = MC.reap_worker(proc, deadline, cleanup)
            if cleanup.on_reaped is not None:
                cleanup.record("hook", reaped=reaped)
                try:
                    cleanup.on_reaped(nonce.cgroup_name, reaped, deadline)
                except Exception:  # noqa: BLE001 — hook の失敗で後始末を止めない
                    _log.exception("cleanup on_reaped hook failed")

        def stop_or(trigger: str) -> str:
            if self._stop_event is not None and self._stop_event.is_set():
                return MC.TRIGGER_STOP
            return trigger

        def handle_event(frame: dict) -> None:
            if self._on_event is not None:
                try:
                    self._on_event(frame)
                except Exception:  # noqa: BLE001 — 観測の失敗で mission を止めない
                    _log.exception("on_event callback failed")
            if state["truncated"]:
                return
            msg = frame["message"]
            size = len(json.dumps(msg, ensure_ascii=False).encode("utf-8"))
            if state["bytes"] + size > w.transcript_max_bytes:
                transcript.append({"role": "system",
                                   "content": "[transcript truncated: "
                                              "exceeded transcript_max_bytes]"})
                state["truncated"] = True
                return
            transcript.append(msg)
            state["bytes"] += size

        def reader_loop() -> None:
            try:
                while True:
                    frame = read_frame(proc.stdout)
                    if frame is None:
                        done_queue.put(("eof", None))
                        return
                    try:
                        in_seq.check(frame.get("seq"))
                    except ProtocolError as e:
                        done_queue.put(("protocol_error", str(e)))
                        return
                    ftype = frame.get("type")
                    if ftype == "ready":
                        ready_queue.put(frame)
                    elif ftype == "event":
                        handle_event(frame)
                    elif ftype == "cli_started":
                        pgid = frame.get("pgid")
                        if isinstance(pgid, int):
                            cli_pgid_holder["pgid"] = pgid
                    elif ftype == "tool_rpc":
                        # 枠と予約を取った後で欠けた項目に気づくと、返す者がいなくなる
                        if not (isinstance(frame.get("name"), str)
                                and isinstance(frame.get("args"), dict)
                                and "rpc_id" in frame):
                            done_queue.put(("protocol_error", "malformed tool_rpc"))
                            return
                        dispatch_queue.put(frame)
                    elif ftype == "result":
                        done_queue.put(("result", frame))
                        return
                    elif cleanup is not None and ftype == CLEANUP_REQUEST:
                        cleanup.record("request", reason=frame.get("reason"))
                        issue_deadline(MC.TRIGGER_WORKER_REQUEST)
                        cleanup_requested.set()
                    elif cleanup is not None and ftype == CLEANUP_ACK:
                        # ACK は wait の条件にしない。発行済みの deadline と一致するものを
                        # 1 回だけ受理し、それ以外は拒否として記録する (kill は deadline が担保)
                        acked = frame.get("deadline")
                        if issuer.deadline is None:
                            cleanup.record("ack_rejected", why="before_issue", deadline=acked)
                        elif acked != issuer.deadline:
                            cleanup.record("ack_rejected", why="mismatch", deadline=acked)
                        elif ack_state["seen"]:
                            cleanup.record("ack_rejected", why="duplicate", deadline=acked)
                        else:
                            ack_state["seen"] = True
                            cleanup.record("ack", deadline=acked)
                    else:
                        done_queue.put(
                            ("protocol_error", f"unknown frame type {ftype!r}"))
                        return
            except Exception as e:  # noqa: BLE001 — reader は死なせない代わりに報告する
                done_queue.put(("error", str(e)))

        slot = self._rpc_slot

        def release_reservation(name: str) -> None:
            if self._on_rpc_released is not None:
                try:
                    self._on_rpc_released(name)
                except Exception:  # noqa: BLE001
                    _log.warning("on_rpc_released callback failed", exc_info=True)

        def dispatcher_loop() -> None:
            while True:
                frame = dispatch_queue.get()
                if frame is None:  # shutdown 合図
                    return
                if slot is None:
                    call = RpcCall()
                else:
                    call = slot.begin()
                    if call is None:
                        if slot.closed:
                            continue  # mission が終わった。列に残った RPC は始めない
                        # 前の thread が残っている。handler も台帳の予約も始めない
                        try:
                            if not write_numbered(lambda seq, rpc_id=frame["rpc_id"]: {
                                    "type": "tool_rpc_result", "seq": seq,
                                    "rpc_id": rpc_id, "ok": True,
                                    "result": {"started": False,
                                               "error": "previous_rpc_still_running",
                                               **self._rpc_harness_fault(
                                                   retryable=True)}}):
                                return
                        except (BrokenPipeError, OSError, ValueError):
                            return
                        continue

                # 受理境界 (codex 1 周目 Important、2026-09-10): begin が
                # 例外でも fail-closed — 予約の有無が不明なまま handler を
                # 起動すると commit 相の freeze と並走する。
                accepted = True
                begin_error = "mission_finalizing"
                if self._on_rpc_begin is not None:
                    try:
                        accepted = self._on_rpc_begin(frame["name"]) is not False
                    except Exception:  # noqa: BLE001
                        _log.warning("on_rpc_begin callback failed", exc_info=True)
                        accepted = False
                        begin_error = "rpc_begin_failed"
                if not accepted:
                    if slot is not None:
                        slot.release(call)
                    try:
                        if not write_numbered(lambda seq, rpc_id=frame["rpc_id"]: {
                                "type": "tool_rpc_result", "seq": seq,
                                "rpc_id": rpc_id, "ok": False, "error": begin_error,
                                "fault": self._rpc_harness_fault(
                                    retryable=begin_error == "rpc_begin_failed")}):
                            return
                    except (BrokenPipeError, OSError, ValueError):
                        return
                    continue

                # concurrent.futures.ThreadPoolExecutor は使わない (atexit
                # ハンドラがワーカースレッドの終了を待つため、リークしたまま
                # 残ると sys.exit()/非ゼロ終了そのものを無期限にブロックする)。
                # 呼び出しごとに使い捨ての daemon スレッドを spawn し、結果は
                # その RPC の object で受け取る (前の RPC と混ざらない)。
                def _rpc_worker(name=frame["name"], args=frame["args"],
                                call=call) -> None:
                    try:
                        try:
                            outcome = (True, self._dispatch_rpc(name, args))
                        except RpcPublicError as e:
                            outcome = (False, str(e))
                        except Exception as e:  # noqa: BLE001 — 子へ tool error として返す
                            # 親は DB・設定・履歴の全体に触れるので、例外文は子へ渡さない
                            self._report_rpc_failure(name, e)
                            outcome = (False, "rpc_failed")
                        if not call.accept(outcome):
                            call.discard_files()
                    finally:
                        if slot is not None:
                            slot.release(call)

                rpc_thread = threading.Thread(target=_rpc_worker, daemon=True,
                                              name="afx-rag-rpc")
                try:
                    rpc_thread.start()
                except Exception:  # noqa: BLE001
                    # CR7 (/code-review 2 周目、2026-09-11): begin 予約後に
                    # Thread.start が落ちたら予約を返し (返さないと freeze が
                    # drain 全時間を待つ)、子へ tool error を返して dispatcher
                    # は生かす (死なせると子は応答待ちのまま mission timeout)。
                    _log.exception("rpc worker thread start failed")
                    if slot is not None:
                        slot.release(call)
                    release_reservation(frame["name"])
                    try:
                        if not write_numbered(lambda seq, rpc_id=frame["rpc_id"]: {
                                "type": "tool_rpc_result", "seq": seq,
                                "rpc_id": rpc_id, "ok": False, "error": "rpc_start_failed",
                                "fault": self._rpc_harness_fault(retryable=True)}):
                            return
                    except (BrokenPipeError, OSError, ValueError):
                        return
                    continue
                rpc_timeout_sec = self._rpc_timeout_sec_by_kind.get(
                    frame["name"], w.rpc_timeout_sec)
                payload = None
                # 時間切れは、放棄が受理より先に移ったときだけ。負けたら結果を受け取る
                if not call.wait(rpc_timeout_sec) and call.abandon():
                    if slot is None:
                        _log.error("RAG RPC leaked past rpc_timeout_sec=%s "
                                   "(name=%s) — this thread will never be "
                                   "reclaimed but will not block process exit "
                                   "(daemon thread)",
                                   rpc_timeout_sec, frame["name"])
                    else:
                        _log.error("rpc abandoned past rpc_timeout_sec=%s (name=%s)",
                                   rpc_timeout_sec, frame["name"])
                    if self._on_rpc_leak is not None:
                        try:
                            self._on_rpc_leak()
                        except Exception:  # noqa: BLE001
                            _log.exception("on_rpc_leak callback failed")
                    release_reservation(frame["name"])
                    response = {"ok": False, "error": "rag rpc timed out"}
                elif call.abandoned:
                    # mission の終わりで放棄された。子へは何も返さない
                    release_reservation(frame["name"])
                    continue
                else:
                    ok, payload = call.outcome
                    if ok:
                        outcome = (payload if isinstance(payload, RpcOutcome)
                                   else RpcOutcome(public=payload, private=None))
                        recorded = True
                        if self._on_rpc_accepted is not None:
                            try:
                                recorded = self._on_rpc_accepted(
                                    frame["name"], frame["args"], outcome) is not False
                            except Exception:  # noqa: BLE001
                                _log.warning("on_rpc_accepted callback failed",
                                             exc_info=True)
                                recorded = False
                                # accepted が record 前に落ちた場合の予約解放
                                # fallback (release 側は冪等)。
                                release_reservation(frame["name"])
                        if recorded:
                            call.keep_files()
                        else:
                            call.discard_files()
                        payload = outcome.public
                        response = {"ok": True, "result": payload}
                    else:
                        call.discard_files()
                        release_reservation(frame["name"])
                        response = {"ok": False, "error": payload}
                def unserializable(seq: int, name=frame["name"], rpc_id=frame["rpc_id"],
                                   payload=payload) -> dict:
                    _log.error("rpc result not serializable name=%s type=%s",
                               name, type(payload).__name__)
                    return {"type": "tool_rpc_result", "seq": seq, "rpc_id": rpc_id,
                            "ok": False, "error": "rpc result not serializable",
                            "fault": self._rpc_harness_fault(retryable=False)}

                try:
                    if not write_numbered(
                            lambda seq, rpc_id=frame["rpc_id"], response=response: {
                                "type": "tool_rpc_result", "seq": seq,
                                "rpc_id": rpc_id, **response},
                            fallback=unserializable):
                        return
                except (BrokenPipeError, OSError, ValueError):
                    return  # 子が既に死んでいる — 応答不能

        reader = threading.Thread(target=reader_loop, daemon=True,
                                  name="afx-worker-reader")
        dispatcher = threading.Thread(target=dispatcher_loop, daemon=True,
                                      name="afx-worker-dispatcher")
        reader.start()
        dispatcher.start()

        now = self._clock.now()
        handshake = {
            "type": "handshake", "seq": 1,
            "expected_parent_pid": os.getpid(),
            "db_path": (str(self._root / "data" / "agentic.db")
                       if self._worker_profile == "trade" else None),
            "plugins_dir": (str(self._root / "plugins")
                            if self._worker_profile == "trade" else None),
            "settings": self._settings.model_dump(),
            "mission": {"prompt": mission.prompt, "tools": mission.tools,
                       "output_schema": mission.output_schema,
                       "max_turns": mission.max_turns,
                       "timeout_sec": mission.timeout_sec},
            "worker_profile": self._worker_profile,
            "now": now.isoformat(),
            "credentials": credentials or {},
            **(run_context_fields or {}),
        }
        if nonce is not None:
            handshake[HANDSHAKE_NONCE_FIELD] = nonce.hex
        if self._isolation is not None:
            from agentic_fx.core.improve_isolation import HANDSHAKE_FIELD
            handshake[HANDSHAKE_FIELD] = self._isolation
        with stdin_lock:
            write_frame(proc.stdin, handshake)

        status = "failed"
        output = None
        try:
            try:
                ready = self._wait_with_stop(
                    ready_queue, timeout=w.worker_startup_timeout_sec,
                    wake=cleanup_requested if cleanup is not None else None)
            except _CleanupWake:
                # ready の前に worker が後始末を求めた (起動の失敗)。起動の期限まで待たない
                finish_cleanup(MC.TRIGGER_WORKER_REQUEST)
                return MissionResult("failed", None, transcript,
                                     reason="worker requested cleanup before ready")
            except queue.Empty as e:
                # 起動の失敗で自分から終わっていた子は、停止の打ち切りにしない
                stopped = (isinstance(e, _Stopped)
                           and proc.poll() in (None, -signal.SIGTERM)
                           and not self._broken_before_stop(done_queue))
                ready = self._refused_before_stop(ready_queue) if stopped else None
                if ready is None:
                    if cleanup is None:
                        self._escalate_kill(proc, w)
                    else:
                        cleanup_state["trigger"] = stop_or(MC.TRIGGER_NO_RESPONSE)
                    return MissionResult("failed", None, transcript, stopped=stopped)

            # I1 是正 (プラン10 束D round1、verified-codex-round1.md、
            # 2026-08-28): `ok` の検査を `on_ready`/`go` より**前**へ移す。
            # `ok=false` は子が Mission を一度も開始していないことの明示
            # (mission_worker.py の bootstrap 失敗 — Landlock bind /
            # registry 構築 / handshake 検証の失敗) — これは pre-ready
            # 失敗そのものなので、`_on_ready` を呼んで
            # `ImproveSupervisor` に running commit させてはならない
            # (呼ぶと pre-ready 失敗が post-ready 失敗として誤分類され、
            # 設計 §3.1⑥/§8.1-19 の spawn_attempts retry 分岐に到達しなく
            # なる)。子を明示的に `_escalate_kill` する (旧来は `finally`
            # の `_ensure_dead` に依存していたが、意図を明示する)。
            if not ready.get("ok", False):
                if cleanup is None:
                    self._escalate_kill(proc, w)
                else:
                    cleanup_state["trigger"] = MC.TRIGGER_WORKER_EXIT
                if ready.get("reason") == "bin_not_found":
                    reason = "runner.claude.bin が見つかりません (bin_not_found)"
                else:
                    reason = f"child ready ok=false: {ready.get('error')}"
                return MissionResult("failed", None, transcript, reason=reason)

            if self._on_ready is not None:
                try:
                    self._on_ready(ready)
                except Exception as e:  # noqa: BLE001 — 裁定 R-D1: pre-ready
                    # 失敗として扱う。呼び出し元 (ImproveSupervisor) が
                    # commit 前 (mark_running 前) の失敗と区別できるよう、
                    # 子を SIGTERM→SIGKILL で kill して即 failed を返す
                    # (子は ready 送出直後に実行を継続する実装のままなので、
                    # ここで kill しない限り commit していない slot に紐付く
                    # 実行が走り続けてしまう — 裁定 R-D1 は「on_ready が
                    # 例外を投げたら子を kill して failed を返す」ことだけを
                    # 要求し、新規プロトコルフレームの追加は明示的に不要と
                    # している。設計書 プラン 9.3 節「実装時改訂 R-D1」参照)。
                    _log.exception("on_ready callback failed")
                    if cleanup is None:
                        self._escalate_kill(proc, w)
                    else:
                        cleanup_state["trigger"] = MC.TRIGGER_ABORT
                    return MissionResult(
                        "failed", None, transcript,
                        reason=f"on_ready failed: {type(e).__name__}: {e}")

            # 裁定 RW1/RW6: `on_ready` が例外なく戻った直後、
            # `worker_profile == "improve"` のときだけ `go` 実フレームを
            # 子へ書く (`on_ready is not None` ではなく profile 判定のみに
            # 依存させる — `submit_manual` (on_ready=None) の子も `go` を
            # 待つため、この非対称を避ける。trade profile は `go` を
            # 待たない旧来のプロトコルを維持するため一切送らない)。
            if self._worker_profile == "improve":
                try:
                    write_numbered(lambda seq: {"type": "go", "seq": seq})
                except (BrokenPipeError, OSError):
                    pass  # 子が既に死んでいる — 以降の done_queue 待ちが検知する

            deadline_budget = mission.timeout_sec + w.worker_grace_sec
            try:
                kind, payload = self._wait_with_stop(
                    done_queue, timeout=deadline_budget,
                    wake=cleanup_requested if cleanup is not None else None,
                    prefer_queued=True)
            except _CleanupWake:
                # worker の cleanup 要求で発行済み。ACK を待たずに reap し、その間に届いた
                # result があれば拾う (待ちは発行済み deadline まで)
                finish_cleanup(MC.TRIGGER_WORKER_REQUEST)
                kind, payload = _take_until(done_queue, issuer.deadline)
            except queue.Empty as e:
                stopped = isinstance(e, _Stopped)
                # 改善の completed は執行に進まないので、届いていれば採る
                finished = (self._finished_before_stop(
                    done_queue, keep_completed=self._worker_profile == "improve")
                    if stopped else None)
                if finished is None:
                    if cleanup is None:
                        self._escalate_kill(proc, w)
                    else:
                        cleanup_state["trigger"] = stop_or(MC.TRIGGER_MISSION_DEADLINE)
                    return MissionResult("timeout", None, transcript, stopped=stopped)
                kind, payload = finished

            stopped = False
            if kind == "result":
                status = payload["status"]
                output = payload.get("output")
                # [fail-observability]: worker 内例外経路
                # (mission_worker.py の `except Exception` ハンドラ) は
                # `reason` ではなく `error` キーで送るため、`reason` キー
                # が無ければ (None) `error` を拾う (死因を落とさない)。
                # `reason` キーが明示的に空文字で来た場合はそのまま
                # 空文字を通す (`or` ではなく `is None` で判定 — 既存の
                # test_worker_runner_preserves_empty_string_reason の
                # 契約「キーが無い (None) とキーはあるが空 (\"\") は別の
                # 事象」を壊さない)。
                reason = payload.get("reason")
                if reason is None:
                    reason = payload.get("error")
                # M4: 旧フレーム (`recovered` キー無し) は既定 False —
                # `MissionResult.recovered` の既定と一致させる後方互換。
                recovered = payload.get("recovered", False)
                # A4 10 回目 #71 観測 B (2026-09-11): 旧フレーム (キー
                # 無し) は既定 None — `MissionResult.tool_calls`/
                # `.stderr_fatal` の既定と一致させる後方互換。
                tool_calls = payload.get("tool_calls")
                market_tool_calls = payload.get("market_tool_calls")
                if (not isinstance(market_tool_calls, dict)
                        or any(not isinstance(value, int)
                               or isinstance(value, bool)
                               for value in market_tool_calls.values())):
                    if market_tool_calls is not None:
                        _log.warning("invalid market_tool_calls in result frame")
                    market_tool_calls = None
                stderr_fatal = payload.get("stderr_fatal")
                failure_class = payload.get("failure_class")
                if (not isinstance(failure_class, str)
                        or failure_class not in _FAILURE_CLASSES):
                    failure_class = None
            else:  # eof / protocol_error / error — すべて failed に正規化
                status = "failed"
                output = None
                # [fail-observability]: kind (eof/protocol_error/error) を
                # そのまま残し、result フレームを受け取れなかった終端でも
                # 死因の手がかりを一切残さないことを避ける。
                reason = f"worker {kind}"
                recovered = False
                tool_calls = None
                market_tool_calls = None
                stderr_fatal = None
                failure_class = None
                # protocol 違反・読取りの例外は、停止と重なっても故障として残す
                stopped = kind == "eof" and self._terminated_by_stop(proc)
            return MissionResult(status, output, transcript, reason=reason,
                                 recovered=recovered, tool_calls=tool_calls,
                                 market_tool_calls=market_tool_calls,
                                 stderr_fatal=stderr_fatal,
                                 failure_class=failure_class,
                                 stopped=stopped)
        finally:
            try:
                # mission の終わり方に関係なく、ここで実行中の RPC を放棄にする
                if slot is not None:
                    slot.close()
                dispatch_queue.put(None)
                if cleanup is None:
                    self._ensure_dead(proc, w)
                    if "pgid" in cli_pgid_holder:
                        self._terminate_cli_pgid(cli_pgid_holder["pgid"])
                else:
                    # 既存の _ensure_dead → _kill → 相対の wait を置き換える (足さない)。CLI 部分木は
                    # mission cgroup の cgroup.kill と hook の後始末が受け持つので、pgid への
                    # SIGTERM → 猶予 → SIGKILL (別の相対期限) は使わない
                    finish_cleanup(cleanup_state["trigger"] or stop_or(MC.TRIGGER_WORKER_EXIT))
                reader.join(timeout=READER_JOIN_SEC)
                # dispatcher は stdin_lock を取って tool_rpc_result を書き得るので、
                # 先に join してから stdin を閉じる (lock の外で閉じると書込みと競合する)。
                # dispatcher の待ちは RPC の時間切れか放棄で必ず打ち切られるので、join も有界。
                dispatcher_timeout_sec = max(
                    [w.rpc_timeout_sec, *self._rpc_timeout_sec_by_kind.values()])
                dispatcher.join(timeout=dispatcher_timeout_sec + DISPATCHER_JOIN_MARGIN_SEC)
                with stdin_lock:
                    stdin_state["closed"] = True
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            finally:
                # thread が残る間は戻らない (戻ると改善の枠が空き、次の mission と重なる)
                if slot is not None:
                    slot.wait_idle(
                        (_RPC_IDLE_WARN_SEC,
                         max(self._rpc_timeout_sec_by_kind.values(),
                             default=w.rpc_timeout_sec)),
                        lambda sec: _log.warning(
                            "rpc thread still running after %s sec; keeping the "
                            "mission open", sec))

    def _wait_with_stop(self, q: queue.Queue, *, timeout: float,
                        poll_interval: float = 0.2,
                        wake: threading.Event | None = None,
                        prefer_queued: bool = False):
        deadline = time.monotonic() + timeout
        while True:
            if self._stop_event is not None and self._stop_event.is_set():
                # 期限が先に切れていれば、合図があっても時間切れのまま
                raise _Stopped if time.monotonic() < deadline else queue.Empty
            if wake is not None and wake.is_set():
                # 終端の待ちでは、既に届いている result などを wake より先に取る (wake は次の
                # 判定で)。ready の待ちでは取らない: 先に届いた後起動前の cleanup 要求を、
                # 後から来た ready で通過させない
                if prefer_queued:
                    try:
                        return q.get_nowait()
                    except queue.Empty:
                        pass
                raise _CleanupWake from None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise queue.Empty
            try:
                return q.get(timeout=min(poll_interval, remaining))
            except queue.Empty:
                continue

    @staticmethod
    def _broken_before_stop(q: queue.Queue) -> bool:
        """起動を待つ間に、protocol 違反か読取りの例外が届いていたか。"""
        try:
            kind, _payload = q.get_nowait()
        except queue.Empty:
            return False
        return kind in ("protocol_error", "error")

    @staticmethod
    def _refused_before_stop(q: queue.Queue) -> dict | None:
        """停止の時点で届いていた起動の失敗 (`ok=false`)。"""
        try:
            ready = q.get_nowait()
        except queue.Empty:
            return None
        return None if ready.get("ok", False) else ready

    @staticmethod
    def _finished_before_stop(q: queue.Queue, *, keep_completed: bool = False
                              ) -> tuple[str, object] | None:
        """停止の時点で届いていた終端。completed は `keep_completed` のときだけ採る
        (停止中に判断を執行へ進めない)。"""
        try:
            kind, payload = q.get_nowait()
        except queue.Empty:
            return None
        if (not keep_completed and kind == "result"
                and payload.get("status") == "completed"):
            return None
        return kind, payload

    def _terminated_by_stop(self, proc) -> bool:
        """result を返さずに終わった子が、停止の SIGTERM で終わったか。"""
        if self._stop_event is None:
            return False
        try:
            returncode = proc.wait(timeout=_STOP_SIGNAL_WAIT_SEC)
        except subprocess.TimeoutExpired:
            return False
        return (returncode == -signal.SIGTERM
                and self._stop_event.wait(_STOP_SIGNAL_WAIT_SEC))

    def _rpc_harness_fault(self, *, retryable: bool) -> dict:
        """RPC を始められない・返せないときに応答へ添える欄。候補は実行結果に
        関わらないので、原因は親の側にある。"""
        return harness_fault(
            retryable=retryable,
            next_action=("少し後でもう一度だけ試してください" if retryable
                         else "この道具は使わず、最終出力を出してください"))

    def _report_rpc_failure(self, name: str, error: Exception) -> None:
        _log.warning("rpc failed name=%s", name, exc_info=error)
        if self._on_rpc_failed is None:
            return
        try:
            self._on_rpc_failed(name, error)
        except Exception:  # noqa: BLE001 — 記録の失敗で RPC の応答を落とさない
            _log.warning("on_rpc_failed callback failed", exc_info=True)

    def _call_rag(self, name: str, args: dict):
        method = getattr(self._rag, name)
        return method(**args)

    def _dispatch_rpc(self, name: str, args: dict):
        """裁定 R-D2: `worker_profile="improve"` 用に構築時へ渡された
        `rpc_handlers` (run_backtest/analyze_corr) をここで初めて消費する。
        `__init__` は受け取って `self._rpc_handlers` へ格納するだけで、
        以前の `dispatcher_loop` は `tool_rpc` フレームを常に
        `_call_rag` (trade profile の RAG 呼び出し専用) へルーティング
        しており、improve 側の RPC は握り潰されて `self._rag` への
        `AttributeError` に化けていた (実プロセス回帰ピン:
        `tests/runners/test_worker_runner.py::
        test_worker_runner_dispatches_improve_tool_rpc_via_rpc_handlers_not_rag`)。

        `rpc_handlers` が構築時に渡されていれば (None ではなく dict なら、
        空 dict も含む — `verify_backend.py` は全 RPC を明示的に拒否する
        ための `_reject_rpc` ハンドラだけの dict を渡す) 名前で dispatch
        し、未登録名は `KeyError` で fail closed する。`rpc_handlers` が
        渡されていない (None、trade profile の既定) 場合のみ、既存の
        RAG 呼び出し経路 (`self._rag` への `getattr`) へフォールバック
        する — trade profile の挙動は変えない。"""
        if self._rpc_handlers is not None:
            handler = self._rpc_handlers.get(name)
            if handler is None:
                raise KeyError(f"no rpc handler registered for {name!r}")
            return handler(args)
        return self._call_rag(name, args)

    def _escalate_kill(self, proc, w) -> None:
        """SIGTERM → `worker_terminate_grace_sec` → SIGKILL (設計書 §4.7)。"""
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        deadline = time.monotonic() + w.worker_terminate_grace_sec
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if proc.poll() is None:
            self._kill(proc)

    def _ensure_dead(self, proc, w) -> None:
        """finally 節: どの終了経路でも子が生きていれば確実に殺す。
        既に `_escalate_kill` が呼ばれていれば `proc.poll()` は None
        ではないため no-op。"""
        if proc.poll() is None:
            self._kill(proc)

    def _kill(self, proc) -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            proc.wait(timeout=KILL_WAIT_SEC)
        except subprocess.TimeoutExpired:
            pass

    def _terminate_cli_pgid(self, pgid: int) -> None:
        """§7.1-2 の blocking 受入条件: worker が EOF/異常終了した後、
        `cli_started` で得た CLI の pgid を `CliRunner._terminate_pgid` と
        同じ規律 (SIGTERM→grace→SIGKILL) で回収する。mission_worker 自身の
        pgid (`proc.pid`) とは別グループのため `_ensure_dead` では届かない。"""
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            return
        grace = getattr(self._settings.runner, "cli_terminate_grace_sec", 10.0)
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.02)
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
