"""shell (afx>) の status: paper (記録のみ) と LATCH の判定。

判定は Commands 1 つ。ops を注入した後はその `record_only` (`is True` のときだけ)、未注入なら
broker の種類から決める。記録のみの status は固定の語と診断だけを出し、reconcile の案内を出さない。"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agentic_fx.activity import Category
from agentic_fx.cli_surface import render_shell_help
from agentic_fx.ops.kill_switch_marker_view import MARKER_PENDING_NOTICE

from tests.test_commands import _LatchBroker, _commands

RETIRED_FORMS = ["killswitch reconcile", "killswitch reconcile confirm",
                 "killswitch reconcile now"]


class _Forbidden:
    """触れたら失敗にする state の代わり。"""

    def __getattr__(self, name):
        raise AssertionError(f"state touched: {name}")


class _Ops:
    """注入する偽の ops。"""

    def __init__(self, record_only, status=None):
        self.record_only = record_only
        self._status = status

    def paper_dd_status(self):
        return self._status


def _latched_with_marker(state):
    state.update(kill_switch_latched=True)
    generation = state.load().kill_switch_generation
    state._write_marker(generation)
    return generation


def _snapshot(state):
    return (state._path.read_bytes(), state.reconcile_marker(),
            state.load().kill_switch_generation)


@pytest.fixture(params=["uninjected", "injected"])
def record_only_shell(request, tmp_path):
    """PaperBroker の shell。ラッチ中・marker あり。ops は未注入か record_only=True を注入。"""
    conn, state, activity, cmds = _commands(tmp_path)
    generation = _latched_with_marker(state)
    ops = None
    if request.param == "injected":
        ops = _Ops(True)
        cmds.ops_service = ops
    return SimpleNamespace(cmds=cmds, state=state, activity=activity, gen=generation, ops=ops)


@pytest.mark.parametrize("form", RETIRED_FORMS)
def test_the_retired_reconcile_forms_only_show_the_help_and_touch_nothing(
        record_only_shell, form):
    shell = record_only_shell
    before = _snapshot(shell.state)
    acts_before = shell.activity.tail(50, Category.SYSTEM)
    store = shell.cmds.state
    shell.cmds.state = _Forbidden()
    try:
        out = shell.cmds.dispatch(form)
    finally:
        shell.cmds.state = store
    assert out == render_shell_help()
    assert _snapshot(shell.state) == before
    assert shell.activity.tail(50, Category.SYSTEM) == acts_before


def test_record_only_status_is_the_word_with_a_diagnostic_and_no_reconcile_guidance(
        record_only_shell):
    out = record_only_shell.cmds.dispatch("status")
    assert out.splitlines()[1] == "kill switch: 記録のみ (paper)"
    assert "旧ラッチの残り" in out and "旧い解除途中の印の残り" in out
    assert "reconcile" not in out and "LATCHED" not in out


def test_injected_record_only_without_details_still_hides_the_reconcile_guidance(tmp_path):
    _, state, _, cmds = _commands(tmp_path, _LatchBroker)
    _latched_with_marker(state)
    cmds.ops_service = _Ops(True, status=None)
    out = cmds.dispatch("status")
    assert "kill switch: 記録のみ (paper)" in out
    assert "reconcile" not in out and "LATCHED" not in out


# ---------------------------------------------------------------- LATCH は現行どおり

def test_a_non_paper_broker_without_ops_shows_the_latch_and_the_marker_notice(tmp_path):
    _, state, _, cmds = _commands(tmp_path, _LatchBroker)
    state.update(kill_switch_latched=True)
    assert cmds.record_only is False
    assert "LATCHED" in cmds.dispatch("status")
    state.update(kill_switch_latched=True)
    state._write_marker(state.load().kill_switch_generation)
    assert MARKER_PENDING_NOTICE in cmds.dispatch("status")


@pytest.mark.parametrize("ops", [_Ops(False), MagicMock(), SimpleNamespace(record_only=1),
                                 SimpleNamespace(record_only="yes")],
                         ids=["false", "magicmock", "truthy_int", "truthy_str"])
def test_an_injected_ops_decides_and_only_a_true_value_means_record_only(tmp_path, ops):
    """PaperBroker でも、注入した ops が True でなければ LATCH の経路。偽物の truthy を倒さない。"""
    _, state, _, cmds = _commands(tmp_path)
    ops.paper_dd_status = lambda: None
    cmds.ops_service = ops
    state.update(kill_switch_latched=True)
    assert cmds.record_only is False
    assert "LATCHED" in cmds.dispatch("status")


def test_the_status_and_the_record_only_judgement_agree(tmp_path):
    _, state, _, cmds = _commands(tmp_path)
    state.update(kill_switch_latched=True)
    for flag in (True, False):
        cmds.ops_service = _Ops(flag)
        shows_word = "記録のみ (paper)" in cmds.dispatch("status")
        assert cmds.record_only is shows_word is flag
