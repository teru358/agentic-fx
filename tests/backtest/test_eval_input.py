"""評価の入力の固定: 写し・復元・一時 file・保存する入力。"""
from __future__ import annotations

import json
import shutil
import sqlite3
import zlib
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentic_fx.backtest import eval_input, holdout
from agentic_fx.backtest.runner import ReplayAccountError
from agentic_fx.config import ConfigError
from agentic_fx.plugin.sandbox import SandboxError
from agentic_fx.store import history_snapshot, ohlcv
from agentic_fx.store.history_lease import HistoryLeaseBusy
from agentic_fx.store.history_snapshot import HistorySnapshotError

from tests.backtest.factories import DATASET_1M, SETTINGS, WED, _conn, _row_at

NOW = WED + timedelta(days=92)          # in-sample の境界が WED の直後になる


def _seed(conn):
    rows = [_row_at(WED - timedelta(days=3), o=100.0, h=100.5, l=99.5, c=100.2)]
    rows += [_row_at(WED - timedelta(days=2, minutes=-i), o=100.0 + i / 100,
                     h=103.0, l=99.0, c=100.0 + i / 100,
                     spread=None if i % 7 == 0 else 0.01)
             for i in range(240)]
    ohlcv.import_history_bars(conn, rows, source="dukascopy")


def _dump(conn):
    return [tuple(row) for row in conn.execute(
        "SELECT * FROM ohlcv_history ORDER BY symbol, interval, bar_time, source")]


def _capture(conn):
    return eval_input.capture(conn, eval_now=NOW)


def _replace_value(conn, *, close):
    """件数を変えずに 1 本の値を置き換える (置換は修復世代を進める)。"""
    conn.execute("UPDATE ohlcv_history SET close=? WHERE bar_time=?",
                 (close, (WED - timedelta(days=3)).isoformat()))
    conn.execute(
        "INSERT INTO history_revisions (kind, source, interval, symbol, bar_time, "
        "history_epoch, conflict_id, actor, created_at, reason_ref) VALUES "
        "('replace_with_incoming','dukascopy','1m','USDJPY',?,'none',1,'t',?,'r')",
        ((WED - timedelta(days=3)).isoformat(), NOW.isoformat()))
    conn.commit()


def _counts(conn):
    return tuple(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in (
        "history_chunks", "history_snapshots", "history_snapshot_chunks"))


def test_the_copy_keeps_every_value_after_the_live_history_changes(tmp_path):
    conn = _conn(tmp_path)
    _seed(conn)
    before = _dump(conn)
    with _capture(conn) as fixed:
        _replace_value(conn, close=999.0)
        ohlcv.import_history_bars(
            conn, [_row_at(WED, o=1, h=2, l=0.5, c=1.5)], source="dukascopy")
        conn.execute("DELETE FROM ohlcv_history WHERE spread IS NOT NULL AND close<>999.0")
        conn.execute("UPDATE ohlcv_history SET spread=5 WHERE spread IS NULL")
        conn.commit()
        read = fixed.connect()
        assert _dump(read) == before
        with pytest.raises(sqlite3.OperationalError):
            read.execute("DELETE FROM ohlcv_history")
        read.close()


def test_the_same_history_reuses_one_snapshot_and_a_reverted_value_does_not(tmp_path):
    conn = _conn(tmp_path)
    _seed(conn)
    with _capture(conn) as first, _capture(conn) as again:
        assert first.snapshot_id == again.snapshot_id
    chunks = _counts(conn)[0]
    _replace_value(conn, close=555.0)
    _replace_value(conn, close=100.2)
    with _capture(conn) as reverted:
        assert reverted.snapshot_id != first.snapshot_id
        assert reverted.repair_generation != first.repair_generation
    assert _counts(conn)[0] == chunks          # 中身は同じ塊を使う
    assert _counts(conn)[1] == 2


