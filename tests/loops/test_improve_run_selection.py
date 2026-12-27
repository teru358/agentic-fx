"""回ごとの「選択」が、mission の記録・隔離の判定・worker・stderr の記録に同じ値で届く。"""
from __future__ import annotations

import pytest

from agentic_fx.core import improve_admission
from agentic_fx.core.improve_run_check import RunSelection
from agentic_fx.runners import worker_runner
from agentic_fx.runners.base import MissionResult
from agentic_fx.store.db import connect
from tests.fixtures.improve_loop_min import NOW


@pytest.mark.parametrize("selected", [False, True])
def test_every_reader_of_the_backend_sees_the_same_choice(loop_no_seam, monkeypatch, selected):
    loop, db_path = loop_no_seam
    configured = loop._settings
    runner = configured.runner
    chosen = configured.model_copy(update={"runner": runner.model_copy(update={
        "improve": runner.improve.model_copy(update={"backend": "claude", "model": "sonnet"})})})
    selection = RunSelection(chosen, object()) if selected else None
    judged, workers = [], []

    def choose(settings, root, **kwargs):
        judged.append((settings, kwargs))
        return improve_admission.MissionChoice()

    class Runner:
        def __init__(self, **kwargs):
            workers.append(kwargs["settings"])

    monkeypatch.setattr(improve_admission, "choose_for_mission", choose)
    monkeypatch.setattr(worker_runner, "WorkerRunner", Runner)

    mission, ctx, _runner = loop.prepare(slot_key=None, now=NOW, **(
        {"selection": selection} if selected else {}))
    loop.commit(mission=mission, ctx=ctx, now=NOW, result=MissionResult(
        "failed", None, [], reason="x", stderr_fatal="usage limit"))

    expected = chosen if selected else configured
    (settings, kwargs), = judged
    assert settings is expected
    assert kwargs == ({"admission": selection.admission} if selected else {})
    assert workers == [expected] and workers[0] is expected
    want = expected.runner.improve
    conn = connect(db_path)
    try:
        row = conn.execute("SELECT * FROM missions WHERE id=?", (ctx.mission_id,)).fetchone()
        assert (row["runner"], row["model"]) == (want.backend, want.model)
    finally:
        conn.close()
    log = (loop._root / "activity.log").read_text()
    assert f"mission={ctx.mission_id} backend={want.backend} usage limit" in log
    assert loop._settings is configured
