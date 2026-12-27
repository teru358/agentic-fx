"""設定を反映する前に、候補の設定でモデルを実際に動かす。

稼働中の設定・隔離の判定の記録・DB には何も書かない。改善は改善と同じ隔離の中で自己試験を
必ず 1 回行い、判断は道具なしで 1 回だけ短く呼ぶ。どちらも停止の合図で打ち切れる。
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path

from agentic_fx.config import Settings
from agentic_fx.core.contracts import Clock
from agentic_fx.core.mission_ceiling import worker_ceiling
from agentic_fx.setup import time_limit

_log = logging.getLogger(__name__)

IMPROVE_MISSION_TIMEOUT_SEC = 600.0
#: 判断の確認の、解決・準備・実行・回収を合わせた上限
TRADE_TRIAL_LIMIT_SEC = 120.0
#: 回収の猶予。候補の値が大きくても、確認を延ばさない
_END_GRACE_SEC = 2.0
_RPC_SEC = 1.0
_POLL_SEC = 0.2
_IMPROVE_ATTEMPTS = 2


def _resolved(settings: Settings, which: str) -> Settings:
    """起動と同じ関数で CLI を絶対 path に直す。直せなければ、動かす段で失敗する。"""
    from agentic_fx import service

    return service._check_cli_backend(settings, which=which, findings=[], check_secret_env=False)


def improve_trial(root: Path, settings: Settings, *, clock: Clock,
                  stop_event: threading.Event) -> bool:
    from agentic_fx.core import improve_admission as admission
    from agentic_fx.core import improve_canary
    from agentic_fx.loops.verify_backend import verify_backend

    settings = _resolved(settings, "improve")
    improve = settings.improve
    settings = settings.model_copy(update={"improve": improve.model_copy(update={
        "mission_timeout_sec": min(improve.mission_timeout_sec, IMPROVE_MISSION_TIMEOUT_SEC)})})
    backend = settings.runner.improve.backend
    host = admission.current_host()
    options = None
    if backend != "local":
        # 共有の判定は候補の設定の結果を覚えてしまうので、この場かぎりのものを作る。
        # 自己試験は下で必ず行うので、判定の側では省く
        judge = admission.ImproveAdmission(
            canary=lambda ctx: improve_canary.run_canary(ctx, settings=ctx.settings, root=root),
            selftest=lambda _ctx: admission.ProbeOutcome(True),
            stop_event=stop_event, technical_log=lambda _line: None)
        choice = admission.choose_for_mission(settings, root, host=host, admission=judge)
        if choice.refusal is not None:
            _log.warning("settings model trial refused: %s", choice.refusal)
            return False
        options = choice.worker_options
    for _attempt in range(_IMPROVE_ATTEMPTS):
        if stop_event.is_set():
            return False
        result = verify_backend(
            root, settings, backend=backend, provider=None, clock=clock,
            isolation_options=options, stop_on_echo=backend != "local", stop_event=stop_event)
        # 「子が残った」は同時に動いている判断の子も数える。隔離した子の回収は cgroup の側で決まる
        passed = result.ok or (backend != "local" and result.gate == "not_reaped")
        if passed:
            return backend == "local" or host.mission_allowed()
        _log.warning("settings model trial failed: %s", result.detail)
        if not result.tool_not_called:
            return False
    return False


def _quick_to_end(settings: Settings) -> Settings:
    """道具を使わない 1 回の確認なので、回収と RPC の待ちだけを短くする。"""
    worker, runner = settings.worker, settings.runner
    return settings.model_copy(update={
        "worker": worker.model_copy(update={
            "worker_terminate_grace_sec": min(worker.worker_terminate_grace_sec, _END_GRACE_SEC),
            "rpc_timeout_sec": min(worker.rpc_timeout_sec, _RPC_SEC)}),
        "runner": runner.model_copy(update={
            "cli_terminate_grace_sec": min(runner.cli_terminate_grace_sec, _END_GRACE_SEC)})})


def trade_trial(root: Path, settings: Settings, *, clock: Clock, stop_event: threading.Event,
                limit_sec: float = TRADE_TRIAL_LIMIT_SEC,
                runner_factory: Callable | None = None) -> bool:
    from agentic_fx.runners.base import Mission
    from agentic_fx.runners.worker_runner import WorkerRunner

    settings = _quick_to_end(settings)
    ceiling = worker_ceiling(settings)
    # 止めてから回収が終わるまでの最長を、上限の中に残しておく
    limit = time_limit.Limit(limit_sec - (ceiling.total - ceiling.startup - ceiling.deadline),
                             stop_event)
    with time_limit.within(limit):
        settings = _resolved(settings, "trade")
    if limit.left() <= 0:
        return False
    # 起動の待ちにも効くよう、期限も停止と同じ合図で打ち切る
    cut, done = threading.Event(), threading.Event()

    def watch() -> None:
        while limit.left() > 0:
            if done.wait(_POLL_SEC):
                return
        cut.set()

    runner = (runner_factory or WorkerRunner)(
        root=root, settings=settings, clock=clock, rag=None, worker_profile="trade",
        stop_event=cut)
    mission = Mission(
        prompt='Reply with exactly the JSON object {"ok": true} and nothing else.',
        tools=[],
        output_schema={"type": "object", "required": ["ok"],
                       "properties": {"ok": {"type": "boolean", "const": True}},
                       "additionalProperties": False},
        max_turns=3, timeout_sec=limit_sec)
    watcher = threading.Thread(target=watch, daemon=True, name="settings-trade-trial")
    watcher.start()
    try:
        result = runner.run(mission)
    finally:
        done.set()
        watcher.join()
    if cut.is_set() or result.status != "completed" or (result.output or {}).get("ok") is not True:
        _log.warning("settings trade model trial failed: status=%s", result.status)
        return False
    return True