def test_a_write_during_the_copy_is_not_seen(tmp_path, monkeypatch):
    conn = _conn(tmp_path)
    _seed(conn)
    before = _dump(conn)
    real = history_snapshot.history_epoch

    def then_write(reader):
        value = real(reader)          # 読取 transaction はここで固定される
        ohlcv.import_history_bars(
            conn, [_row_at(WED, o=1, h=2, l=0.5, c=1.5)], source="dukascopy")
        return value

    monkeypatch.setattr(history_snapshot, "history_epoch", then_write)
    with _capture(conn) as fixed:
        read = fixed.connect()
        assert _dump(read) == before
        read.close()


def test_a_tampered_chunk_stops_the_evaluation(tmp_path):
    conn = _conn(tmp_path)
    _seed(conn)
    with _capture(conn) as fixed:
        snapshot_id = fixed.snapshot_id
    digest, data = conn.execute(
        "SELECT digest, data FROM history_chunks ORDER BY month LIMIT 1").fetchone()
    # 展開も JSON の解読もできる別の中身
    other = zlib.decompress(data).replace(b"100.2", b"100.3", 1)
    conn.execute("UPDATE history_chunks SET data=? WHERE digest=?",
                 (zlib.compress(other), digest))
    conn.commit()
    with pytest.raises(HistorySnapshotError, match="digest mismatch"):
        eval_input.restore_saved(conn, snapshot_id, data_dir=tmp_path, eval_now=NOW)
    assert not [p for p in (tmp_path / "eval-tmp").iterdir() if p.is_dir()]


def test_a_failed_save_leaves_nothing(tmp_path, monkeypatch):
    conn = _conn(tmp_path)
    _seed(conn)
    conn.execute(
        "CREATE TRIGGER refuse BEFORE INSERT ON history_snapshot_chunks "
        "BEGIN SELECT RAISE(ABORT, 'no'); END")
    conn.commit()
    with pytest.raises(sqlite3.Error):
        _capture(conn)
    assert _counts(conn) == (0, 0, 0)


def test_not_enough_space_stops_before_saving(tmp_path, monkeypatch):
    conn = _conn(tmp_path)
    _seed(conn)
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: SimpleNamespace(free=10))
    with pytest.raises(HistorySnapshotError, match="free space"):
        _capture(conn)
    assert _counts(conn) == (0, 0, 0)


def test_one_evaluation_ending_and_a_sweep_leave_the_other_in_place(tmp_path):
    conn = _conn(tmp_path)
    _seed(conn)
    first, second = _capture(conn), _capture(conn)
    orphan = tmp_path / "eval-tmp" / "dead"
    orphan.mkdir()
    (orphan / "lock").touch()
    held = second.connect()
    first.release()
    assert not first.directory.exists()
    assert eval_input.sweep_orphans(tmp_path) == 1
    assert not orphan.exists() and second.db_path.exists()
    second.release()
    assert second.db_path.exists()           # 接続が閉じるまで消さない
    with pytest.raises(HistorySnapshotError):
        second.connect()
    held.close()
    assert not second.directory.exists()


def test_the_run_row_records_the_snapshot_and_the_inputs(tmp_path):
    conn = _conn(tmp_path)
    _seed(conn)
    rows = []
    with _capture(conn) as fixed:
        read = fixed.connect()
        holdout.run_in_sample(
            SETTINGS, history_conn=read, symbol="USDJPY", dataset=DATASET_1M,
            intent_source=lambda bar: None, eval_timeframe="1h", plugin_ref="p",
            content_hash="h", kind="strategy", now=NOW, record_fn=rows.append)
        read.close()
    assert rows[0]["snapshot_id"] == fixed.snapshot_id
    inputs = json.loads(rows[0]["inputs_json"])
    assert inputs["settings"]["account_currency"] == SETTINGS.account_currency
    assert inputs["eval_now"] == NOW.isoformat()
    assert inputs["source"] == "dukascopy" and inputs["env"]["core_commit"]


