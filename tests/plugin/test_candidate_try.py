"""`afx plugin try`: in-sample だけの試し。再生と worker は実物を使う。"""
from __future__ import annotations

import json
import signal
import sqlite3
from unittest.mock import patch

import pytest

from agentic_fx.backtest import holdout
from agentic_fx.entry import main
from agentic_fx.ops import supervise_view
from agentic_fx.plugin import candidate_try, sandbox, strategy_adapter, strategy_gate, switch
from agentic_fx.store import backtest_runs
from tests.fixtures import baseline_world as bw
from tests.fixtures import indicator_wiring as fx
from tests.fixtures.wiring_envs import bump_indicator_version
from tests.plugin.candidate_try_world import (
    CONFIG, NOW, PINNED_CONFIG, TWO_PAIR_CONFIG, TryWorld, child_pids, scaled_py, strategy_py,
)
from tests.plugin.test_switch_floor_modes import _fake_pytest_ok

# 評価の時刻を決める履歴検査も本物を通す
pytestmark = pytest.mark.real_history_guard


@pytest.fixture
def world(tmp_path):
    w = TryWorld(tmp_path)
    yield w
    w.conn.close()


@pytest.fixture
def real_replay():
    """`holdout.run_in_sample` の前後に処理を挟む。再生そのものは本物。"""
    real = holdout.run_in_sample

    def install(monkeypatch, *, before=None, after=None):
        def run(settings, **kwargs):
            if before is not None:
                before(kwargs)
            result = real(settings, **kwargs)
            if after is not None:
                after(kwargs)
            return result

        monkeypatch.setattr(holdout, "run_in_sample", run)

    return install


def _cli(world, monkeypatch, capsys, *argv):
    monkeypatch.chdir(world.root)
    monkeypatch.delenv("AFX_ROOT", raising=False)
    with patch("agentic_fx.backtest.cli.ensure_initialized"):
        rc = main(["--root", str(world.root), *argv])
    out = capsys.readouterr()
    return rc, out.out, out.err


def _submit(world, name="cand"):
    return switch.submit_candidate(
        world.conn, name=name, staging_dir=world.plugins / "_human",
        candidate_origin="human", mission_id=None, backlog_id=None,
        settings=world.settings, now=NOW)


def _assert_nothing_left(world, children_before):
    assert world.rows() == []
    assert world.leftover_inputs() == []
    assert child_pids() <= children_before


# --- 端から端まで -----------------------------------------------------------------

def test_cli_try_runs_a_real_worker_and_records_one_row_per_pair(
        world, monkeypatch, capsys):
    world.candidate(py=scaled_py(), config=TWO_PAIR_CONFIG)
    before = child_pids()

    rc, out, err = _cli(world, monkeypatch, capsys,
                        "plugin", "try", "cand", "--from", "_human")

    assert rc == 0, err
    result = json.loads(out)
    assert set(result) == {
        "name", "content_hash", "timeframe", "directions", "pairs", "tried_versions",
        "holdout_seen", "period", "history_epoch", "settings_hash"}
    assert result["name"] == "cand"
    assert result["content_hash"] == world.content_hash()
    assert result["timeframe"] == "1h"
    assert set(result["pairs"]) == {"USDJPY", "EURUSD"}
    usd = result["pairs"]["USDJPY"]
    assert usd["trades"] >= 30
    # 評価した期間の長さが分かる値は、候補を試す側に返さない
    assert not [key for key in ("eval_days", "eval_bars", "month_blocks") if key in out]
    assert result["pairs"]["EURUSD"]["trades"] >= 30
    assert usd["floor"] in ("met", "not_met")
    assert set(usd["by_direction"]) == {"long", "short"}
    assert set(usd["vs_unconditional"]) == {"long", "short", "reason"}
    assert usd["vs_unconditional"]["reason"] is None
    assert usd["vs_unconditional"]["long"] in ("above", "below")
    assert result["tried_versions"] == {"USDJPY": 1, "EURUSD": 1}
    assert result["holdout_seen"] == 0

    rows = world.rows()
    assert [(r["scope"], r["issued_by"], r["pair"]) for r in rows] == [
        ("human_custom", "human_cli", "USDJPY"), ("human_custom", "human_cli", "EURUSD")]
    for row in rows:
        assert row["plugin_ref"] == "plugins/_human/cand"
        assert row["content_hash"] == result["content_hash"]
        assert json.loads(row["params_json"])["try"] == 1
        assert row["snapshot_id"] is not None and row["inputs_json"]
        assert row["mission_id"] is None
        assert json.loads(row["metrics_json"])["eval_days"] > 0
        assert row["period_start"] == result["period"][row["pair"]]["start"]
        assert row["period_end"] == result["period"][row["pair"]]["end"]
    assert world.leftover_inputs() == []
    assert child_pids() <= before


