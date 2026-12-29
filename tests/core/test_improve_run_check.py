"""指示に選んだ backend とモデルを、回の前に確かめて、その回だけに使う。

supervisor・関所・隔離の判定・CLI の検査は本物。kernel と canary・自己試験の mission だけを差し替える。
"""
from __future__ import annotations

import hashlib
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from agentic_fx import service
from agentic_fx.config import load_settings_text
from agentic_fx.core import improve_admission as admission
from agentic_fx.core import improve_choice, improve_run_check
from agentic_fx.core import improve_repeat as ir
from agentic_fx.core.improve_gate import DirectiveGate
from agentic_fx.setup import time_limit
from agentic_fx.setup.preflight import PreflightFailure
from agentic_fx.store import db as db_mod
from agentic_fx.store import improve_directives as store

from ._improve_repeat_helpers import NOW, Clock, FakeLoop, Mono, build, init_db

TEXT = (Path(__file__).parents[1] / "fixtures/settings_examples/v10.yaml").read_text()
#: 冬の開場は日曜 22:00 UTC
OPENING = datetime(2030, 1, 6, 22, 0, tzinfo=timezone.utc)


def make_settings(tmp_path, *, backend="codex", trade="local"):
    base = load_settings_text(TEXT)
    cli = tmp_path / "claude"
    if not cli.exists():
        cli.write_text("#!/bin/sh\nexit 0\n")
        cli.chmod(0o755)
    credentials = tmp_path / "credentials.json"
    credentials.write_text("{}")
    runner = base.runner.model_copy(update={
        "trade": base.runner.trade.model_copy(update={"backend": trade, "model": "trade-model"}),
        "improve": base.runner.improve.model_copy(
            update={"backend": backend, "model": "weekly-model"}),
        "claude": base.runner.claude.model_copy(
            update={"bin": str(cli), "credentials_file": str(credentials)}),
        "opencode": base.runner.opencode.model_copy(update={"bin": "/bin/true",
                                                            "context_limit": 0})})
    return base.model_copy(update={
        "runner": runner, "improve": base.improve.model_copy(update={"llama_swap_verified": True})})


class Loop(FakeLoop):
    """回が受け取った選択を残し、本物と同じく mission の判定にも使う。"""

    def __init__(self, db_path, root):
        super().__init__(db_path, [])
        self.root = root
        self.selections, self.choices = [], []

    def prepare(self, *, selection=None, **kwargs):
        self.selections.append(selection)
        if selection is not None:
            self.choices.append(admission.choose_for_mission(
                selection.settings, self.root, admission=selection.admission))
        return super().prepare(**kwargs)