def test_the_same_snapshot_replays_to_the_same_metrics_after_the_history_changes(tmp_path):
    conn = _conn(tmp_path)
    _seed(conn)

    closes = []

    def intent(bar):
        closes.append((bar.ts, bar.open, bar.close))
        if bar.ts.hour % 2:
            return None
        return {"action": "open", "pair": "USDJPY", "direction": "long",
                "entry_type": "market", "horizon": "day", "stop_loss": bar.close - 0.5,
                "take_profit": bar.close + 0.3, "confidence": 0.5, "reasoning": "t"}

    def run(read):
        closes.clear()
        metrics = holdout.run_in_sample(
            SETTINGS, history_conn=read, symbol="USDJPY", dataset=DATASET_1M,
            intent_source=intent, eval_timeframe="1h", plugin_ref="p", content_hash="h",
            kind="strategy", now=NOW, record_fn=lambda row: None)
        return metrics, list(closes)

    with _capture(conn) as fixed:
        read = fixed.connect()
        first = run(read)
        assert first[1]
        conn.execute("UPDATE ohlcv_history SET open=open*1.01, high=high*1.02, "
                     "low=low*0.98, close=close*0.99")
        conn.commit()
        assert run(read) == first
        read.close()
        with eval_input.restore_saved(conn, fixed.snapshot_id, data_dir=tmp_path,
                                      eval_now=NOW) as again:
            restored = again.connect()
            assert run(restored) == first
            restored.close()


def test_the_gate_reads_both_sides_from_the_same_fixed_input(tmp_path, monkeypatch):
    """約定側 (history_conn) と提案側 (adapter の conn) が同じ固定した接続で、走っている
    間の履歴の変更は見えない。"""
    from agentic_fx.plugin import strategy_adapter, strategy_gate
    from agentic_fx.plugin.resolve import ResolvedIndicatorSet

    conn = _conn(tmp_path)
    _seed(conn)
    before = _dump(conn)
    proposal_side, fill_side = [], []

    def build(meta, *, conn, **_kw):
        proposal_side.append(conn)
        return SimpleNamespace(close=lambda: None, cpu_sec=0.0)

    def replay(settings, *, history_conn, **_kw):
        fill_side.append(history_conn)
        assert eval_input.eval_input_of(history_conn) is not None
        live.execute("DELETE FROM ohlcv_history")
        live.commit()
        assert _dump(history_conn) == before
        return {"trades": 40, "pf": 1.5, "avg_r": 0.2, "max_drawdown": 0.0,
                "evaluable": True}

    live = conn
    monkeypatch.setattr(strategy_adapter, "build_intent_source", build)
    meta = SimpleNamespace(name="myst", pairs=("USDJPY",), timeframe="1h",
                           content_hash="h", directions=("long",))
    strategy_gate.evaluate_strategy_adoption_gate(
        conn, meta=meta, settings=SETTINGS, now=NOW,
        resolved=ResolvedIndicatorSet.empty(tmp_path), record_fn=lambda row: None,
        run_in_sample_fn=replay, run_holdout_gate_fn=replay,
        history_health_fn=lambda *a, **k: SimpleNamespace(
            ready=False, verdict="history_stale", eval_now=NOW))
    assert proposal_side and fill_side
    for reader, filler in zip(proposal_side, fill_side):
        assert reader is filler
    assert not [p for p in (tmp_path / "eval-tmp").iterdir() if p.is_dir()]


def test_an_old_database_gains_the_tables_and_columns(tmp_path):
    from agentic_fx.store.db import connect, init_db

    conn = _conn(tmp_path)
    for table in ("backtest_runs", "review_weeks"):
        for column in ("snapshot_id", "inputs_json"):
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    for table in ("history_snapshot_chunks", "history_snapshots", "history_chunks"):
        conn.execute(f"DROP TABLE {table}")
    conn.commit()
    conn.close()
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    for table in ("backtest_runs", "review_weeks"):
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        assert {"snapshot_id", "inputs_json"} <= columns
    with _capture(conn) as fixed:
        assert fixed.snapshot_id == 1