def test_try_never_calls_the_holdout_replay(world, monkeypatch):
    world.candidate()

    def forbidden(*a, **kw):
        raise AssertionError("holdout was replayed")

    monkeypatch.setattr(holdout, "run_holdout_gate", forbidden)
    world.try_()


def test_rewriting_holdout_prices_changes_nothing_but_the_snapshot(world):
    world.candidate(py=scaled_py(), config=TWO_PAIR_CONFIG)
    first = world.try_()
    end = first["period"]["USDJPY"]["end"]

    world.rewrite_bars_from(end, lambda o, h, l, c: (o * 2, h * 2.5, l * 0.5, l * 0.6))
    second = world.try_()

    for key in ("pairs", "period", "settings_hash", "content_hash"):
        assert second[key] == first[key]
    ids = [row["snapshot_id"] for row in world.rows()]
    assert ids[0] == ids[1] != ids[2] == ids[3]


def test_try_ends_where_the_submit_gate_ends_in_sample(world, monkeypatch):
    world.candidate()
    monkeypatch.setattr(switch, "run_gate_pytest", _fake_pytest_ok)
    # 最後の足を今より前に置く。評価の時刻は今でなく最後の確定足で決まる
    world.conn.execute("DELETE FROM ohlcv_history WHERE bar_time >= '2026-11-07'")
    world.conn.commit()
    tried = world.try_()
    assert tried["period"]["USDJPY"]["end"].startswith("2026-10-07")
    _submit(world)
    ends = {r["period_end"] for r in world.rows() if r["scope"] == "in_sample"}
    assert ends == {tried["period"]["USDJPY"]["end"]}


@pytest.mark.parametrize("extra", [
    ["--from", "2026-01-01"], ["--from", "_human", "--to", "2026-11-01"],
    ["--from", "_human", "--symbol", "USDJPY"], ["--from", "_human", "--timeframe", "4h"]])
def test_no_argument_can_name_a_period_pair_or_timeframe(world, monkeypatch, capsys, extra):
    with pytest.raises(SystemExit) as raised:
        _cli(world, monkeypatch, capsys, "plugin", "try", "cand", *extra)
    assert raised.value.code == 2


# --- 記録の扱い -------------------------------------------------------------------

def test_try_rows_stay_out_of_improve_material_and_supervision(world):
    world.candidate()
    result = world.try_()
    assert backtest_runs.in_sample_view(world.conn) == []
    assert backtest_runs.latest_in_sample_metrics(
        world.conn, result["content_hash"], pair="USDJPY", variant="candidate",
        source="dukascopy", base_interval="5m", name="cand") is None
    for mission_id in (None, 1):
        trials = supervise_view._trials(
            world.conn, mission_id, world.settings, levels=True)
        assert trials["items"] == []


def test_the_approval_counts_tried_versions_but_not_backtest_run_rows(
        world, monkeypatch, capsys):
    monkeypatch.setattr(switch, "run_gate_pytest", _fake_pytest_ok)
    # `backtest run --plugin` の行 (配備の場所の strategy を人が回したもの)
    directory = world.plugins / "other"
    directory.mkdir()
    for name, text in (("plugin.py", strategy_py(note="backtest-run")),
                       ("config.yaml", CONFIG),
                       ("test_plugin.py", "def test_x():\n    pass\n")):
        (directory / name).write_text(text)
    rc, _out, err = _cli(
        world, monkeypatch, capsys, "backtest", "run", "--plugin", "other",
        "--symbol", "USDJPY", "--source", "dukascopy", "--base-interval", "5m",
        "--from", "2026-09-10", "--to", "2026-09-12")
    assert rc == 0, err

    world.candidate(py=strategy_py(note="v1"))
    assert world.try_()["tried_versions"] == {"USDJPY": 1}
    world.candidate(py=strategy_py(note="v2"))
    assert world.try_()["tried_versions"] == {"USDJPY": 2}
    assert world.try_()["tried_versions"] == {"USDJPY": 2}
    world.candidate(py=strategy_py(note="v3"))
    approval_id = _submit(world)

    payload = json.loads(world.conn.execute(
        "SELECT payload_json FROM approval_requests WHERE id=?",
        (approval_id,)).fetchone()[0])
    assert payload["excess"]["tried_versions"] == {"USDJPY": 3}


