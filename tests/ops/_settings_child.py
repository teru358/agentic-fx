"""設定の反映を本物の daemon で行う子 process (実 run_service・実 signal・実 file)。

usage: _settings_child.py <root> <apply|models|deaf_trial|sigterm|hang|settle|crash|fallback>

依頼・承認は、起動した daemon の中から本物の `OpsService` に出す。外す部品は、外へ出る
取得・モデルの確認・候補の環境の検査・systemd だけ。
apply: 反映する。models: 判断と改善のモデルを変えて反映する (worker だけ替え玉)。sigterm: 改善が空くのを待つ間に自分へ SIGTERM を送る。
deaf_trial: 停止を聞かない試験の間に、自分へ SIGTERM を送る。
hang: 反映の停止を固まらせる。settle: 前の反映の結果が決まったら SIGTERM で止まる。
crash: 反映した値 (7) の設定なら、組み立てで落ちる。fallback: 控えで起動した様子を出し、
設定 file を控えと同じ内容に戻して、止めていた取引が解けるのを見てから SIGTERM で止まる。
"""
from __future__ import annotations

import json
import os
import resource
import signal
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

import yfinance  # noqa: E402

from agentic_fx import service as service_mod  # noqa: E402
from agentic_fx.core.unit_admission import RestartCheck  # noqa: E402
from agentic_fx.datafeed.econ_calendar import CalendarFetch  # noqa: E402
from agentic_fx.ops import settings_requests, settings_view  # noqa: E402
from agentic_fx.ops.contracts import Principal  # noqa: E402
from agentic_fx.loops import verify_backend  # noqa: E402
from agentic_fx.runners import worker_runner  # noqa: E402
from agentic_fx.runners.base import MissionResult  # noqa: E402
from agentic_fx.setup.checks import ModelAvailability  # noqa: E402
from agentic_fx.runners.fake_runner import FakeRunner  # noqa: E402
from agentic_fx.setup import last_good  # noqa: E402
from agentic_fx.store import rag  # noqa: E402
from agentic_fx.store import supervise_requests as store  # noqa: E402
from agentic_fx.store.db import connect  # noqa: E402
from tests import inline_fetch  # noqa: E402
from tests.store.test_rag import FakeEmbedding  # noqa: E402

SUP = Principal.SUPERVISOR


def _offline(*_args, **_kwargs):
    raise ConnectionError("network is disabled in this test daemon")


def _wait_row(root: Path, wanted) -> None:
    conn = connect(root / "data" / "agentic.db")
    try:
        end = time.monotonic() + 60
        while not wanted(store.get(conn, 1)):
            if time.monotonic() > end:
                raise AssertionError(dict(store.get(conn, 1)))
            time.sleep(0.05)
    finally:
        conn.close()


def _until(check) -> None:
    end = time.monotonic() + 60
    while not check():
        if time.monotonic() > end:
            raise AssertionError("timed out")
        time.sleep(0.05)


def _show_fallback(app, root: Path) -> None:
    log = root / "logs" / "activity.log"
    _until(lambda: "\tsettings_fallback_started\t" in log.read_text(encoding="utf-8"))
    gates = (app.scheduler.state_fn, app.scheduler.unlocked_state_fn, app.executor.state_fn)
    _until(lambda: app.scheduler.app_state_health.ok)
    print("GATES", json.dumps([gate() for gate in gates]), flush=True)
    print("FAULTS", json.dumps(app.ops._settings_view.faults()), flush=True)
    (root / "config" / "settings.yaml").write_text(last_good.read_record(root).text)
    _until(lambda: gates[0]() != "settings_fallback")
    print("RELEASED", json.dumps([gate() for gate in gates]), flush=True)


def _drive(app, root: Path, mode: str) -> None:
    try:
        if mode == "fallback":
            _show_fallback(app, root)
            os.kill(os.getpid(), signal.SIGTERM)
            return
        if mode == "settle":
            _wait_row(root, lambda row: row["state"] != "running")
            os.kill(os.getpid(), signal.SIGTERM)
            return
        changes = {"alert.consecutive_gate_reject": 7}
        if mode in ("models", "deaf_trial"):
            changes |= {"runner.trade.model": "new-trade", "runner.improve.model": "new-improve"}
        reply = app.ops.request_create(SUP, "k1", {
            "kind": "settings_apply", "changes": changes, "reason": "test"})
        made = app.ops.wait_for_job(reply["job_id"], timeout=60)
        print("CREATED", made, flush=True)
        digest = app.ops.request_get(SUP, 1)["digest"]
        reply = app.ops.request_decide(SUP, 1, "approve", digest)
        print("DECIDED", app.ops.wait_for_job(reply["job_id"], timeout=60), flush=True)
        if mode == "sigterm":
            _wait_row(root, lambda row: row["stage"] == "draining")
            os.kill(os.getpid(), signal.SIGTERM)
    except BaseException as exc:  # noqa: BLE001 -- 親に見せて、待たせずに終える
        print("DRIVER FAILED", repr(exc), flush=True)
        os._exit(99)