def test_a_human_backtest_is_saved_with_its_input(tmp_path, capsys):
    from types import SimpleNamespace

    from agentic_fx.backtest import cli

    conn = _conn(tmp_path)
    _seed(conn)
    proposals = tmp_path / "p.json"
    proposals.write_text("")
    args = SimpleNamespace(
        proposal_file=str(proposals), symbol="USDJPY", source="dukascopy",
        base_interval="1m", timeframe="1h", from_=WED - timedelta(days=2),
        to=WED - timedelta(days=2, hours=-3))
    assert cli._backtest_run_proposal(conn, SETTINGS, args) == 0
    row = conn.execute("SELECT snapshot_id, inputs_json FROM backtest_runs").fetchone()
    assert row["snapshot_id"] == 1 and json.loads(row["inputs_json"])["symbol"] == "USDJPY"
    assert not [p for p in (tmp_path / "eval-tmp").iterdir() if p.is_dir()]


def _open_line(ts):
    return json.dumps({
        "ts": ts.isoformat(), "action": "open", "pair": "USDJPY", "direction": "long",
        "entry_type": "market", "horizon": "day", "stop_loss": 100.0,
        "take_profit": 108.0, "reasoning": "t"}) + "\n"


def _rerun_env(tmp_path, monkeypatch, lines=""):
    """提案ファイルの run を 1 本保存した root。"""
    from types import SimpleNamespace

    from agentic_fx.backtest import cli, rerun
    from agentic_fx.store.db import connect, init_db

    (tmp_path / "data").mkdir()
    conn = connect(tmp_path / "data" / "agentic.db")
    init_db(conn)
    _seed(conn)
    proposals = tmp_path / "p.json"
    proposals.write_text(lines)
    args = SimpleNamespace(
        proposal_file=str(proposals), symbol="USDJPY", source="dukascopy",
        base_interval="1m", timeframe="1h", from_=WED - timedelta(days=2),
        to=WED - timedelta(days=2, hours=-5))
    assert cli._backtest_run_proposal(conn, SETTINGS, args) == 0
    monkeypatch.setattr(rerun, "load_settings", lambda _path: SETTINGS)
    return conn, rerun, proposals


def test_rerun_uses_the_saved_history_and_writes_nothing(tmp_path, monkeypatch, capsys):
    conn, rerun, _proposals = _rerun_env(
        tmp_path, monkeypatch, _open_line(WED - timedelta(days=2, minutes=-61)))
    saved = json.loads(conn.execute("SELECT metrics_json FROM backtest_runs").fetchone()[0])
    assert saved["trades"] > 0, saved
    conn.execute("DELETE FROM ohlcv_history")
    conn.commit()
    counts = _counts(conn)
    assert rerun.run_command(tmp_path, 1) == 0
    out = capsys.readouterr().out
    assert "項目\t前\t今回" in out and "\t*" not in out
    assert _counts(conn) == counts
    assert conn.execute("SELECT COUNT(*) FROM backtest_runs").fetchone()[0] == 1
    assert not [p for p in (tmp_path / "data" / "eval-tmp").iterdir() if p.is_dir()]


def test_rerun_refuses_with_a_reason(tmp_path, monkeypatch, capsys):
    conn, rerun, proposals = _rerun_env(tmp_path, monkeypatch)
    proposals.write_text("\n")
    assert rerun.run_command(tmp_path, 1) == 1
    assert "提案ファイル" in capsys.readouterr().err
    conn.execute("UPDATE backtest_runs SET inputs_json=NULL")
    conn.commit()
    assert rerun.run_command(tmp_path, 1) == 1
    assert "入力の記録なし" in capsys.readouterr().err
    assert rerun.run_command(tmp_path, 99) == 1


def test_rerun_says_so_when_the_same_input_gives_two_results(tmp_path, monkeypatch, capsys):
    _conn_, rerun, _proposals = _rerun_env(tmp_path, monkeypatch)
    answers = iter([{"trades": 1}, {"trades": 2}])
    monkeypatch.setattr(rerun, "_replay", lambda *_a: next(answers))
    assert rerun.run_command(tmp_path, 1) == 1
    assert "入力だけでは決まらない plugin" in capsys.readouterr().out