# --- holdout_seen -----------------------------------------------------------------

def _seen(world, name="cand"):
    return candidate_try.holdout_seen(world.conn, name)


def test_holdout_seen_counts_a_successful_submit_on_every_pair_once(world, monkeypatch):
    monkeypatch.setattr(switch, "run_gate_pytest", _fake_pytest_ok)
    world.candidate(py=scaled_py(), config=TWO_PAIR_CONFIG)
    assert world.try_()["holdout_seen"] == 0
    _submit(world)
    assert [r["scope"] for r in world.rows()].count("holdout_gate") == 2
    assert world.try_()["holdout_seen"] == 1


def test_holdout_seen_counts_versions_rejected_on_the_holdout(world, monkeypatch):
    monkeypatch.setattr(switch, "run_gate_pytest", _fake_pytest_ok)
    world.settings.improve.gate.require_holdout_evaluable = True
    world.candidate(py=strategy_py(note="v1"))
    end = world.try_()["period"]["USDJPY"]["end"]
    # holdout の足を平らにして、holdout だけ取引が無くなるようにする
    world.rewrite_bars_from(end, lambda o, h, l, c: (150.0, 150.05, 149.95, 150.0))

    for note in ("v1", "v2"):
        world.candidate(py=strategy_py(note=note))
        with pytest.raises(ValueError, match="unprofitable"):
            _submit(world)

    assert _seen(world) == 2
    assert _seen(world, "another") == 0


def test_a_version_seen_only_by_reevaluation_is_not_holdout_seen(world, monkeypatch):
    world.candidate()
    live = world.plugins / "cand"
    live.mkdir()
    for name in ("plugin.py", "config.yaml", "test_plugin.py"):
        (live / name).write_bytes((world.plugins / "_human" / "cand" / name).read_bytes())
    fx.deploy_approved(world.conn, world.plugins, ["cand"], now=NOW)

    result = switch.reevaluate_deployed(
        world.conn, name="cand", plugins_root=world.plugins,
        settings=world.settings, now=NOW)

    assert result.status == "created", result
    assert "holdout_gate" in {r["scope"] for r in world.rows()}
    assert _seen(world) == 0


def test_versions_tried_by_an_improve_mission_are_not_holdout_seen(tmp_path):
    with bw.open_world(tmp_path / "w") as improve:
        mission_id = bw.run_manual(improve, bw.candidate_files(name="fresh"))
        rows = improve.conn.execute(
            "SELECT mission_id, plugin_ref FROM backtest_runs "
            "WHERE scope='holdout_gate' AND variant='candidate'").fetchall()
        assert rows and {r[1] for r in rows} == {"plugins/fresh"}, mission_id
        assert all(r[0] is not None for r in rows)
        assert candidate_try.holdout_seen(improve.conn, "fresh") == 0


# --- 版の固定と lock --------------------------------------------------------------

def test_try_takes_no_plugin_lock_and_another_submit_is_not_kept_waiting(
        world, monkeypatch, real_replay):
    monkeypatch.setattr(switch, "run_gate_pytest", _fake_pytest_ok)
    world.candidate()
    world.candidate("other", py=strategy_py(note="other"))
    taken: list = []
    submitted: list[int] = []
    switch.set_plugin_lock_owner_guard(lambda *a, **kw: taken.append(a))
    try:
        def submit_other(kwargs):
            if kwargs["plugin_ref"] != "plugins/_human/cand" or submitted:
                return
            assert taken == []          # ここまで try は lock を取っていない
            submitted.append(_submit(world, "other"))
            del taken[:]

        real_replay(monkeypatch, before=submit_other)
        world.try_()
    finally:
        switch.set_plugin_lock_owner_guard(None)
    assert submitted and taken == []