class World:
    def __init__(self, tmp_path, monkeypatch, *, now=NOW, choice=("claude", "sonnet"), **kwargs):
        self.db = init_db(tmp_path)
        self.clock = Clock(now)
        self.stop, self.cancel = threading.Event(), threading.Event()
        self.settings = make_settings(tmp_path, **kwargs)
        self.root = tmp_path
        self.sup, _ = build(self.db, tmp_path, clock=self.clock, stop=self.stop)
        self.sup._settings = self.settings
        self.loop = self.sup._improve_loop = Loop(self.db, tmp_path)
        self.canaries, self.selftests = [], []
        self.canary = lambda ctx: admission.ProbeOutcome(True)
        self.selftest = lambda ctx: admission.ProbeOutcome(True)
        self.blocked: list[str] = []
        host = SimpleNamespace(mission_allowed=lambda: not self.blocked,
                               blocking_reasons=lambda: tuple(self.blocked))
        monkeypatch.setattr(admission, "current_host", lambda: host)
        monkeypatch.setattr(admission, "preflight_reason", lambda kernel, host: (
            None if host.mission_allowed() else host.blocking_reasons()[0]))
        monkeypatch.setattr(admission.ImproveAdmission, "kernel", lambda self: None)
        monkeypatch.setattr(admission, "inspect_artifact",
                            lambda path: hashlib.sha256(Path(path).read_bytes()).hexdigest())
        monkeypatch.setattr(admission, "inspect_codex_package", lambda path: None)
        # どの fingerprint も登録済みに見せる。それでも選んだモデルは動かす
        monkeypatch.setattr(admission.F, "is_supported",
                            lambda fp, supported=None: supported is None)
        monkeypatch.setattr(admission.F, "compute_fingerprint",
                            lambda backend, artifact, *a, **k: SimpleNamespace(aggregate=artifact))
        monkeypatch.setattr(admission, "worker_runner_options", lambda decision, host: {})
        monkeypatch.setattr("agentic_fx.core.improve_canary.run_canary", self._run_canary)
        monkeypatch.setattr("agentic_fx.core.improve_canary.run_selftest", self._run_selftest)
        # pytest 自身の env は検査の対象にしない
        monkeypatch.setattr(service, "_check_service_initial_env_has_no_secrets",
                            lambda settings, **kwargs: None)
        self.id = self.write(lambda c: store.create(
            c, objective="指標", deadline_at=now + timedelta(days=1), max_runs=6, now=now,
            backend=choice and choice[0], model=choice and choice[1]))

    def _run_canary(self, ctx, **kwargs):
        self.canaries.append(ctx)
        return self.canary(ctx)

    def _run_selftest(self, ctx, **kwargs):
        self.selftests.append(ctx)
        return self.selftest(ctx)

    def write(self, fn):
        conn = db_mod.connect(self.db)
        try:
            with store.transaction(conn):
                return fn(conn)
        finally:
            conn.close()

    def run(self, max_runs=1):
        return self.sup.submit_repeat(
            duration_sec=None, max_runs=max_runs, comment_holder=None,
            on_progress=lambda patch: None, cancel_event=self.cancel, monotonic=Mono(),
            gate=DirectiveGate(directive_id=self.id, db_path=self.db, clock=self.clock))

    @property
    def row(self):
        return self.write(lambda c: store.get(c, self.id))

    @property
    def failures(self):
        return self.row["check_failures"], self.row["check_failure"]

    @property
    def used(self):
        """(消費した回, 24 時間の手動の回)"""
        return self.write(lambda c: (len(store.runs(c, self.id)),
                                     store.manual_runs_24h(c, self.clock.now())))

    def assert_released(self):
        assert not self.sup._manual_active and not self.sup._repeat_running


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def store_runs(world):
    return world.write(lambda c: store.runs(c, world.id))


def until_cut(ctx):
    """返事をしないモデル。合図でだけ終わる。"""
    end = time.monotonic() + 10
    while not ctx.stop_event.is_set():
        assert time.monotonic() < end, "打ち切られない"
        time.sleep(0.01)
    return admission.ProbeOutcome(False, True)


def test_the_run_uses_the_choice_and_the_shared_settings_stay_the_same(world):
    before = world.settings.model_dump()
    outcome = world.run()
    assert (outcome.stop_reason, outcome.runs) == (ir.STOP_MAX_RUNS, 1)
    selection, = world.loop.selections
    assert (selection.settings.runner.improve.backend,
            selection.settings.runner.improve.model) == ("claude", "sonnet")
    assert world.selftests[0].settings.runner.improve.model == "sonnet"
    # 合格した部品で、mission の判定も通る
    assert world.loop.choices[0].refusal is None and len(world.selftests) == 1
    assert world.sup._settings is world.settings and world.settings.model_dump() == before
    assert world.failures == (0, None) and world.used == (1, 1)
    world.assert_released()


