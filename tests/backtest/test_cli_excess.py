"""人の submit・bless・再評価の返答と確認画面に、上乗せの行と警告が出る。"""
from __future__ import annotations

import argparse
import dataclasses

import pytest

from agentic_fx.backtest import cli, plugin_deploy_cli
from agentic_fx.ops import excess_view
from agentic_fx.plugin import switch
from agentic_fx.store import approvals as approvals_store
from tests.excess_support import DIRECTIONS, EXCESS
from tests.fixtures.bless_terminal import FakeTerminal
from tests.plugin.test_switch_floor_modes import (  # noqa: F401
    NOW, _fake_pytest_ok, _ok_gate, _write_strategy_candidate, env)

NEGATIVE = {**EXCESS, "value": -0.02}
WARNING = "警告: 上乗せが 0 以下です (−0.02R)"
FIRST_LINE = "上乗せ −0.02R (90%: −0.01〜+0.13、1,341 件)。強みは未証明"


def _negative_gate(conn, **kw):
    return dataclasses.replace(_ok_gate(conn, **kw), excess=NEGATIVE,
                               directions=DIRECTIONS)


def _candidate(env, monkeypatch):
    root, plugins_dir, conn, settings = env
    _write_strategy_candidate(plugins_dir / "_human" / "st")
    monkeypatch.setattr(switch, "run_gate_pytest", _fake_pytest_ok)
    monkeypatch.setattr(
        "agentic_fx.plugin.strategy_gate.evaluate_strategy_adoption_gate",
        _negative_gate)
    return root, conn, settings


def test_submit_reply_carries_the_warning_and_does_not_stop(env, monkeypatch, capsys):
    root, conn, settings = _candidate(env, monkeypatch)
    rc = cli._plugin_submit(conn, settings,
                            argparse.Namespace(name="st", from_kind="_human"), root)
    out = capsys.readouterr()
    assert rc == 0 and "承認申請 id=1 (pending)" in out.out
    assert WARNING in out.err and FIRST_LINE in out.err


def test_bless_shows_the_lines_before_asking_and_in_the_reply(env, monkeypatch, capsys):
    root, conn, settings = _candidate(env, monkeypatch)
    terminal = FakeTerminal()
    seen = []
    real_ask = terminal.ask
    terminal.ask = lambda prompt, **kw: (seen.append("".join(terminal.shown)),
                                         real_ask(prompt, **kw))[1]
    monkeypatch.setattr(cli, "_open_terminal", lambda: terminal)
    rc = cli._plugin_bless(conn, settings,
                           argparse.Namespace(name="st", from_kind="_human"), root)
    assert rc == 0
    assert WARNING in seen[0] and FIRST_LINE in seen[0]
    err = capsys.readouterr().err
    assert WARNING in err and FIRST_LINE in err


@pytest.mark.parametrize("status", ["created", "existing"])
def test_reevaluate_reply_carries_the_warning(env, monkeypatch, capsys, status):
    root, _plugins, conn, settings = env
    approval_id = approvals_store.create(
        conn, "plugin", {"name": "st", "kind": "strategy",
                         "excess": {**NEGATIVE, "declared": ["long"]}}, NOW)
    monkeypatch.setattr(
        switch, "reevaluate_deployed",
        lambda *a, **kw: switch.ReevaluationResult("st", status, approval_id))
    rc = plugin_deploy_cli.plugin_reevaluate(
        conn, settings, argparse.Namespace(name="st", all_deployed=False, yes=True), root)
    assert rc == 0
    err = capsys.readouterr().err
    assert WARNING in err and FIRST_LINE in err


def test_an_unreadable_row_does_not_break_the_reply(env):
    conn = env[2]
    assert excess_view.approval_lines(conn, 999) == []