def test_a_candidate_edited_during_the_replay_yields_no_result(
        world, monkeypatch, real_replay):
    directory = world.candidate()
    before = child_pids()
    real_replay(monkeypatch, after=lambda kw: (directory / "test_plugin.py").write_text(
        "def test_edited():\n    pass\n"))
    with pytest.raises(candidate_try.TryRefused, match="もう一度実行してください"):
        world.try_()
    _assert_nothing_left(world, before)


@pytest.mark.parametrize("config", [PINNED_CONFIG, PINNED_CONFIG.replace(
    "[USDJPY]", "[USDJPY, EURUSD]")], ids=["one_pair", "second_worker_refuses"])
def test_an_indicator_replaced_during_the_replay_yields_no_result(
        world, monkeypatch, real_replay, config):
    pin = world.deploy_indicator()
    world.candidate(config=config.replace("{plugin: sma}", f"{{plugin: sma, pin: {pin}}}"))
    before = child_pids()
    bumped: list = []

    def bump(kwargs):
        if not bumped:
            bumped.append(bump_indicator_version(
                world.conn, world.plugins, "sma", now=NOW))

    real_replay(monkeypatch, after=bump)
    with pytest.raises(candidate_try.TryRefused, match="もう一度実行してください"):
        world.try_()
    assert bumped
    _assert_nothing_left(world, before)


def test_an_unpinned_indicator_is_refused_with_the_submit_message(world):
    world.deploy_indicator()
    world.candidate(config=PINNED_CONFIG)
    with pytest.raises(candidate_try.TryRefused) as raised:
        world.try_()
    assert str(raised.value) == "indicator_unresolved:sma:unpinned"
    with pytest.raises(ValueError) as submitted:
        _submit_with_fake_pytest(world)
    assert str(submitted.value) == str(raised.value)


def _submit_with_fake_pytest(world):
    with patch.object(switch, "run_gate_pytest", _fake_pytest_ok):
        return _submit(world)


# --- 保存・期限・中断 -------------------------------------------------------------

def test_failing_to_save_the_second_pair_leaves_no_row(world, monkeypatch):
    world.candidate(py=scaled_py(), config=TWO_PAIR_CONFIG)
    real = backtest_runs.save_human_run
    calls: list = []

    def second_fails(conn, **kwargs):
        calls.append(kwargs["pair"])
        if len(calls) == 2:
            raise sqlite3.OperationalError("disk I/O error")
        return real(conn, **kwargs)

    monkeypatch.setattr(backtest_runs, "save_human_run", second_fails)
    with pytest.raises(candidate_try.TryNotEvaluated):
        world.try_()
    assert calls == ["USDJPY", "EURUSD"]
    assert not world.conn.in_transaction
    assert world.rows() == []


class _Switch:
    """再生の区切りで呼ばれた回数が `after` を超えたら on にする。"""

    def __init__(self, after: int):
        self.calls, self.after = 0, after

    def __call__(self) -> bool:
        self.calls += 1
        return self.calls > self.after


@pytest.mark.parametrize("how", ["deadline", "interrupt"])
def test_stopping_in_the_middle_of_a_replay_writes_nothing(
        world, monkeypatch, real_replay, how):
    world.candidate(py=scaled_py(), config=TWO_PAIR_CONFIG)
    before = child_pids()
    running: list[set[int]] = []
    stop = _Switch(10**9)
    finished: list = []

    def arm(kwargs):
        stop.after = stop.calls + 50            # 再生に入ってから少し進んで切る
        source = kwargs["intent_source"]
        real_call = source._inner.__class__.__call__

        def observe(inner, bar):
            result = real_call(inner, bar)
            if not running:
                running.append(child_pids() - before)
            return result

        monkeypatch.setattr(source._inner.__class__, "__call__", observe)

    real_replay(monkeypatch, before=arm, after=finished.append)
    overrides = ({"deadline": 1.0, "clock": lambda: 2.0 if stop() else 0.0}
                 if how == "deadline" else {"interrupted": stop})
    with pytest.raises(candidate_try.TryAborted):
        world.try_(**overrides)

    assert running and running[0], "the worker never started"
    assert finished == [], "the replay ran to the end"
    _assert_nothing_left(world, before)


