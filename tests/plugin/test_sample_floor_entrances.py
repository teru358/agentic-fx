"""標本の判定が submit・bless・再評価の入口で同じになること。共有ゲートは実物で、
再生と履歴検査だけを偽装する (改善ループの入口は tests/loops 側)。"""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from agentic_fx.backtest import holdout
from agentic_fx.plugin import strategy_adapter, strategy_gate, switch
from tests.fixtures.bless_terminal import bless_terminal  # noqa: F401
from tests.history_support import gate_evidence
from tests.plugin.deploy_world import at
from tests.plugin.reevaluation_world import STARTED, RealWorld, strategy_py
from tests.plugin.test_reevaluate_deployed import Recorder
from tests.plugin.test_switch_floor_modes import _fake_pytest_ok

pytestmark = pytest.mark.usefixtures("bless_terminal")

PAIRS = ("USDJPY", "EURUSD")
CONFIG = ("kind: strategy\ntimeframe: 1h\npairs: [USDJPY, EURUSD]\n"
          "exit_mode: levels\nmax_bars: 50\nparams: {}\n")

# (USDJPY の件数, EURUSD の件数, 不足の理由の数字。None は標本が足りる)
CASES = [(40, 0, 0), (15, 15, 15), (30, 29, 29), (30, 30, None)]


class _Source:
    cpu_sec = None

    def close(self):
        pass


@pytest.fixture
def world(tmp_path, monkeypatch):
    world = RealWorld(tmp_path)
    world.settings.pairs = list(PAIRS)
    counts: dict[str, int] = {}

    def replay(settings, *, symbol, record_fn, **kw):
        n = counts[symbol]
        return {"trades": n, "pf": 1.5, "win_rate": 0.5, "avg_r": 0.1,
                "max_drawdown": 0.05, "total_pnl": 10.0, "eval_bars": 1000,
                "evaluable": n >= 30, "fallback_spread_used": False}

    monkeypatch.setattr(holdout, "run_in_sample", replay)
    monkeypatch.setattr(holdout, "run_holdout_gate", replay)
    monkeypatch.setattr(strategy_adapter, "build_intent_source",
                        lambda meta, **kw: _Source())
    monkeypatch.setattr(
        strategy_gate, "_check_history",
        lambda *a, now, settings, **kw: (
            gate_evidence(settings, now), None, now))
    monkeypatch.setattr(switch, "run_gate_pytest", _fake_pytest_ok)
    # 偽の証跡は USDJPY の分しかないので、bless の照合は通ったことにする
    monkeypatch.setattr(
        switch, "_approval_evidence_check",
        lambda *a, **kw: SimpleNamespace(ok=True, status="verified"))
    world.counts = counts
    return world


def _human_dir(world):
    directory = world.root / "_human" / "two"
    directory.mkdir(parents=True)
    (directory / "plugin.py").write_text(strategy_py())
    (directory / "config.yaml").write_text(CONFIG)
    (directory / "test_plugin.py").write_text("def test_x():\n    pass\n")
    return directory


@pytest.mark.parametrize("usdjpy, eurusd, shortfall", CASES)
def test_submit_judges_each_pair(world, usdjpy, eurusd, shortfall):
    world.counts.update(USDJPY=usdjpy, EURUSD=eurusd)

    def submit():
        return switch.submit_candidate(
            world.conn, name="two", staging_dir=_human_dir(world).parent,
            candidate_origin="human", mission_id=None, backlog_id=None,
            settings=world.settings, now=STARTED)

    if shortfall is None:
        assert isinstance(submit(), int)
    else:
        with pytest.raises(ValueError) as raised:
            submit()
        assert f"(insufficient_trades:{shortfall})" in str(raised.value)


@pytest.mark.parametrize("usdjpy, eurusd, shortfall", CASES)
def test_bless_judges_each_pair(world, usdjpy, eurusd, shortfall):
    world.counts.update(USDJPY=usdjpy, EURUSD=eurusd)

    def bless():
        return switch.bless_candidate(
            world.conn, name="two", human_dir=_human_dir(world),
            settings=world.settings, now=STARTED, decided_by="human_cli")

    if shortfall is None:
        assert isinstance(bless(), int)
    else:
        with pytest.raises(ValueError) as raised:
            bless()
        assert f"(insufficient_trades:{shortfall})" in str(raised.value)


@pytest.mark.parametrize("usdjpy, eurusd, shortfall", CASES)
def test_reevaluation_judges_each_pair(world, usdjpy, eurusd, shortfall):
    version = world.strategy("a", strategy_py(), config=CONFIG, name="two")
    world.bless_like(version, 1, name="two")
    world.counts.update(USDJPY=usdjpy, EURUSD=eurusd)
    activity = Recorder()

    result = switch.reevaluate_deployed(
        world.conn, name="two", plugins_root=world.root,
        settings=world.settings, now=at(1) + timedelta(days=1),
        activity=activity)

    if shortfall is None:
        assert result.status == "created"
    else:
        assert (result.status, result.reason) == (
            "unevaluable", f"insufficient_trades:{shortfall}")
        short = ",".join(
            f"{pair}:{n}" for pair, n in (("USDJPY", usdjpy), ("EURUSD", eurusd))
            if n < 30)
        assert ("reevaluation_unevaluable",
                f"name=two reason=insufficient_trades:{shortfall} "
                f"short_pairs={short}") in activity.events