def _deaf_trial(root: Path, settings, *, clock, stop_event) -> bool:
    """本物の WorkerRunner に停止の合図を渡さず、起動の答えを返さない子を待たせる。"""
    from agentic_fx.runners.base import Mission

    note = root / "worker.pid"
    fake = root / "deaf-worker"
    fake.write_text(f"#!/bin/sh\necho $$ > {note}\nexec sleep 100\n")
    fake.chmod(0o755)
    settings = settings.model_copy(update={"worker": settings.worker.model_copy(
        update={"worker_startup_timeout_sec": 100.0})})
    runner = worker_runner.WorkerRunner(root=root, settings=settings, clock=clock, rag=None,
                                        worker_profile="trade")

    def stop_when_running() -> None:
        while not (note.exists() and note.read_text().strip()):
            time.sleep(0.05)
        print("WORKER", note.read_text().strip(), flush=True)
        print("STOPPED_AT", time.monotonic(), flush=True)
        os.kill(os.getpid(), signal.SIGTERM)
    threading.Thread(target=stop_when_running, daemon=True).start()
    with patch.object(worker_runner, "sys", SimpleNamespace(executable=str(fake))):
        runner.run(Mission(prompt="x", tools=[], output_schema={"type": "object"},
                           max_turns=1, timeout_sec=100))
    return False


class _Worker:
    """本物の起動と同じ引数で呼ばれ、候補のモデルで答えたことだけを残す。"""

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def run(self, mission):
        profile = self.kwargs["worker_profile"]
        print("TRIED", profile, getattr(self.kwargs["settings"].runner, profile).model, flush=True)
        if profile == "trade":
            return MissionResult("completed", {"ok": True})
        context = self.kwargs["run_context"]
        self.kwargs["on_ready"]({"type": "ready", "ok": True, "run_context": {
            "mission_id": str(context.mission_id), "staging_dir": str(context.staging_dir),
            "source_snapshot_dir": "/x/source"}})
        nonce = mission.output_schema["properties"]["echo"]["const"]
        return MissionResult("completed", {"echo": nonce, "count": 0})


def main() -> int:
    inline_fetch.install()
    settings_view._fetch = _offline
    root, mode = Path(sys.argv[1]), sys.argv[2]
    original_build, original_probes = service_mod.build_app, settings_requests.Probes

    def probes():
        return original_probes(
            check_restart=lambda: RestartCheck(None, True),
            availability=lambda *_a: ModelAvailability("available"),
            run_check=lambda *_a, **_kw: SimpleNamespace(ok=True, fatal=[], messages={}))

    def build_app(root_, *, settings, stop_event=None, **kwargs):
        if mode == "crash" and settings.alert.consecutive_gate_reject == 7:
            raise RuntimeError(os.environ["AFX_TEST_CANARY"])
        app = original_build(root_, settings=settings, runner=FakeRunner([]),
                             embedding_fn=FakeEmbedding(), stop_event=stop_event, **kwargs)
        app.scheduler.on_improve_tick = None
        if mode == "fallback":
            # 価格を取れない子 process では、データの停止が先に見える
            app.outage.state_from = lambda _conn: "ready"
        if mode == "sigterm":
            app.improve_supervisor.intake_idle = lambda: False
        if mode == "hang":
            service_mod._STALL_EXIT_DEADLINE_SEC = 2.0
            app.supervisor.shutdown = lambda **_kw: threading.Event().wait()
        return app

    if mode == "models":
        worker_runner.WorkerRunner = verify_backend.WorkerRunner = _Worker
        # 既定の埋め込みは、手元に無い model を外から取りに行く
        rag.DefaultEmbeddingFunction = FakeEmbedding
    if mode == "deaf_trial":
        service_mod.model_trial.improve_trial = _deaf_trial
    original_start = service_mod.start_ops_api

    def start_ops_api(app, root_):
        original_start(app, root_)
        threading.Thread(target=_drive, args=(app, root, mode), daemon=True).start()

    original_parts = service_mod.settings_apply.Parts
    with patch("agentic_fx.datafeed.fetchers.fetch_feed", return_value=[]), \
         patch("agentic_fx.datafeed.fetchers.fetch_web", return_value=[]), \
         patch("agentic_fx.datafeed.econ_calendar.fetch_ff_calendar",
               return_value=CalendarFetch(events=[], dropped=0)), \
         patch.object(yfinance, "download", _offline), \
         patch.object(yfinance, "Ticker", _offline), \
         patch.object(service_mod, "TICK_INTERVAL_SEC", 1.0), \
         patch.object(service_mod.unit_admission, "check_restart",
                      lambda: RestartCheck(None, True)), \
         patch.object(service_mod.settings_apply, "Parts",
                      lambda **kw: original_parts(probes=probes(), **kw)), \
         patch.object(service_mod, "start_ops_api", start_ops_api), \
         patch.object(service_mod, "build_app", build_app):
        return service_mod.run_service(root, daemon=True)


if __name__ == "__main__":
    raise SystemExit(main())