def test_a_deadline_that_passes_just_before_saving_writes_nothing(world, monkeypatch):
    world.candidate()
    now = [0.0]
    real = candidate_try._save

    def late_save(conn, rows, check_stop):
        now[0] = 2.0
        real(conn, rows, check_stop)

    monkeypatch.setattr(candidate_try, "_save", late_save)
    with pytest.raises(candidate_try.TryAborted):
        world.try_(deadline=1.0, clock=lambda: now[0])
    assert world.rows() == []
    assert not world.conn.in_transaction


def test_ctrl_c_on_the_cli_is_rc1_and_cleans_up(
        world, monkeypatch, capsys, real_replay):
    world.candidate()
    before = child_pids()
    handler = signal.getsignal(signal.SIGINT)
    real_replay(monkeypatch, before=lambda kw: signal.raise_signal(signal.SIGINT))

    rc, out, err = _cli(world, monkeypatch, capsys,
                        "plugin", "try", "cand", "--from", "_human")

    assert (rc, out) == (1, "")
    assert "中断しました" in err
    assert signal.getsignal(signal.SIGINT) is handler
    _assert_nothing_left(world, before)


def test_the_cli_deadline_is_ten_minutes(world, monkeypatch, capsys):
    world.candidate()
    seen: dict = {}
    monkeypatch.setattr(candidate_try, "run_try",
                        lambda conn, **kw: seen.update(kw) or {})
    monkeypatch.setattr("agentic_fx.backtest.cli.time.monotonic", lambda: 100.0)
    rc, _out, err = _cli(world, monkeypatch, capsys,
                         "plugin", "try", "cand", "--from", "_human")
    assert rc == 0, err
    assert seen["deadline"] == 700.0


# --- 断り方 -----------------------------------------------------------------------

def _both_messages(world, monkeypatch, capsys):
    monkeypatch.setattr(switch, "run_gate_pytest", _fake_pytest_ok)
    tried = _cli(world, monkeypatch, capsys, "plugin", "try", "cand", "--from", "_human")
    submitted = _cli(
        world, monkeypatch, capsys, "plugin", "submit", "cand", "--from", "_human")
    return tried, submitted


@pytest.mark.parametrize("py, config, stage", [
    ("import os\n" + strategy_py(), CONFIG, "source"),
    (None, CONFIG.replace("max_bars: 50", "max_bars: 999999"), "contract"),
    (None, "kind: nonsense\n", "discovery"),
], ids=["source", "max_bars", "loader"])
def test_inspection_failures_read_like_submit_and_keep_the_gate_stage(
        world, monkeypatch, capsys, py, config, stage):
    world.candidate(py=py, config=config)
    tried, submitted = _both_messages(world, monkeypatch, capsys)
    assert tried[0] == submitted[0] == 1
    assert tried[2] == submitted[2] != ""
    assert tried[1] == ""

    failures: list = []
    with pytest.raises(ValueError):
        switch._run_full_gate(
            world.conn, world.plugins / "_human" / "cand", name="cand",
            settings=world.settings, now=NOW, plugins_root=world.plugins,
            failure_sink=failures.append)
    assert [f.stage for f in failures] == [stage]
    assert world.rows() == []


def test_try_without_from_human_is_refused(world, monkeypatch, capsys):
    world.candidate()
    rc, out, err = _cli(world, monkeypatch, capsys, "plugin", "try", "cand")
    assert (rc, out) == (1, "")
    assert "afx plugin try --from _human" in err


def test_an_indicator_candidate_is_sent_to_submit(world, monkeypatch, capsys):
    fx.write_indicator(world.plugins / "_human", "sma")
    rc, _out, err = _cli(world, monkeypatch, capsys,
                         "plugin", "try", "sma", "--from", "_human")
    assert rc == 1
    assert "afx plugin submit --from _human sma" in err
    assert world.rows() == []


