"""空回りの停止を、本物の commit の経路を通して確かめる。"""
from __future__ import annotations

import threading

import pytest

from agentic_fx.core.contracts import FixedClock
from agentic_fx.core.improve_supervisor import ImproveSupervisor
from agentic_fx.loops.improve_rpc_ledger import ImproveRpcLedger
from agentic_fx.loops.improve_run_context import ImproveRunContext
from agentic_fx.runners.base import Mission, MissionResult
from agentic_fx.store import backlog as backlog_store
from agentic_fx.store import improve_runs as improve_runs_store
from agentic_fx.store import missions as missions_store
from tests.core._improve_repeat_helpers import Mono, fake_waits
from tests.fixtures.improve_loop_min import NOW, SETTINGS
from tests.loops.test_improve_loop_finalize import _write_candidate


class _CommitLoop:
    """prepare と runner だけを差し替え、終端は本物の `commit` が行う。"""

    def __init__(self, loop, conn, root, mono, artifact, *, claimed=False):
        self.loop, self.conn, self.root, self.mono = loop, conn, root, mono
        self.artifact, self.claimed = artifact, claimed
        self.count = 0

    def prepare(self, *, slot_key, now, **_kwargs):
        self.count += 1
        backlog_id = backlog_store.add(self.conn, f"idea-{self.count}", "user", NOW)
        if self.claimed:
            # 先に選ばれた課題。選択に負けて、出力は処理されない
            self.conn.execute("UPDATE improvement_backlog SET status='selected' WHERE id=?",
                              (backlog_id,))
        mission_id = missions_store.start(
            self.conn, "improve", "codex", "gpt-5", NOW, commit=False)
        run_id = improve_runs_store.start(
            self.conn, None, NOW, mission_id=mission_id, commit=False)
        self.conn.commit()
        staging_dir = self.root / f"staging-{mission_id}"
        staging_dir.mkdir()
        if self.artifact["type"] == "plugin":
            _write_candidate(staging_dir, self.artifact["name"])
            config = staging_dir / self.artifact["name"] / "config.yaml"
            # loader が拒否する候補にして、gate 不合格にする
            config.write_text(config.read_text() + "warmup_bars: 5\n")
        ctx = ImproveRunContext(
            mission_id=mission_id, run_id=run_id, staging_dir=staging_dir,
            source_snapshot_dir=self.root / "source", allowed_backlog_ids=None,
            slot_key=None, ledger=ImproveRpcLedger(rpc_timeout_sec_by_kind={}),
            rpc_handlers={})
        output = {"discoveries": [], "selected": {"backlog_id": backlog_id, "idea": "x"},
                  "artifact": self.artifact, "selection_rationale": "r"}
        mission = Mission(prompt="x", tools=[], output_schema={}, max_turns=10,
                          timeout_sec=60)
        return mission, ctx, self._Runner(self.mono, output)

    class _Runner:
        def __init__(self, mono, output):
            self.mono, self.output = mono, output

        def run(self, mission):
            # 止め損ねても呼び出しの期限で終わる
            self.mono.advance(10000)
            return MissionResult(status="completed", output=self.output, transcript=[])

    def commit(self, **kwargs):
        self.loop.commit(**kwargs)


_PLUGIN = {"type": "plugin", "name": "myind", "kind": "indicator",
           "self_test": "passed", "summary": "s"}
_REPORT = {"type": "report", "proposal_kind": "core", "title": "t", "body_md": "b"}
_RISK_GATE = {**_REPORT, "proposal_kind": "risk_gate"}
_OBSERVATION = {"type": "observation", "reason": "nothing to try"}


def _repeat(loop, conn, tmp_path, artifact, **kw):
    mono = Mono()
    supervisor = ImproveSupervisor(
        capacity=1, root=tmp_path, settings=SETTINGS, clock=FixedClock(NOW),
        db_path=tmp_path / "t.db", stop_event=threading.Event())
    supervisor._conn_for_test = conn
    supervisor._improve_loop = _CommitLoop(loop, conn, tmp_path, mono, artifact, **kw)
    fake_waits(supervisor, mono)
    return supervisor.submit_repeat(
        duration_sec=86400, max_runs=None, idle_limit=5, comment_holder=None,
        on_progress=lambda patch: None, cancel_event=threading.Event(), monotonic=mono)


@pytest.mark.parametrize("artifact, claimed", [
    (_OBSERVATION, False), (_PLUGIN, True), (_REPORT, True)])
def test_runs_that_put_nothing_forward_stop_the_repeat(
        loop_full, conn, tmp_path, artifact, claimed):
    outcome = _repeat(loop_full, conn, tmp_path, artifact, claimed=claimed)
    assert (outcome.stop_reason, outcome.runs) == ("idle_runs", 5)


@pytest.mark.parametrize("artifact", [_PLUGIN, _REPORT, _RISK_GATE])
def test_runs_that_put_a_candidate_or_report_forward_are_not_idle(
        loop_full, conn, tmp_path, artifact):
    outcome = _repeat(loop_full, conn, tmp_path, artifact)
    assert (outcome.stop_reason, outcome.runs) == ("deadline", 9)
    if artifact is _PLUGIN:
        # 止まらない理由が提出の扱いであること (どの回も gate に落ちている)
        codes = conn.execute("SELECT result_code FROM improve_run_notices").fetchall()
        assert [row[0] for row in codes] == ["gate_failed"] * 9
