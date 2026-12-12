"""shell (afx>) の killswitch reset と status: paper (記録のみ) と LATCH の判定。

判定は Commands 1 つ。ops を注入した後はその `record_only` (`is True` のときだけ)、未注入なら
broker の種類から決める。記録のみでは state に一切触れず、固定文を返す。"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agentic_fx.activity import Category
from agentic_fx.cli_surface import render_shell_help
from agentic_fx.ops import paper_dd_view
from agentic_fx.ops.kill_switch_marker_view import MARKER_PENDING_NOTICE

from tests.test_commands import _LatchBroker, _commands

UNCHANGED = ("paper の DD kill switch は記録のみです。取引は止まらず、"
             "解除や HWM の付け直しの操作は要りません (何も変えていません)")
FORMS = ["killswitch reset", "killswitch reset {gen}", "killswitch reset 99"]
RETIRED_FORMS = ["killswitch reconcile", "killswitch reconcile confirm",
                 "killswitch reconcile now"]


class _Forbidden:
    """触れたら失敗にする state の代わり。"""

    def __getattr__(self, name):
        raise AssertionError(f"state touched: {name}")


class _LoadOnly:
    """読む (load) だけを許し、書く・印を見る操作は失敗にする state の代わり。"""

    def __init__(self, store):
        self._store = store

    def load(self, *args, **kwargs):
        return self._store.load(*args, **kwargs)

    def __getattr__(self, name):
        raise AssertionError(f"state touched: {name}")


class _Ops:
    """注入する偽の ops。通知の sweep は呼ばれたら失敗にする。"""

    def __init__(self, record_only, status=None):
        self.record_only = record_only
        self._status = status
        self.notice_calls = 0

    def paper_dd_status(self):
        return self._status

    def emit_pending_guard_notices(self, after=None, **kwargs):
        self.notice_calls += 1
        raise AssertionError("guard notices emitted")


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


@pytest.mark.parametrize("form", FORMS)
def test_record_only_refuses_all_forms_without_touching_state(record_only_shell, monkeypatch,
                                                              form):
    shell = record_only_shell
    before = _snapshot(shell.state)
    acts_before = shell.activity.tail(50, Category.SYSTEM)
    notices = []
    monkeypatch.setattr(shell.cmds, "_emit_guard_notices",
                        lambda *a, **k: notices.append(a) or (_ for _ in ()).throw(
                            AssertionError("notices")))
    store = shell.cmds.state
    # reset は状態ファイルを読めるかを先に確かめる (読むだけ)。
    shell.cmds.state = _LoadOnly(store)
    try:
        out = shell.cmds.dispatch(form.format(gen=shell.gen))
    finally:
        shell.cmds.state = store
    assert out == UNCHANGED == paper_dd_view.RECORD_ONLY_UNCHANGED
    assert notices == []
    assert _snapshot(shell.state) == before
    assert shell.activity.tail(50, Category.SYSTEM) == acts_before
    if shell.ops is not None:
        assert shell.ops.notice_calls == 0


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


@pytest.mark.parametrize("form,usage", [
    ("killswitch reset x", "usage: killswitch reset [<世代>]"),
    ("killswitch reset 1 2", "usage: killswitch reset [<世代>]")])
def test_a_malformed_form_still_gets_its_usage(record_only_shell, form, usage):
    assert record_only_shell.cmds.dispatch(form) == usage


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
    assert cmds.dispatch("killswitch reset") == UNCHANGED


# ---------------------------------------------------------------- LATCH は現行どおり

def test_a_non_paper_broker_without_ops_resets_and_shows_the_marker_notice(tmp_path):
    _, state, _, cmds = _commands(tmp_path, _LatchBroker)
    state.update(kill_switch_latched=True)
    generation = state.load().kill_switch_generation
    assert cmds.record_only is False
    assert "LATCHED" in cmds.dispatch("status")
    out = cmds.dispatch(f"killswitch reset {generation}")
    assert out.startswith("kill switch ラッチを解除しました")
    assert state.load().kill_switch_latched is False
    state.update(kill_switch_latched=True)
    state._write_marker(state.load().kill_switch_generation)
    assert MARKER_PENDING_NOTICE in cmds.dispatch("status")
    assert MARKER_PENDING_NOTICE in cmds.dispatch(f"killswitch reset {generation + 1}")


@pytest.mark.parametrize("ops", [_Ops(False), MagicMock(), SimpleNamespace(record_only=1),
                                 SimpleNamespace(record_only="yes")],
                         ids=["false", "magicmock", "truthy_int", "truthy_str"])
def test_an_injected_ops_decides_and_only_a_true_value_means_record_only(tmp_path, ops):
    """PaperBroker でも、注入した ops が True でなければ LATCH の経路。偽物の truthy を倒さない。"""
    _, state, _, cmds = _commands(tmp_path)
    ops.emit_pending_guard_notices = lambda after=None, **kw: 0
    ops.paper_dd_status = lambda: None
    cmds.ops_service = ops
    state.update(kill_switch_latched=True)
    assert cmds.record_only is False
    assert "LATCHED" in cmds.dispatch("status")
    assert cmds.dispatch(f"killswitch reset {state.load().kill_switch_generation}").startswith(
        "kill switch ラッチを解除しました")


def test_the_status_and_the_operations_use_the_same_judgement(tmp_path):
    _, state, _, cmds = _commands(tmp_path)
    state.update(kill_switch_latched=True)
    generation = state.load().kill_switch_generation
    for flag in (True, False):
        cmds.ops_service = _Ops(flag)
        cmds.ops_service.emit_pending_guard_notices = lambda after=None, **kw: 0
        refused = cmds.dispatch("killswitch reset") == UNCHANGED
        shows_word = "記録のみ (paper)" in cmds.dispatch("status")
        assert refused is shows_word is flag
    assert generation == state.load().kill_switch_generation