def test_rerun_finds_the_candidate_and_replays_it_in_the_sandbox(
        tmp_path, monkeypatch, capsys):
    """候補の版を content hash で探し、記録した入力で同じ成績になる。"""
    from agentic_fx.backtest import cli
    from agentic_fx.plugin import loader

    conn, rerun, _proposals = _rerun_env(tmp_path, monkeypatch)
    plugin = tmp_path / "plugins" / "rr"
    plugin.mkdir(parents=True)
    (plugin / "plugin.py").write_text(
        "def evaluate(df, indicators, signals, params):\n"
        "    return {'action': 'hold', 'rationale': 'x'}\n")
    (plugin / "config.yaml").write_text(
        "kind: strategy\nparams: {}\ntimeframe: 1h\npairs: [USDJPY]\nmax_bars: 50\n"
        "directions: [long]\nexit_mode: levels\n")
    (plugin / "test_plugin.py").write_text("def test_x():\n    pass\n")
    meta, reason = loader.discover_one_with_reason(plugin, "rr")
    assert meta is not None, reason
    from types import SimpleNamespace
    args = SimpleNamespace(
        plugin="rr", symbol="USDJPY", source="dukascopy", base_interval="1m",
        timeframe=None, from_=WED - timedelta(days=2),
        to=WED - timedelta(days=2, hours=-3))
    assert cli._backtest_run_plugin(conn, SETTINGS, args, tmp_path) == 0
    capsys.readouterr()
    assert rerun.run_command(tmp_path, 2) == 0
    assert "\t*" not in capsys.readouterr().out
    (plugin / "plugin.py").write_text("def evaluate(df, indicators, signals, params):\n    pass\n")
    assert rerun.run_command(tmp_path, 2) == 1
    assert "当時の版が残っていません" in capsys.readouterr().err


def test_every_row_the_gate_records_carries_the_input(tmp_path, monkeypatch):
    """候補・保留・戦略なしの基準のどの行にも写しの id と入力が付く。"""
    from agentic_fx.plugin import strategy_adapter, strategy_gate
    from agentic_fx.plugin.resolve import ResolvedIndicatorSet

    conn = _conn(tmp_path)
    _seed(conn)
    monkeypatch.setattr(
        strategy_adapter, "build_intent_source",
        lambda meta, **_kw: SimpleNamespace(
            __call__=None, close=lambda: None, cpu_sec=0.0))
    monkeypatch.setattr(holdout, "run_replay", lambda *a, **k: SimpleNamespace(stale_skips=0))
    monkeypatch.setattr(holdout, "compute_metrics", lambda _r: {
        "trades": 40, "pf": 1.5, "avg_r": 0.2, "max_drawdown": 0.0, "evaluable": True})
    meta = SimpleNamespace(name="myst", pairs=("USDJPY",), timeframe="1h",
                           content_hash="h", directions=("long",))
    rows = []
    strategy_gate.evaluate_strategy_adoption_gate(
        conn, meta=meta, settings=SETTINGS, now=NOW,
        resolved=ResolvedIndicatorSet.empty(tmp_path), record_fn=rows.append)
    assert {row.get("variant") for row in rows} >= {None, "no_strategy"}
    assert all(row["snapshot_id"] == 1 and row["inputs_json"] for row in rows)


def test_every_evaluation_of_one_input_uses_the_boundary_fixed_at_the_copy(tmp_path):
    """取込みが半日遅れた銘柄があると、速い銘柄だけの候補の最後の検査も同じ終端になる。"""
    from agentic_fx.plugin import strategy_gate
    from agentic_fx.plugin.resolve import ResolvedIndicatorSet

    conn = _conn(tmp_path)
    late = NOW - timedelta(hours=12)
    ohlcv.import_history_bars(conn, [
        _row_at(NOW - timedelta(minutes=5), o=100, h=101, l=99, c=100),
        _row_at(late, o=1.1, h=1.2, l=1.0, c=1.1, symbol="EURUSD")], source="dukascopy")
    settings = SETTINGS.model_copy(update={"pairs": ["USDJPY", "EURUSD"]})
    seen = []

    def replay(*_a, now, **_kw):
        seen.append(now)
        return {"trades": 3, "pf": 1.0, "avg_r": 0.0, "max_drawdown": 0.0,
                "evaluable": False}

    meta = SimpleNamespace(name="myst", pairs=("USDJPY",), timeframe="1h",
                           content_hash="h", directions=("long",))
    with eval_input.capture(conn, eval_now=NOW, settings=settings) as fixed:
        assert fixed.check_now == NOW
        assert fixed.eval_now < NOW - timedelta(hours=11)
        read = fixed.connect()
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("agentic_fx.plugin.strategy_adapter.build_intent_source",
                          lambda meta, **_k: SimpleNamespace(close=lambda: None, cpu_sec=0.0))
            strategy_gate.evaluate_strategy_adoption_gate(
                conn, meta=meta, settings=settings, now=NOW, history_conn=read,
                resolved=ResolvedIndicatorSet.empty(tmp_path), run_in_sample_fn=replay,
                record_fn=lambda row: None)
        read.close()
        assert seen == [fixed.eval_now]


