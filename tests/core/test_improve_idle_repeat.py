"""回数の上限なしの繰り返しと指示。空回りで止める。"""
from __future__ import annotations

import functools

import pytest

from agentic_fx import improve_notice_codes as codes
from agentic_fx.core import improve_repeat as ir
from agentic_fx.core.improve_gate import DirectiveGate
from agentic_fx.store import db as db_mod
from agentic_fx.store import improve_directives as store
from tests.core._improve_repeat_helpers import (
    NOW, Clock, Mono, Repeat, build, fake_waits, init_db, result)
from tests.core.test_improve_directive_gate import _call, _directive, _read, _state

NOTHING = codes.NOTICE_OBSERVATION_NOT_SUBMITTED
IDLE = {"calls": 0, "notice": NOTHING}
BUSY = {"calls": 1, "notice": NOTHING}
UNKNOWN = {"calls": None, "notice": NOTHING}
SUBMITTED = {"calls": 0, "submitted": True, "notice": NOTHING}
FAIL = {**IDLE, "result": result("failed")}


def _bounded(step, mono):
    """回ごとに単調時計を進め、止め損ねても呼び出しの期限で終わるようにする。"""
    return {"run": lambda ctx: mono.advance(1000), **step}


def _repeat(tmp_path, script, *, default=IDLE, **kw):
    mono = Mono()
    sup, _loop = build(init_db(tmp_path), tmp_path,
                       [_bounded(step, mono) for step in script],
                       default=_bounded(default, mono))
    fake_waits(sup, mono)
    sup._poll_sec = 30.0
    kw.setdefault("duration_sec", 86400)
    return Repeat(sup, mono=mono, **kw), mono


def test_an_unlimited_repeat_does_not_stop_for_idle(tmp_path):
    repeat, _ = _repeat(tmp_path, [], duration_sec=21000)
    outcome = repeat.run()
    assert (outcome.stop_reason, outcome.runs) == ("deadline", 21)


def test_idle_limit_stops_after_three(tmp_path):
    repeat, _ = _repeat(tmp_path, [], idle_limit=3)
    outcome = repeat.run()
    assert (outcome.stop_reason, outcome.runs) == ("idle_runs", 3)


def test_without_an_idle_limit_only_the_count_stops_a_repeat(tmp_path):
    repeat, _ = _repeat(tmp_path, [], max_runs=8)
    outcome = repeat.run()
    assert (outcome.stop_reason, outcome.runs) == ("max_runs", 8)


def test_a_failed_run_does_not_restart_the_idle_streak(tmp_path):
    repeat, _ = _repeat(tmp_path, [IDLE, IDLE, IDLE, IDLE, FAIL, IDLE], idle_limit=5)
    outcome = repeat.run()
    assert (outcome.stop_reason, outcome.runs) == ("idle_runs", 6)


@pytest.mark.parametrize("step", [BUSY, UNKNOWN, SUBMITTED])
def test_a_run_not_known_to_be_idle_restarts_the_streak(tmp_path, step):
    repeat, _ = _repeat(tmp_path, [IDLE, IDLE, IDLE, IDLE, step], idle_limit=5)
    outcome = repeat.run()
    assert (outcome.stop_reason, outcome.runs) == ("idle_runs", 10)


def test_an_unlimited_repeat_goes_past_24_runs_until_the_deadline(tmp_path):
    mono_ref = []
    step = {**BUSY, "run": lambda ctx: mono_ref[0].advance(100)}
    repeat, mono = _repeat(tmp_path, [], default=step, duration_sec=3600)
    mono_ref.append(mono)
    outcome = repeat.run()
    assert (outcome.stop_reason, outcome.runs) == ("deadline", 36)
    assert repeat.patches[-1]["stop_reason"] == "deadline"


def _gated(tmp_path, *, default=IDLE, max_runs=None):
    path = init_db(tmp_path)
    clock = Clock()
    mono = Mono()
    sup, loop = build(path, tmp_path, default=_bounded(default, mono), clock=clock)
    call = functools.partial(_call, sup, path, clock=clock, mono=mono)
    return path, sup, call, _directive(path, max_runs=max_runs)


def _write_limit(path, directive_id, limit):
    conn = db_mod.connect(path)
    conn.execute("UPDATE improve_directives SET idle_limit=? WHERE id=?", (limit, directive_id))
    conn.commit()
    conn.close()


def test_an_unlimited_directive_counts_idle_runs_across_calls(tmp_path):
    path, sup, call, directive_id = _gated(tmp_path)
    _write_limit(path, directive_id, 5)
    first = call(directive_id, max_runs=3)
    second = call(directive_id, max_runs=None)
    assert (first.stop_reason, first.runs) == (ir.STOP_MAX_RUNS, 3)
    assert (second.stop_reason, second.runs) == ("idle_runs", 2)
    assert _state(path, directive_id) == ("ended", "idle_runs")


def test_without_an_idle_limit_only_the_count_stops_a_directive(tmp_path):
    path, sup, call, directive_id = _gated(tmp_path, max_runs=8)
    outcome = call(directive_id, max_runs=8)
    assert (outcome.stop_reason, outcome.runs) == ("used_up", 8)


def test_an_unlimited_directive_runs_past_24(tmp_path):
    path, sup, call, directive_id = _gated(tmp_path, default=BUSY)
    outcome = call(directive_id, max_runs=30)
    assert (outcome.stop_reason, outcome.runs) == (ir.STOP_MAX_RUNS, 30)
    assert len(_read(path, lambda c: store.runs(c, directive_id))) == 30


def test_an_idle_verdict_that_cannot_be_read_is_unknown(tmp_path):
    path, sup, call, directive_id = _gated(tmp_path, default=UNKNOWN)
    outcome = call(directive_id, max_runs=7)
    assert (outcome.stop_reason, outcome.runs) == (ir.STOP_MAX_RUNS, 7)