def test_an_unconfigured_history_source_is_refused_like_submit(world):
    world.candidate()
    world.settings.backtest.eval_source = "none"
    with pytest.raises(candidate_try.TryRefused, match="履歴源が設定されていません"):
        world.try_()


def test_an_unisolatable_environment_is_not_an_evaluation(world, monkeypatch, capsys):
    world.candidate()
    before = child_pids()

    def unavailable(self, *a, **kw):
        raise sandbox.SandboxError("cannot isolate", code="sandbox_unavailable")

    monkeypatch.setattr(sandbox.PluginSession, "__enter__", unavailable)
    rc, out, err = _cli(world, monkeypatch, capsys,
                        "plugin", "try", "cand", "--from", "_human")
    assert (rc, out) == (1, "")
    assert "候補を評価していません" in err
    _assert_nothing_left(world, before)


def test_a_crashing_candidate_is_refused_and_leaves_nothing(world):
    world.candidate(py=("def evaluate(df, indicators, signals, params):\n"
                        "    raise RuntimeError('boom')\n"))
    before = child_pids()
    with pytest.raises(candidate_try.TryRefused, match="plugin 'cand':"):
        world.try_()
    _assert_nothing_left(world, before)


def test_a_failing_comparison_alone_still_reports_the_results(world, monkeypatch):
    from agentic_fx.backtest import excess

    def broken(*a, **kw):
        raise RuntimeError("cannot score")

    monkeypatch.setattr(excess, "measure_excess", broken)
    world.candidate()
    result = world.try_()
    assert result["pairs"]["USDJPY"]["vs_unconditional"] == {
        "long": "unknown", "short": "unknown", "reason": "measure_failed"}
    assert result["pairs"]["USDJPY"]["trades"] >= 30


def test_too_few_trades_and_the_floor_are_reported_per_pair(world):
    world.candidate(py="def evaluate(df, indicators, signals, params):\n"
                       "    return {'action': 'hold', 'rationale': 'flat'}\n")
    pair = world.try_()["pairs"]["USDJPY"]
    assert (pair["floor"], pair["floor_conditions"]) == (
        "few_trades", ["insufficient_trades:0"])


def test_an_unprofitable_candidate_is_not_met_with_the_gate_conditions(world):
    world.settings.improve.gate.min_pf = 1000.0
    world.candidate()
    pair = world.try_()["pairs"]["USDJPY"]
    assert pair["floor"] == "not_met"
    assert [c.split("=")[0] for c in pair["floor_conditions"]] == ["pf"]


def test_missing_reference_history_reads_like_the_submit_gate(world, monkeypatch):
    def missing(*a, **kw):
        raise holdout.ReferenceHistoryMissingError("JP225", "1h", "not_imported")

    monkeypatch.setattr(holdout, "require_reference_history", missing)
    world.candidate()
    before = child_pids()
    with pytest.raises(candidate_try.TryRefused) as tried:
        world.try_()
    with pytest.raises(ValueError) as submitted:
        _submit_with_fake_pytest(world)
    assert str(tried.value) == str(submitted.value)
    assert world.leftover_inputs() == []
    assert child_pids() <= before


def test_a_missing_candidate_is_refused_like_submit(world, monkeypatch, capsys):
    tried, submitted = _both_messages(world, monkeypatch, capsys)
    assert tried[0] == submitted[0] == 1
    assert tried[1] == ""
    assert tried[2] == submitted[2] != ""


# --- 名前・pair・保存の直前 -------------------------------------------------------

@pytest.mark.parametrize("kind", ["relative", "absolute"])
def test_a_name_that_leaves_the_human_area_is_refused_like_submit(
        world, monkeypatch, capsys, kind):
    outside = world.plugins / "other"
    outside.mkdir()
    source = world.candidate()
    for name in ("plugin.py", "config.yaml", "test_plugin.py"):
        (outside / name).write_bytes((source / name).read_bytes())
    name = "../other" if kind == "relative" else str(outside)
    monkeypatch.setattr(switch, "inspect_candidate", _must_not_run)

    rc, out, err = _cli(world, monkeypatch, capsys,
                        "plugin", "try", name, "--from", "_human")
    monkeypatch.undo()
    monkeypatch.setattr(switch, "run_gate_pytest", _fake_pytest_ok)
    submitted = _cli(world, monkeypatch, capsys,
                     "plugin", "submit", name, "--from", "_human")

    assert (rc, out) == (1, "")
    assert err == submitted[2]
    assert "invalid plugin name" in err
    assert world.rows() == []