def test_a_list_that_cannot_be_copied_fails_the_copy(tmp_path):
    conn = _conn(tmp_path)
    _seed(conn)
    broken = tmp_path / "list.yaml"
    broken.mkdir()                                # 写せない
    with pytest.raises(HistorySnapshotError):
        eval_input.capture(conn, eval_now=NOW, no_bars_path=broken)
    assert not [p for p in (tmp_path / "eval-tmp").iterdir() if p.is_dir()]


@pytest.mark.parametrize("retention", [None, {"yfinance": {"1m": "2d", "1h": "30d"}}])
def test_the_recorded_settings_can_be_loaded_again(tmp_path, monkeypatch, retention):
    from agentic_fx.backtest import rerun
    from agentic_fx.config import load_settings

    values = load_settings(
        Path(__file__).resolve().parents[2] / "config" / "settings.yaml.example").model_dump()
    if retention is not None:
        del values["datafeed"]["cache_retention_days"]
        values["datafeed"]["retention"] = retention
    settings = type(SETTINGS).model_validate(values)
    recorded = json.loads(eval_input.canonical_json(eval_input.settings_inputs(settings)))
    monkeypatch.setattr(rerun, "load_settings", lambda _p: settings)
    again = rerun._recorded_settings(tmp_path, recorded)
    assert again.datafeed == settings.datafeed and again.risk == settings.risk


@pytest.mark.parametrize("error,shown", [
    (ConfigError("secret-value"), "config/settings.yaml を読めません"),
    (SandboxError("secret-value", code="timeout"), "code=timeout"),
    (ReplayAccountError("secret-value"), "口座状態"),
])
def test_rerun_reports_a_fixed_text(tmp_path, monkeypatch, capsys, error, shown):
    from agentic_fx.backtest import rerun

    def fail(*_a):
        raise error

    monkeypatch.setattr(rerun, "_rerun", fail)
    assert rerun.run_command(tmp_path, 1) == 1
    err = capsys.readouterr().err
    assert shown in err and "secret-value" not in err


def test_rerun_reads_the_env_file(tmp_path, monkeypatch):
    import argparse

    from agentic_fx.backtest import cli

    calls = []
    monkeypatch.setattr(cli, "load_env_file", lambda path: calls.append(path))
    monkeypatch.setattr(cli.backtest_rerun, "run_command", lambda root, run_id: len(calls))
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "settings.yaml").write_text("schema_version: 10\n")
    args = argparse.Namespace(command="backtest", backtest_command="rerun", run_id=1)
    monkeypatch.setattr(
        "agentic_fx.setup.settings_migrate.classify_schema_version", lambda _s: ("ok", None))
    assert cli.dispatch(args, tmp_path) == 1 and calls == [tmp_path / ".env"]


@pytest.mark.parametrize("error", [HistorySnapshotError("x"), HistoryLeaseBusy("x")])
def test_backtest_run_reports_a_copy_failure_without_a_traceback(
        tmp_path, monkeypatch, capsys, error):
    from agentic_fx.backtest import cli

    def fail(*_a, **_k):
        raise error

    monkeypatch.setattr(cli, "_backtest_run_proposal", fail)
    assert cli._backtest_run(None, SETTINGS, SimpleNamespace(plugin=None), tmp_path) == 1
    assert capsys.readouterr().err.startswith("エラー: ")