def test_only_the_runner_part_differs_and_the_hidden_url_survives(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    url = "http://history.invalid:1"
    feed = world.settings.datafeed
    mt5 = type(feed.mt5).model_validate({**feed.mt5.model_dump(), "history_executor_url": url})
    world.sup._settings = world.settings.model_copy(
        update={"datafeed": feed.model_copy(update={"mt5": mt5})})
    world.run()
    chosen = world.loop.selections[0].settings
    assert chosen.datafeed.mt5.history_executor() == url
    for name in type(chosen).model_fields:
        if name != "runner":
            assert getattr(chosen, name) is getattr(world.sup._settings, name)


def test_a_directive_without_a_choice_and_a_single_run_are_not_checked(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, choice=None)
    assert world.run().runs == 1
    world.sup.submit_manual()
    assert world.loop.selections == [None, None]
    assert world.canaries == world.selftests == []


def test_the_weekly_run_keeps_the_settings_while_a_choice_exists(world):
    from agentic_fx.store import improve_waves

    from ._improve_repeat_helpers import PERIOD
    world.write(lambda c: improve_waves.create_wave_and_slots(
        c, period_key=PERIOD, now=NOW, expected=1, commit=False))
    world.sup._launch_slot(PERIOD, 0)
    assert world.loop.selections == [None] and world.selftests == []


@pytest.mark.parametrize("break_it, reason", [
    (lambda w: setattr(w, "selftest", lambda ctx: admission.ProbeOutcome(False)),
     "model_check_failed"),
    (lambda w: setattr(w, "canary", lambda ctx: admission.ProbeOutcome(False)),
     "sandbox_unavailable"),
    (lambda w: w.blocked.append("cgroup_not_empty"), "sandbox_unavailable"),
    (lambda w: Path(w.settings.runner.claude.credentials_file).unlink(), "backend_unavailable"),
    (lambda w: Path(w.settings.runner.claude.bin).write_text("#!/bin/sh\nexit 1\n"),
     "backend_unavailable"),
    (lambda w: Path(w.settings.runner.claude.bin).unlink(), "backend_unavailable"),
])
def test_a_failed_check_stops_before_the_run_is_reserved(world, break_it, reason):
    break_it(world)
    outcome = world.run()
    assert (outcome.stop_reason, outcome.runs) == (reason, 0)
    assert world.failures == (1, reason) and world.used == (0, 0)
    assert world.row["state"] == store.ACTIVE and world.loop.prepared == []
    world.assert_released()


def test_a_cleanup_failure_during_the_selftest_is_the_sandbox(world):
    def selftest(ctx):
        world.blocked.append("worker_not_reaped")
        return admission.ProbeOutcome(False)
    world.selftest = selftest
    assert world.run().stop_reason == "sandbox_unavailable"
    assert world.blocked == ["worker_not_reaped"]


def test_secrets_in_the_service_env_refuse_the_choice(world, monkeypatch):
    def refuse(settings, *, which, backend):
        assert (which, backend) == ("improve", "claude")
        raise PreflightFailure("secret_env_present", "x")
    monkeypatch.setattr(service, "_check_service_initial_env_has_no_secrets", refuse)
    assert world.run().stop_reason == "backend_unavailable"
    assert world.selftests == []


def test_a_failure_does_not_reach_the_shared_admission(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, backend="claude")
    # 共有の判定も本物で、週次のモデルなら自己試験に通る
    monkeypatch.setattr(admission.F, "is_supported", lambda fp, supported=None: False)
    monkeypatch.setattr(admission, "_ADMISSION", None)
    world.selftest = lambda ctx: admission.ProbeOutcome(
        ctx.settings.runner.improve.model == "weekly-model")
    assert world.run().stop_reason == "model_check_failed"
    assert admission.choose_for_mission(world.settings, tmp_path).refusal is None

    world.selftest = lambda ctx: admission.ProbeOutcome(True)
    assert world.run().runs == 1
    assert world.failures == (1, "model_check_failed")


CUTS = {
    "cancel": (lambda w: w.cancel.set(), ir.STOP_STOPPED),
    "directive_deadline": (lambda w: setattr(w.clock, "value", NOW + timedelta(days=1)),
                           ir.STOP_DEADLINE),
    "intake": (lambda w: w.sup.close_intake("owner"), ir.STOP_SETTINGS_RESTART),
    "shutdown": (lambda w: w.stop.set(), ir.STOP_SHUTDOWN),
}


@pytest.mark.parametrize("cut", sorted(CUTS))
@pytest.mark.parametrize("where", ["selftest", "cli"])
def test_an_outside_cut_ends_the_check_without_counting(world, monkeypatch, cut, where):
    act, reason = CUTS[cut]
    held = []

    def selftest(ctx):
        act(world)
        outcome = until_cut(ctx)
        # 回収が終わるまでは、改善の排他を持ったまま
        held.append(world.sup._manual_active)
        return outcome

    def version(path):
        act(world)
        end = time.monotonic() + 10
        while time_limit.left() > 0:
            assert time.monotonic() < end, "打ち切られない"
            time.sleep(0.01)
        held.append(world.sup._manual_active)
        raise PreflightFailure("version_check_failed", "x")

    if where == "selftest":
        world.selftest = selftest
    else:
        monkeypatch.setattr(service, "_check_cli_version", version)
    outcome = world.run()
    assert (outcome.stop_reason, outcome.runs, held) == (reason, 0, [True])
    assert world.failures == (0, None) and world.used == (0, 0)
    assert (world.row["state"] == store.ENDED) is (cut == "directive_deadline")
    world.assert_released()


def test_a_reopened_intake_still_counts_as_an_outside_cut(world):
    def selftest(ctx):
        world.sup.close_intake("owner")
        outcome = until_cut(ctx)
        world.sup.open_intake("owner")
        return outcome
    world.selftest = selftest
    assert world.run().stop_reason == ir.STOP_SETTINGS_RESTART
    assert world.failures == (0, None)


def test_running_out_of_time_is_counted_once(world, monkeypatch):
    monkeypatch.setattr(improve_choice, "CHECK_LIMIT_SEC", 0.5)
    world.selftest = until_cut
    started = time.monotonic()
    assert world.run().stop_reason == "model_check_failed"
    assert time.monotonic() - started < 5
    assert world.failures == (1, "model_check_failed") and world.used == (0, 0)
    world.assert_released()


def test_an_outside_cut_wins_over_running_out_of_time(world, monkeypatch):
    monkeypatch.setattr(improve_choice, "CHECK_LIMIT_SEC", 0.3)

    def selftest(ctx):
        outcome = until_cut(ctx)
        world.cancel.set()
        return outcome
    world.selftest = selftest
    assert world.run().stop_reason == ir.STOP_STOPPED
    assert world.failures == (0, None)


def test_the_second_run_reuses_the_check_until_the_cli_changes(world):
    assert world.run(max_runs=2).runs == 2
    assert (len(world.canaries), len(world.selftests)) == (1, 1)

    # 次の job は最初から確かめ、途中で CLI が変わればやり直す
    cli = Path(world.settings.runner.claude.bin)
    world.loop.script.append({"run": lambda ctx: cli.write_text("#!/bin/sh\n#new\nexit 0\n")})
    assert world.run(max_runs=2).runs == 2
    assert (len(world.canaries), len(world.selftests)) == (3, 3)


def test_a_directive_that_cannot_be_reserved_is_not_checked(world):
    world.write(lambda c: store.cancel(c, world.id, NOW))
    assert world.run().stop_reason == store.END_CANCELLED
    assert world.canaries == []


def test_a_directive_that_ended_during_the_check_is_not_counted(world):
    def selftest(ctx):
        world.write(lambda c: store.cancel(c, world.id, NOW))
        return admission.ProbeOutcome(False)
    world.selftest = selftest
    assert world.run().stop_reason == store.END_CANCELLED
    assert world.failures == (0, None)


@pytest.mark.parametrize("method", ["choice", "refusal", "record_check_failure"])
def test_a_gate_that_cannot_be_read_or_written_stops_the_job(world, monkeypatch, method):
    def broken(self, *args):
        raise OSError("disk")
    monkeypatch.setattr(DirectiveGate, method, broken)
    world.selftest = lambda ctx: admission.ProbeOutcome(False)
    outcome = world.run()
    assert (outcome.stop_reason, outcome.runs) == ("gate_error", 0)
    assert world.used == (0, 0)
    world.assert_released()


# ---- opencode と市場 --------------------------------------------------------------

@pytest.fixture
def llama(monkeypatch):
    seen = []

    def get(url, *, timeout, headers=None):
        seen.append((url, timeout))
        return httpx.Response(200, json={"default_generation_settings": {"n_ctx": 4096}},
                              request=httpx.Request("GET", url))
    monkeypatch.setattr(time_limit, "get", get)
    return seen


def opencode(tmp_path, monkeypatch, now, **kwargs):
    world = World(tmp_path, monkeypatch, now=now, choice=("opencode", "local model"), **kwargs)
    monkeypatch.setattr(improve_choice, "improve_ceiling_sec", lambda settings: 3600.0)
    return world


CLOSED = OPENING - timedelta(hours=12)


def test_opencode_takes_the_context_from_the_isolated_endpoint(tmp_path, monkeypatch, llama):
    world = opencode(tmp_path, monkeypatch, CLOSED)
    assert world.run().runs == 1
    assert llama == [("http://127.0.0.1:8080/props?model=local+model",
                      service._COLD_LOAD_TIMEOUT)]
    assert world.loop.selections[0].settings.runner.opencode.context_limit == 4096
    assert world.settings.runner.opencode.context_limit == 0


def test_opencode_without_a_context_is_unavailable(tmp_path, monkeypatch):
    world = opencode(tmp_path, monkeypatch, CLOSED)

    def get(url, **kwargs):
        raise httpx.ConnectError("refused")
    monkeypatch.setattr(time_limit, "get", get)
    assert world.run().stop_reason == "backend_unavailable"
    assert world.failures == (1, "backend_unavailable") and world.selftests == []


def test_a_model_that_never_finishes_loading_is_cut(tmp_path, monkeypatch):
    world = opencode(tmp_path, monkeypatch, CLOSED)
    with socket.create_server(("127.0.0.1", 0)) as server:
        monkeypatch.setattr(improve_run_check.policy, "LLAMA_SWAP_URL",
                            f"http://127.0.0.1:{server.getsockname()[1]}/v1")
        threading.Timer(0.3, world.cancel.set).start()
        started = time.monotonic()
        assert world.run().stop_reason == ir.STOP_STOPPED
    assert time.monotonic() - started < 5 and world.failures == (0, None)


@pytest.mark.parametrize("trade, runs", [("local", 0), ("claude", 1)])
def test_an_open_market_stops_opencode_before_it_touches_the_model(
        tmp_path, monkeypatch, llama, trade, runs):
    # 改善 1 回だけなら開場までに終わるが、確認の時間が足りない
    world = opencode(tmp_path, monkeypatch, OPENING - timedelta(seconds=3600 + 60), trade=trade)
    outcome = world.run()
    assert outcome.runs == runs
    if not runs:
        assert outcome.stop_reason == "market_open" and llama == [] == world.canaries
        assert world.failures == (0, None) and world.used == (0, 0)


def test_the_market_opening_during_the_check_stops_before_the_reservation(
        tmp_path, monkeypatch, llama):
    world = opencode(tmp_path, monkeypatch, CLOSED)

    def selftest(ctx):
        world.clock.value = OPENING - timedelta(seconds=3599)
        return admission.ProbeOutcome(True)
    world.selftest = selftest
    assert world.run().stop_reason == "market_open"
    assert world.failures == (0, None) and world.used == (0, 0)


def test_the_second_run_also_leaves_time_to_check_again(tmp_path, monkeypatch, llama):
    world = opencode(tmp_path, monkeypatch, CLOSED)
    need = (improve_choice.improve_ceiling_sec(world.settings) + improve_choice.CHECK_LIMIT_SEC
            + improve_choice.CHECK_CLEANUP_SEC)
    world.loop.script.append({"run": lambda ctx: setattr(
        world.clock, "value", OPENING - timedelta(seconds=need - 1))})
    result = world.run(max_runs=2)
    assert (result.stop_reason, result.runs) == (improve_choice.STOP_MARKET_OPEN, 1)
    assert len(world.selftests) == 1


def test_an_intake_closed_after_the_check_starts_nothing(world, monkeypatch):
    allows = improve_run_check.improve_choice.market_allows

    def closing(*args, checked, **kwargs):
        if checked:
            world.sup.close_intake("settings")
        return allows(*args, checked=checked, **kwargs)

    monkeypatch.setattr(improve_run_check.improve_choice, "market_allows", closing)
    assert world.run().stop_reason == ir.STOP_SETTINGS_RESTART
    assert store_runs(world) == []


def test_a_pass_that_arrives_after_the_limit_is_counted(world, monkeypatch):
    monkeypatch.setattr(improve_choice, "CHECK_LIMIT_SEC", 0.05)
    monkeypatch.setattr(improve_run_check, "_POLL_SEC", 30.0)
    monkeypatch.setattr(improve_run_check.RunCheck, "_check",
                        lambda self: time.sleep(0.1) or SimpleNamespace())
    assert world.run().stop_reason == improve_choice.STOP_MODEL_CHECK_FAILED


def test_the_cut_also_follows_the_service_stop():
    stop = threading.Event()
    cut = improve_run_check._Cut(stop)
    assert not cut.is_set()
    stop.set()
    assert cut.is_set()


@pytest.mark.parametrize("transient, attempts, reason", [
    (True, 2, ir.STOP_MAX_RUNS), (False, 1, improve_choice.STOP_MODEL_CHECK_FAILED)])
def test_a_passing_failure_is_tried_once_more(world, transient, attempts, reason):
    world.selftest = lambda ctx: admission.ProbeOutcome(len(world.selftests) > 1, transient)
    assert world.run().stop_reason == reason
    assert len(world.selftests) == attempts


def test_two_passing_failures_count_once(world):
    world.selftest = lambda ctx: admission.ProbeOutcome(False, True)
    assert world.run().stop_reason == improve_choice.STOP_MODEL_CHECK_FAILED
    assert len(world.selftests) == 2
    assert world.write(lambda c: store.get(c, world.id)["check_failures"]) == 1


def test_a_passing_canary_failure_is_tried_once_more(world):
    world.canary = lambda ctx: admission.ProbeOutcome(len(world.canaries) > 1, True)
    assert world.run().stop_reason == ir.STOP_MAX_RUNS
    assert len(world.canaries) == 2


def test_an_exhausted_quota_has_its_own_word_and_is_not_retried(world):
    world.selftest = lambda ctx: admission.ProbeOutcome(False, True, exhausted=True)
    assert world.run().stop_reason == improve_choice.STOP_QUOTA_EXHAUSTED
    assert len(world.selftests) == 1
    assert world.write(lambda c: store.get(c, world.id)["check_failure"]) == "quota_exhausted"


def test_opencode_is_refused_when_the_endpoint_changed_after_the_start(
        tmp_path, monkeypatch, llama):
    world = opencode(tmp_path, monkeypatch, CLOSED)
    world.sup._settings = world.settings.model_copy(update={
        "llama_swap": world.settings.llama_swap.model_copy(
            update={"base_url": "http://127.0.0.1:9999/v1"})})
    assert world.run().stop_reason == improve_choice.STOP_BACKEND_UNAVAILABLE
    assert world.selftests == []


@pytest.mark.parametrize("version, reason", [
    ("1.18.25", ir.STOP_MAX_RUNS), ("2.6.7", improve_choice.STOP_BACKEND_UNAVAILABLE),
    ("v2.0.0", improve_choice.STOP_BACKEND_UNAVAILABLE),
    ("opencode 10.1.0", improve_choice.STOP_BACKEND_UNAVAILABLE)])
def test_only_opencode_1_runs_under_the_isolation(tmp_path, monkeypatch, llama, version, reason):
    world = opencode(tmp_path, monkeypatch, CLOSED)
    monkeypatch.setattr(service, "_check_cli_version", lambda path: version.encode())
    assert world.run().stop_reason == reason
    assert bool(world.selftests) is (reason == ir.STOP_MAX_RUNS)