def _must_not_run(*a, **kw):
    raise AssertionError("the candidate was read")


def test_a_pair_that_cannot_be_traded_is_refused_before_any_replay(
        world, monkeypatch, real_replay):
    world.candidate(py=scaled_py(), config=TWO_PAIR_CONFIG)
    world.settings.pairs = ["USDJPY"]
    real_replay(monkeypatch, before=_must_not_run)
    with pytest.raises(candidate_try.TryRefused) as raised:
        world.try_()
    assert "EURUSD" in str(raised.value)
    assert "取引できる pair: USDJPY" in str(raised.value)
    assert world.rows() == []
    assert world.leftover_inputs() == []


@pytest.mark.parametrize("how", ["deadline", "interrupt"])
def test_stopping_between_the_inserts_and_the_commit_writes_nothing(
        world, monkeypatch, how):
    world.candidate(py=scaled_py(), config=TWO_PAIR_CONFIG)
    stopped: list = []
    inserted: list = []
    real = backtest_runs.save_human_run

    def stop_after_insert(conn, **kwargs):
        run_id = real(conn, **kwargs)
        inserted.append(run_id)
        stopped.append(True)
        return run_id

    monkeypatch.setattr(backtest_runs, "save_human_run", stop_after_insert)
    overrides = ({"deadline": 1.0, "clock": lambda: 2.0 if stopped else 0.0}
                 if how == "deadline" else {"interrupted": lambda: bool(stopped)})
    with pytest.raises(candidate_try.TryAborted):
        world.try_(**overrides)
    assert len(inserted) == 2
    assert world.rows() == []
    assert not world.conn.in_transaction


# --- 実際の行と入口 ---------------------------------------------------------------

def test_holdout_seen_counts_the_rows_that_bless_writes(world, monkeypatch):
    monkeypatch.setattr(switch, "run_gate_pytest", _fake_pytest_ok)
    directory = world.candidate()
    switch.bless_candidate(
        world.conn, name="cand", human_dir=directory, settings=world.settings,
        now=NOW, decided_by="human_cli")
    assert "holdout_gate" in {r["scope"] for r in world.rows()}
    assert _seen(world) == 1


def test_a_try_row_can_be_rerun_until_the_candidate_is_edited(
        world, monkeypatch, capsys):
    directory = world.candidate()
    world.try_()
    run_id = str(world.rows()[0]["id"])

    rc, out, err = _cli(world, monkeypatch, capsys, "backtest", "rerun", run_id)
    assert rc == 0, err
    assert f"run {run_id} の再実行" in out
    assert not [line for line in out.splitlines() if line.endswith("\t*")]

    (directory / "plugin.py").write_text(strategy_py(note="edited"))
    rc, _out, err = _cli(world, monkeypatch, capsys, "backtest", "rerun", run_id)
    assert rc == 1
    assert "当時の版が残っていません" in err


def test_an_improve_candidate_approval_counts_the_human_try(tmp_path):
    with bw.open_world(tmp_path / "w") as improve:
        human = improve.root / "plugins" / "_human" / "mine"
        human.mkdir(parents=True)
        files = bw.candidate_files(name="mine", py=bw.strategy_py(note="human"))
        for filename, text in zip(("plugin.py", "config.yaml", "test_plugin.py"),
                                  files[1:]):
            (human / filename).write_text(text, encoding="utf-8")
        candidate_try.run_try(
            improve.conn, root=improve.root, name="mine", settings=improve.settings,
            now=bw.NOW, deadline=float("inf"))

        bw.run_manual(improve, bw.candidate_files(name="fresh"))

        payload = json.loads(improve.conn.execute(
            "SELECT payload_json FROM approval_requests WHERE status='pending'"
        ).fetchone()[0])
        assert payload["name"] == "fresh"
        assert payload["excess"]["tried_versions"] == {"USDJPY": 2}
