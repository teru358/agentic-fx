"""反映の前のモデルの動作確認。共有の判定の記録を汚さず、停止で打ち切れる。"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentic_fx.config import load_settings_text
from agentic_fx.core import improve_admission as admission
from agentic_fx.core import model_trial
from agentic_fx.core.contracts import FixedClock
from agentic_fx.loops import verify_backend as VB
from agentic_fx.runners import worker_runner
from agentic_fx.setup import time_limit
from agentic_fx.runners.base import MissionResult

TEXT = (Path(__file__).parents[1] / "fixtures/settings_examples/v10.yaml").read_text()
CLOCK = FixedClock(datetime(2026, 12, 27, tzinfo=timezone.utc))


def settings(role="improve", backend="local", **improve):
    base = load_settings_text(TEXT)
    choice = getattr(base.runner, role).model_copy(update={"backend": backend, "model": "m"})
    return base.model_copy(update={
        "runner": base.runner.model_copy(update={role: choice}),
        "improve": base.improve.model_copy(update=improve)})


REAL_RESOLVED = model_trial._resolved
#: local の確認を止めてから、回収が終わるまでに残す秒数
END_RESERVE = 23.0


@pytest.fixture(autouse=True)
def resolved(monkeypatch):
    monkeypatch.setattr(model_trial, "_resolved", lambda settings, which: settings)


class Runner:
    """停止の合図まで返らない worker。"""
    made: list = []

    def __init__(self, *, stop_event=None, **kwargs):
        self.stop_event, self.kwargs = stop_event, kwargs
        Runner.made.append(self)

    def run(self, mission):
        self.mission = mission
        assert self.stop_event.wait(10), "打ち切られない"
        return MissionResult("timeout", None, stopped=True)


@pytest.fixture(autouse=True)
def clean():
    Runner.made = []


def test_verify_backend_stops_with_the_callers_event(tmp_path, monkeypatch):
    monkeypatch.setattr(VB, "WorkerRunner", Runner)
    for on_echo in (False, True):
        stop = threading.Event()
        threading.Timer(0.05, stop.set).start()
        result = VB.verify_backend(tmp_path, settings(), backend="local", provider=None,
                                   clock=CLOCK, stop_on_echo=on_echo, stop_event=stop)
        assert not result.ok


@pytest.fixture
def isolated(monkeypatch):
    """隔離の判定は本物の ImproveAdmission で、kernel と artifact だけを差し替える。"""
    seen = SimpleNamespace(canary=[], calls=[], allowed=True, results=[])
    host = SimpleNamespace(mission_allowed=lambda: seen.allowed, blocking_reasons=lambda: ["x"])
    monkeypatch.setattr(admission, "current_host", lambda: host)
    monkeypatch.setattr(admission, "preflight_reason", lambda kernel, host: None)
    monkeypatch.setattr(admission.ImproveAdmission, "kernel", lambda self: None)
    monkeypatch.setattr(admission, "inspect_artifact", lambda path: "artifact")
    monkeypatch.setattr(admission.F, "compute_fingerprint",
                        lambda *a, **k: SimpleNamespace(aggregate="f"))
    monkeypatch.setattr(admission, "worker_runner_options", lambda decision, host: {
        "cleanup_protocol": 1, "isolation": 2})
    monkeypatch.setattr("agentic_fx.core.improve_canary.run_canary",
                        lambda ctx, **k: seen.canary.append(ctx) or admission.ProbeOutcome(True))

    def verify(root, settings, **kwargs):
        seen.calls.append((settings, kwargs))
        return seen.results.pop(0)
    monkeypatch.setattr(VB, "verify_backend", verify)
    return seen


def result(ok=False, gate=None, tool_not_called=False):
    return SimpleNamespace(ok=ok, gate=gate, tool_not_called=tool_not_called, detail="d")


def trial(stop=None, **improve):
    return model_trial.improve_trial(Path("/nonexistent"), settings(backend="claude", **improve),
                                     clock=CLOCK, stop_event=stop or threading.Event())


def test_improve_trial_always_runs_and_leaves_the_shared_admission_alone(isolated, monkeypatch):
    monkeypatch.setattr(admission.F, "is_supported", lambda fp, supported: True)  # 登録済み
    shared = object()
    monkeypatch.setattr(admission, "_ADMISSION", shared)
    isolated.results = [result(ok=True)]
    assert trial(mission_timeout_sec=3600) is True
    (used, kwargs), = isolated.calls
    assert used.improve.mission_timeout_sec == 600 and used.runner.improve.model == "m"
    assert kwargs["stop_on_echo"] is True and kwargs["isolation_options"]
    assert admission._ADMISSION is shared


def test_unregistered_fingerprint_runs_the_canary_first(isolated):
    isolated.results = [result(ok=True)]
    assert trial() is True
    assert len(isolated.canary) == 1


@pytest.mark.parametrize("results, allowed, passed, calls", [
    ([result(gate="incomplete")], True, False, 1),
    ([result(gate="not_reaped")], True, False, 1),
    ([result(gate="not_reaped")], False, False, 1),
    ([result(ok=True)], False, False, 1),
    ([result(gate="incomplete", tool_not_called=True), result(ok=True)], True, True, 2),
    ([result(gate="incomplete", tool_not_called=True)] * 2, True, False, 2),
])
def test_improve_trial_outcomes(isolated, monkeypatch, results, allowed, passed, calls):
    isolated.results = list(results)
    original = VB.verify_backend

    def verify(*args, **kwargs):
        isolated.allowed = allowed
        return original(*args, **kwargs)
    monkeypatch.setattr(VB, "verify_backend", verify)
    assert trial() is passed
    assert len(isolated.calls) == calls


def test_stopped_or_refused_improve_trial_does_not_run(isolated):
    stop = threading.Event()
    stop.set()
    assert trial(stop) is False
    isolated.allowed = False
    assert trial() is False
    assert isolated.calls == []


def trade(stop, limit=60.0, factory=Runner):
    return model_trial.trade_trial(Path("/nonexistent"), settings("trade"), clock=CLOCK,
                                   stop_event=stop, limit_sec=limit, runner_factory=factory)


@pytest.mark.parametrize("by", ["stop", "limit"])
def test_trade_trial_is_cut_by_stop_and_by_the_limit(by):
    stop, started = threading.Event(), time.monotonic()
    if by == "stop":
        threading.Timer(0.2, stop.set).start()
    assert trade(stop, limit=END_RESERVE + 0.5 if by == "limit" else 60) is False
    assert time.monotonic() - started < 5
    runner, = Runner.made
    assert runner.kwargs["worker_profile"] == "trade" and runner.mission.tools == []


@pytest.mark.parametrize("answer, passed", [
    (MissionResult("completed", {"ok": True}), True),
    (MissionResult("completed", {"ok": False}), False),
    (MissionResult("completed", None), False),
    (MissionResult("failed", None), False),
])
def test_trade_trial_needs_a_valid_answer(answer, passed):
    factory = lambda **_kw: SimpleNamespace(run=lambda mission: answer)  # noqa: E731
    assert trade(threading.Event(), factory=factory) is passed


@pytest.mark.parametrize("which", ["improve", "trade"])
def test_real_resolution_keeps_local_and_survives_a_missing_cli(which, tmp_path):
    local = settings(which)
    assert REAL_RESOLVED(local, which) is local
    missing = settings(which, "claude")
    missing = missing.model_copy(update={"runner": missing.runner.model_copy(update={
        "claude": missing.runner.claude.model_copy(
            update={"bin": str(tmp_path / "no-such-cli")})})})
    assert REAL_RESOLVED(missing, which).runner.claude.bin == str(tmp_path / "no-such-cli")


@pytest.mark.parametrize("cli, works", [("missing", False), ("answers", True), ("fails", False)])
def test_the_trade_trial_runs_the_real_worker(tmp_path, monkeypatch, cli, works):
    """本物の WorkerRunner と子 process で、CLI だけを替え玉にする。"""
    from agentic_fx.store import db

    (tmp_path / "data").mkdir()
    conn = db.connect(tmp_path / "data" / "agentic.db")
    db.init_db(conn)
    conn.close()
    monkeypatch.setattr(model_trial, "_resolved", REAL_RESOLVED)
    real_env = worker_runner._mission_worker_env
    monkeypatch.setattr(worker_runner, "_mission_worker_env", lambda profile: {
        **real_env(profile), "AGENTIC_FX_MISSION_TRANSCRIPTS_DIR": str(tmp_path / "transcripts")})
    credentials = tmp_path / "credentials.json"
    credentials.write_text("{}")
    credentials.chmod(0o600)
    path = tmp_path / "claude"
    if cli != "missing":
        answer = '{"type":"result","structured_output":{"ok":true}}'
        path.write_text("#!/bin/sh\n[ \"$1\" = --version ] && { echo 1; exit 0; }\n"
                        "cat >/dev/null\n" + (f"echo '{answer}'\n" if cli == "answers"
                                               else "exit 1\n"))
        path.chmod(0o755)
    base = settings("trade", "claude")
    base = base.model_copy(update={
        "llama_swap": base.llama_swap.model_copy(update={"base_url": "http://127.0.0.1:1/v1"}),
        "runner": base.runner.model_copy(update={"claude": base.runner.claude.model_copy(
            update={"bin": str(path), "credentials_file": str(credentials)})})})
    assert model_trial.trade_trial(tmp_path, base, clock=CLOCK, stop_event=threading.Event(),
                                   limit_sec=60) is works


def test_the_trade_trial_ends_within_its_limit_whatever_the_candidate_says(tmp_path, monkeypatch):
    """終わらない CLI を、候補の長い猶予でも、回収まで含めて上限の中で終わらせる。"""
    from agentic_fx.store import db

    (tmp_path / "data").mkdir()
    conn = db.connect(tmp_path / "data" / "agentic.db")
    db.init_db(conn)
    conn.close()
    monkeypatch.setattr(model_trial, "_resolved", REAL_RESOLVED)
    real_env = worker_runner._mission_worker_env
    monkeypatch.setattr(worker_runner, "_mission_worker_env", lambda profile: {
        **real_env(profile), "AGENTIC_FX_MISSION_TRANSCRIPTS_DIR": str(tmp_path / "transcripts")})
    credentials = tmp_path / "credentials.json"
    credentials.write_text("{}")
    credentials.chmod(0o600)
    path, note = tmp_path / "claude", tmp_path / "cli.pid"
    path.write_text("#!/bin/sh\n[ \"$1\" = --version ] && { echo 1; exit 0; }\n"
                    f"trap '' TERM\necho $$ > {note}\nwhile :; do sleep 0.2; done\n")
    path.chmod(0o755)
    base = settings("trade", "claude")
    base = base.model_copy(update={
        "llama_swap": base.llama_swap.model_copy(update={"base_url": "http://127.0.0.1:1/v1"}),
        "worker": base.worker.model_copy(update={
            "worker_terminate_grace_sec": 300.0, "rpc_timeout_sec": 300.0,
            "worker_grace_sec": 300.0, "worker_startup_timeout_sec": 300.0}),
        "runner": base.runner.model_copy(update={
            "cli_terminate_grace_sec": 300.0,
            "claude": base.runner.claude.model_copy(
                update={"bin": str(path), "credentials_file": str(credentials)})})})
    started = time.monotonic()
    assert model_trial.trade_trial(tmp_path, base, clock=CLOCK, stop_event=threading.Event(),
                                   limit_sec=40) is False
    assert time.monotonic() - started < 40
    assert note.exists(), "CLI まで動いた"
    assert not Path(f"/proc/{note.read_text().strip()}").exists()


def test_a_slow_resolution_counts_in_the_limit(monkeypatch):
    seen = []

    def slow(settings, which):
        seen.append(time_limit.left())
        time.sleep(0.4)
        return settings
    monkeypatch.setattr(model_trial, "_resolved", slow)
    assert trade(threading.Event(), limit=END_RESERVE + 0.3) is False
    assert 0 < seen[0] <= 0.3 and Runner.made == []
