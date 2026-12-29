"""tests/backtest/test_cli.py — 人間 CLI (history / backtest / analyze) の
配線テスト (プラン 6 Task 11)。

importer/runner/metrics/analysis 自体は Task 4-10 で既にテスト済みなので、
ここでは CLI (argparse 配線・DB 解決・scope 記録) だけを検証する。
``tests/test_entry.py`` は実リポジトリに存在しないため、entry.py 側の新規
テストもここに置く (task-11-brief.md 上書き節 A)。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import agentic_fx.backtest.cli as cli
from agentic_fx.backtest import runner as runner_module
from agentic_fx.backtest.dataset import HistoryDataset
from agentic_fx.store.history_import import ConflictLine, SeriesOutcome
from agentic_fx.backtest.runner import BacktestResult
from tests.backtest.factories import DATASET_1M
from tests.fixtures.fs_tree import tree_snapshot
from agentic_fx.entry import main
from agentic_fx.store import backtest_runs as backtest_runs_real
from agentic_fx.store.db import connect, init_db
from agentic_fx.store.state import StateStore
from tests.fixtures.bless_terminal import bless_terminal  # noqa: F401

pytestmark = pytest.mark.usefixtures("bless_terminal")

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _install_settings(root: Path) -> None:
    """load_settings が読める config/settings.yaml を tmp root に置く。"""
    (root / "config").mkdir(parents=True, exist_ok=True)
    shutil.copy(_REPO_ROOT / "config" / "settings.yaml.example",
               root / "config" / "settings.yaml")


@pytest.mark.parametrize(("command", "version", "code", "hint"), [
    ("backtest", 6, "settings_schema_old", "afx init"),
    ("history", 6, "settings_schema_old", "afx init"),
    ("news", 6, "settings_schema_old", "afx init"),
    ("plugin", 6, "settings_schema_old", "afx init"),
    ("analyze", 6, "settings_schema_old", "afx init"),
    ("plugin", "newer", "settings_schema_new", "afx を更新"),
    ("analyze", "newer", "settings_schema_new", "afx を更新"),
    ("backtest", "newer", "settings_schema_new", "afx を更新"),
    ("history", "newer", "settings_schema_new", "afx を更新"),
    ("news", "newer", "settings_schema_new", "afx を更新"),
])
def test_local_cli_schema_mismatch_guidance_precedes_command_work(
        tmp_path, capsys, command, version, code, hint):
    import argparse
    from agentic_fx.setup.settings_migrate import CURRENT_SCHEMA_VERSION

    if version == "newer":
        version = CURRENT_SCHEMA_VERSION + 1
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "settings.yaml").write_text(
        f"schema_version: {version}\n", encoding="utf-8")
    args = argparse.Namespace(command=command, plugin_command="deploy")

    assert cli.dispatch(args, tmp_path) == 1
    captured = capsys.readouterr()
    assert captured.err.startswith(f"afx: {code}:")
    assert hint in captured.err


@pytest.mark.parametrize("plugin_command", ["list", "versions"])
def test_plugin_read_only_views_skip_the_settings_version_gate(tmp_path, monkeypatch, plugin_command):
    import argparse

    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "settings.yaml").write_text("schema_version: 6\n", encoding="utf-8")
    monkeypatch.setattr(cli, "ensure_initialized", lambda _root: None)
    monkeypatch.setattr(cli.plugin_deploy_cli, "plugin_list", lambda *a, **k: 0)
    monkeypatch.setattr(cli.plugin_deploy_cli, "plugin_versions", lambda *a, **k: 0)
    monkeypatch.setattr(cli, "load_settings", lambda _p: None)
    args = argparse.Namespace(command="plugin", plugin_command=plugin_command, kind=None, unused=False)

    assert cli.dispatch(args, tmp_path) == 0


@pytest.mark.parametrize("command", ["backtest", "history", "news", "plugin"])
def test_local_cli_non_utf8_settings_is_reported_without_a_traceback(tmp_path, monkeypatch, command):
    import argparse

    monkeypatch.setattr(cli, "ensure_initialized", lambda _root: None)

    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "settings.yaml").write_bytes(b"display_timezone: \xff\xfe\n")
    args = argparse.Namespace(command=command, plugin_command="versions", kind=None, unused=False)

    try:
        rc = cli.dispatch(args, tmp_path)
    except UnicodeError:  # pragma: no cover - the failure being pinned
        pytest.fail("UnicodeError escaped the local CLI")
    assert rc != 0


_OPEN_MARKET_LINE = (
    '{{"ts": "{ts}", "action": "open", "pair": "USDJPY", "direction": "long", '
    '"entry_type": "market", "horizon": "day", "stop_loss": 148.30, '
    '"take_profit": 149.00, "reasoning": "{reasoning}"}}\n')


def test_repair_dry_run_keeps_database_file_unchanged(tmp_path, monkeypatch):
    import argparse
    root = tmp_path
    (root / "data").mkdir()
    _install_settings(root)
    db_path = root / "data" / "agentic.db"
    conn = connect(db_path)
    init_db(conn)
    conn.close()
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    monkeypatch.setattr(cli, "ensure_initialized", lambda _root: None)
    monkeypatch.setattr(cli, "connect", lambda *_a, **_k: pytest.fail("writable connection opened"))
    monkeypatch.setattr(cli, "init_db", lambda *_a, **_k: pytest.fail("database initialized"))
    args = argparse.Namespace(command="history", history_command="repair-time", apply=False,
                              out=root / "plan.json", plan=None, confirm=None,
                              indicator_pending="keep")
    assert cli.dispatch(args, root) == 3
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before


def test_repair_apply_opens_writable_connection_after_instance_lock(tmp_path, monkeypatch):
    import argparse
    from agentic_fx.backtest import time_repair
    root = tmp_path
    (root / "data").mkdir()
    db_path = root / "data" / "agentic.db"
    conn = connect(db_path)
    init_db(conn)
    conn.close()
    plan_path = root / "plan.json"
    plan_path.write_text(json.dumps({"plan_hash": "p", "bridge_check": {"windows": [{}] * 24}}))
    events = []
    class Lock:
        def close(self):
            events.append("close")
    from agentic_fx.store import instance_lock
    monkeypatch.setattr(instance_lock, "acquire_instance_lock",
                        lambda _path: (events.append("lock") or Lock()))
    real_connect = cli.connect_existing_rw
    def open_db(path):
        events.append("connect")
        return real_connect(path)
    monkeypatch.setattr(cli, "connect_existing_rw", open_db)
    monkeypatch.setattr(time_repair, "apply_plan", lambda conn, *a, **kw:
                        events.append("apply"))
    args = argparse.Namespace(apply=True, out=None, plan=plan_path, confirm="p")
    assert cli._history_repair_time(None, args, root, None) == 0
    assert events == ["lock", "connect", "apply", "close"]


def test_cli_plugin_list_skips_initialization_and_does_not_create_a_tree(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    def refuse(_root):
        raise AssertionError("plugin list must not initialize")

    monkeypatch.setattr(cli, "ensure_initialized", refuse)
    assert main(["plugin", "list"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "source live: missing", "source pending: missing", "source journal: missing",
        "NAME  KIND  LIVE  PENDING  OPEN_OP  ISSUES"]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("damage", ["bad_bytes", "unreadable"])
def test_cli_plugin_list_still_runs_when_the_settings_file_cannot_be_read(
        tmp_path, monkeypatch, capsys, damage):
    monkeypatch.chdir(tmp_path)
    settings = tmp_path / "config" / "settings.yaml"
    settings.parent.mkdir()
    if damage == "bad_bytes":
        settings.write_bytes(b"\xff\xfe\x00bad: [")
    else:
        settings.write_text("x: 1\n")

        def refuse(path):
            raise PermissionError(13, "denied")

        monkeypatch.setattr(cli, "load_settings", refuse)
    assert main(["plugin", "list"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == "source live: missing"


def test_cli_reports_a_broken_settings_file_as_one_config_error_line(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    settings = tmp_path / "config" / "settings.yaml"
    settings.parent.mkdir()
    settings.write_text("display_timezone: [\n", encoding="utf-8")
    monkeypatch.setattr(cli, "ensure_initialized", lambda _root: None)

    rc = main(["backtest", "run", "--symbol", "USDJPY", "--source", "dukascopy",
               "--from", "2026-01-01", "--to", "2026-01-02", "--proposal-file", "p.jsonl"])

    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert len(captured.err.splitlines()) == 1
    assert "code=config_error" in captured.err
    assert "Traceback" not in captured.err
    assert not (tmp_path / "data").exists()


# ---- history import ---------------------------------------------------


def test_cli_history_import_rejects_invalid_from_date_before_importer(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.import_mt5") as importer:
        with pytest.raises(SystemExit) as exc_info:
            main(["history", "import", "--source", "mt5",
                  "--symbol", "USDJPY", "--from", "2026-13-45",
                  "--to", "2026-07-02"])

    assert exc_info.value.code == 2
    importer.assert_not_called()
    assert "2026-13-45" in capsys.readouterr().err


def test_cli_history_import_calls_importer(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.import_dukascopy") as imp:
        imp.return_value = _series(inserted=10)
        rc = main(["history", "import", "--source", "dukascopy",
                   "--symbol", "USDJPY",
                   "--from", "2026-07-01", "--to", "2026-07-02"])
    assert rc == 0
    args, kwargs = imp.call_args
    assert args[1] == "USDJPY"  # (conn, symbol, start, end)
    assert args[2].isoformat().startswith("2026-07-01")
    assert args[2].tzinfo is timezone.utc


def test_cli_history_import_without_source_rejects_unconfigured_history(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.import_dukascopy") as duka, \
         patch("agentic_fx.backtest.cli.import_mt5") as mt5:
        rc = main(["history", "import", "--symbol", "USDJPY",
                   "--from", "2026-07-01", "--to", "2026-07-02"])

    assert rc == 1
    assert capsys.readouterr().err == (
        "履歴源が設定されていません。--source を指定するか "
        "settings.yaml の backtest.eval_source を設定してください\n")
    duka.assert_not_called()
    mt5.assert_not_called()


def test_cli_history_import_does_not_offer_none_as_source(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)

    with pytest.raises(SystemExit) as exc_info:
        main(["history", "import", "--source", "none", "--symbol", "USDJPY",
              "--from", "2026-07-01", "--to", "2026-07-02"])

    assert exc_info.value.code == 2


def test_cli_history_import_mt5_dispatches_to_import_mt5(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.import_dukascopy") as duka, \
         patch("agentic_fx.backtest.cli.import_mt5") as mt5imp:
        mt5imp.return_value = _series(inserted=1)
        # settings.yaml.example の datafeed.mt5.bridge_url は設定済み
        rc = main(["history", "import", "--source", "mt5",
                   "--symbol", "USDJPY",
                   "--from", "2026-07-01", "--to", "2026-07-02"])
    assert rc == 0
    duka.assert_not_called()
    assert mt5imp.called
    _, kwargs = mt5imp.call_args
    assert kwargs["base_url"] == "http://localhost:8812"
    assert kwargs["interval"] == "1m"


def test_cli_history_import_mt5_passes_explicit_interval(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.import_mt5") as mt5imp:
        mt5imp.return_value = _series(inserted=1)
        rc = main(["history", "import", "--source", "mt5",
                   "--symbol", "USDJPY", "--interval", "5m",
                   "--from", "2026-07-01", "--to", "2026-07-02"])
    assert rc == 0
    assert mt5imp.call_args.kwargs["interval"] == "5m"


def test_cli_history_import_rejects_dukascopy_non_1m_before_importer(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.import_dukascopy") as imp:
        rc = main(["history", "import", "--source", "dukascopy",
                   "--symbol", "USDJPY", "--interval", "5m",
                   "--from", "2026-07-01", "--to", "2026-07-02"])
    assert rc == 2
    imp.assert_not_called()
    assert "dukascopy" in capsys.readouterr().err


@pytest.mark.parametrize("start,end", [
    ("2026-07-01", "2026-07-01"),
    ("2026-07-02", "2026-07-01"),
    ("2026-07-01T00:01:00", "2026-07-01T00:06:00"),
], ids=["equal-W1a", "reversed-W1a", "misaligned-W1b"])
def test_cli_history_import_rejects_invalid_window_before_importer(
        tmp_path, monkeypatch, capsys, start, end):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.import_mt5") as imp:
        rc = main(["history", "import", "--source", "mt5",
                   "--symbol", "USDJPY", "--interval", "5m",
                   "--from", start, "--to", end])
    assert rc == 2
    imp.assert_not_called()
    assert capsys.readouterr().err


def test_cli_history_import_rejects_far_future_microsecond_misalignment(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.import_mt5") as imp:
        rc = main(["history", "import", "--source", "mt5",
                   "--symbol", "USDJPY", "--interval", "1m",
                   "--from", "9999-01-01T00:00:00.000001",
                   "--to", "9999-01-02T00:00:00"])
    assert rc == 2
    imp.assert_not_called()
    assert "格子" in capsys.readouterr().err


def _series(status="ok", **kw):
    return SeriesOutcome("mt5", "5m", "USDJPY", status, "2026-07-01T00:00:00+00:00",
                         "2026-07-02T00:00:00+00:00", "2026-07-02T00:00:00+00:00", "op", **kw)


def _conflict_line(known=False):
    return ConflictLine(1, "open", known, "2026-07-01T00:00:00+00:00", "none",
                        (148.0, 148.2, 147.9, 148.1, 10.0, None),
                        (149.0, 149.2, 148.9, 149.1, 20.0, None))


def _run_import(tmp_path, monkeypatch, outcome, *, source="mt5", target="import_mt5"):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch(f"agentic_fx.backtest.cli.{target}", return_value=outcome):
        return main(["history", "import", "--source", source, "--symbol", "USDJPY",
                     "--from", "2026-07-01", "--to", "2026-07-02"])


def test_cli_history_import_conflict_prints_details_and_returns_3(
        tmp_path, monkeypatch, capsys):
    outcome = _series("completed_with_conflicts", inserted=7, unchanged=8,
                      conflicted_new=1, conflict_lines=(_conflict_line(),))
    assert _run_import(tmp_path, monkeypatch, outcome) == 3
    captured = capsys.readouterr()
    assert ("conflict id=1 state=open new source=mt5 symbol=USDJPY interval=5m "
            "bar_time=2026-07-01T00:00:00+00:00 epoch=none") in captured.err
    assert "existing=(148.0, 148.2, 147.9, 148.1, 10.0, None)" in captured.err
    assert "incoming=(149.0, 149.2, 148.9, 149.1, 20.0, None)" in captured.err
    assert "result=completed_with_conflicts rc=3" in captured.out
    assert "inserted=7 unchanged=8 conflicted=1" in captured.out


def test_cli_history_import_dukascopy_conflict_now_returns_3(tmp_path, monkeypatch, capsys):
    outcome = _series("completed_with_conflicts", conflicted_new=1,
                      conflict_lines=(_conflict_line(),))
    rc = _run_import(tmp_path, monkeypatch, outcome, source="dukascopy",
                     target="import_dukascopy")
    assert rc == 3


def test_cli_history_import_circuit_open_returns_4_and_says_nothing_was_persisted(
        tmp_path, monkeypatch, capsys):
    outcome = _series("conflict_circuit_open", conflicted_new=30, n_overlap=30, n_test=30,
                      conflict_lines=(_conflict_line(),) * 30)
    assert _run_import(tmp_path, monkeypatch, outcome) == 4
    err = capsys.readouterr().err
    assert "persisted=false" in err and "omitted=25" in err


@pytest.mark.parametrize("failure,fragment", [
    ("time_rule_mismatch", "time_rule_mismatch"),
    ("time_rule_unverified", "time_rule_unverified"),
])
def test_cli_history_import_time_rule_failures_return_1(
        tmp_path, monkeypatch, capsys, failure, fragment):
    outcome = _series("failed", failure=failure)
    assert _run_import(tmp_path, monkeypatch, outcome) == 1
    assert fragment in capsys.readouterr().err


def test_cli_history_import_partial_failure_returns_1_and_names_the_rerun(
        tmp_path, monkeypatch, capsys):
    outcome = _series("partial", inserted=3, failure="database_busy", error_type=None,
                      last_committed_bar_time="2026-07-01T00:10:00+00:00",
                      resume_from="2026-07-01T00:15:00+00:00")
    assert _run_import(tmp_path, monkeypatch, outcome) == 1
    err = capsys.readouterr().err
    assert "reason=database_busy" in err and "remaining=[2026-07-01T00:15:00+00:00," in err
    assert "再実行" in err


def test_cli_history_import_mt5_requires_bridge_url(tmp_path, monkeypatch):
    """bridge_url 未設定は fail closed (rc=1) — 上書き節 D。"""
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    # settings.yaml の mt5.bridge_url を None にする
    text = (tmp_path / "config" / "settings.yaml").read_text(encoding="utf-8")
    text = text.replace(
        'mt5:        {enabled: false, bridge_url: "http://localhost:8812"}',
        'mt5:        {enabled: false, bridge_url: null}')
    (tmp_path / "config" / "settings.yaml").write_text(text, encoding="utf-8")
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.import_mt5") as mt5imp:
        rc = main(["history", "import", "--source", "mt5",
                   "--symbol", "USDJPY",
                   "--from", "2026-07-01", "--to", "2026-07-02"])
    assert rc == 1
    mt5imp.assert_not_called()


# ---- history compare / coverage ----------------------------------------


def test_cli_history_compare_prints_result(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.compare_sources") as cmp:
        cmp.return_value = {"count": 0, "mean": None, "std": None,
                            "max_abs": None}
        rc = main(["history", "compare", "--symbol", "USDJPY",
                   "--interval", "1m"])
    assert rc == 2
    assert cmp.called
    _, kwargs = cmp.call_args
    assert kwargs["base_interval"] == "1m"
    captured = capsys.readouterr()
    out = captured.out
    assert "None" in out
    assert "warning" in captured.err.lower() or "警告" in captured.err


def test_cli_history_compare_passes_required_interval_and_nonempty_returns_zero(
        tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.compare_sources") as cmp:
        cmp.return_value = {"count": 2, "mean": 0.0, "std": 0.0,
                            "max_abs": 0.0}
        rc = main(["history", "compare", "--symbol", "USDJPY",
                   "--interval", "15m"])
    assert rc == 0
    assert cmp.call_args.kwargs["base_interval"] == "15m"


def test_cli_history_compare_requires_interval(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with pytest.raises(SystemExit) as raised:
        main(["history", "compare", "--symbol", "USDJPY"])
    assert raised.value.code == 2


def test_cli_history_coverage_calls_report(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.coverage_report") as cov:
        cov.return_value = {"bars": 1, "expected_open_bars": 1,
                            "gap_pct": 0.0}
        rc = main(["history", "coverage", "--symbol", "EURUSD",
                   "--timeframe", "1h", "--source", "dukascopy",
                   "--from", "2026-07-01", "--to", "2026-07-02"])
    assert rc == 0
    _, kwargs = cov.call_args
    assert kwargs["timeframe"] == "1h"
    assert kwargs["dataset"].source == "dukascopy"
    assert kwargs["dataset"].base_interval == "1m"
    assert kwargs["start"].isoformat().startswith("2026-07-01")
    assert kwargs["end"].isoformat().startswith("2026-07-02")


# ---- backtest run (mock 版 — brief 上書き節 F の読み替え) -----------------


def test_cli_backtest_run_records_human_custom_scope(tmp_path, monkeypatch):
    """Fix Round 1 F2 (sonnet I-2 — 自己変異 M-B SURVIVED の是正):
    `source`/`settings_hash`/`initial_balance` を直接検証する。
    `settings_hash` は実 `settings_snapshot_hash` に委譲する
    (`backtest_runs` を丸ごと mock しても、実装が使う計算式そのものと
    突き合わせるため — 単なる値の素通りでは検出できない)。
    """
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    proposals = tmp_path / "p.jsonl"
    proposals.write_text("", encoding="utf-8")  # 提案なし = 取引 0 で完走
    # F4 (最終レビュー opus I-4) の空履歴 fail closed ガードを通すため、
    # 対象 source/期間に 1m 履歴を最低 1 行 seed する (このテストの主眼は
    # run_replay を mock した配線検証であり、ガード自体は
    # test_cli_backtest_run_rejects_empty_history が別途検証する)。
    from agentic_fx.store import ohlcv as ohlcv_store
    seed_conn = connect(tmp_path / "data" / "agentic.db")
    init_db(seed_conn)
    ohlcv_store.import_history_bars(
        seed_conn, [("USDJPY", "1m", "2026-07-01T00:00:00+00:00",
                    148.0, 148.2, 147.9, 148.1, 10.0, 0.01)],
        source="dukascopy")
    seed_conn.close()
    fake_result = BacktestResult(
        orders=[], equity_curve=[("2026-07-01T00:00:00+00:00", 1_000_000.0)],
        start=datetime(2026, 7, 1, tzinfo=timezone.utc),
        end=datetime(2026, 7, 2, tzinfo=timezone.utc),
        source="dukascopy", fallback_spread_used=False, account_currency="JPY")
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.run_replay") as rr, \
         patch("agentic_fx.backtest.cli.backtest_runs") as br:
        rr.return_value = fake_result
        br.save_human_run.return_value = 1
        br.settings_snapshot_hash.side_effect = \
            backtest_runs_real.settings_snapshot_hash
        br.core_commit.return_value = "deadbeef"
        rc = main(["backtest", "run", "--symbol", "USDJPY",
                   "--source", "dukascopy",
                   "--from", "2026-07-01", "--to", "2026-07-02",
                   "--proposal-file", str(proposals)])
    assert rc == 0
    assert br.save_human_run.called  # scope/issued_by は save_human_run 内部で固定
    _, kwargs = br.save_human_run.call_args
    assert kwargs["pair"] == "USDJPY"
    assert kwargs["period"] == (
        datetime(2026, 7, 1, tzinfo=timezone.utc),
        datetime(2026, 7, 2, tzinfo=timezone.utc))
    assert kwargs["kind"] == "proposals"
    assert kwargs["timeframe"] == "1h"
    assert kwargs["source"] == "dukascopy"
    from agentic_fx.config import load_settings
    settings = load_settings(tmp_path / "config" / "settings.yaml")
    assert kwargs["settings_hash"] == \
        backtest_runs_real.settings_snapshot_hash(settings)
    assert kwargs["initial_balance"] == settings.backtest.initial_balance


def test_cli_backtest_run_passes_base_interval_arg_to_save_human_run(
        tmp_path, monkeypatch):
    """段階 2 レビュー是正 c4b-2: `backtest run` (`_backtest_run_proposal`)
    の `save_human_run` へ渡す `base_interval` が `--base-interval` (既定
    "1m" とは異なる "5m") を正しく反映することをピンする — 既定値のみの
    既存テストでは "1m" 固定への退行を検出できない。
    """
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    proposals = tmp_path / "p.jsonl"
    proposals.write_text("", encoding="utf-8")
    from agentic_fx.store import ohlcv as ohlcv_store
    seed_conn = connect(tmp_path / "data" / "agentic.db")
    init_db(seed_conn)
    ohlcv_store.import_history_bars(
        seed_conn, [("USDJPY", "5m", "2026-07-01T00:00:00+00:00",
                    148.0, 148.2, 147.9, 148.1, 10.0, 0.01)],
        source="mt5")
    seed_conn.close()
    fake_result = BacktestResult(
        orders=[], equity_curve=[("2026-07-01T00:00:00+00:00", 1_000_000.0)],
        start=datetime(2026, 7, 1, tzinfo=timezone.utc),
        end=datetime(2026, 7, 2, tzinfo=timezone.utc),
        source="mt5", fallback_spread_used=False, account_currency="JPY")
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.run_replay") as rr, \
         patch("agentic_fx.backtest.cli.backtest_runs") as br:
        rr.return_value = fake_result
        br.save_human_run.return_value = 1
        br.settings_snapshot_hash.side_effect = \
            backtest_runs_real.settings_snapshot_hash
        br.core_commit.return_value = "deadbeef"
        rc = main(["backtest", "run", "--symbol", "USDJPY",
                   "--source", "mt5", "--base-interval", "5m",
                   "--from", "2026-07-01", "--to", "2026-07-02",
                   "--proposal-file", str(proposals)])
    assert rc == 0
    _, kwargs = br.save_human_run.call_args
    assert kwargs["base_interval"] == "5m"
    assert kwargs["params"] == {"stale_skips": 0}


def test_a_failed_account_record_is_an_error_line_and_saves_nothing(tmp_path, monkeypatch, capsys):
    def fail(*_args, **_kwargs):
        raise runner_module.ReplayAccountError("replay account record failed")

    monkeypatch.setattr(cli, "_backtest_run", fail)
    monkeypatch.setattr(cli, "ensure_initialized", lambda *_a, **_k: None)
    _install_settings(tmp_path)
    monkeypatch.chdir(tmp_path)
    rc = main(["backtest", "run", "--symbol", "USDJPY", "--source", "mt5",
               "--from", "2026-07-01", "--to", "2026-07-02", "--plugin", "x"])
    assert rc == 1
    assert "エラー: replay account record failed" in capsys.readouterr().err


def test_cli_backtest_run_rejects_empty_history(tmp_path, monkeypatch):
    """F4 (最終レビュー opus I-4): 対象 source/期間に 1m 履歴が 0 行なら
    run_replay を呼ばず rc=1 (--source のタイプミス等が正常系と見分けの
    つかない human_custom 行を残さないこと)。"""
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    proposals = tmp_path / "p.jsonl"
    proposals.write_text("", encoding="utf-8")  # 履歴は投入しない (DB は空)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.run_replay") as rr, \
         patch("agentic_fx.backtest.cli.backtest_runs") as br:
        rc = main(["backtest", "run", "--symbol", "USDJPY",
                   "--source", "dukascopy",
                   "--from", "2026-07-01", "--to", "2026-07-02",
                   "--proposal-file", str(proposals)])
    assert rc == 1
    rr.assert_not_called()
    br.save_human_run.assert_not_called()


def test_cli_backtest_run_empty_history_guard_uses_base_interval_arg(
        tmp_path, monkeypatch):
    """段 0 pin: `_empty_history_guard` の COUNT クエリが literal "1m" に
    固定戻しすると、5m 基底で実データが在るのに rc=1 (fail closed) の
    誤検出になる — ``args.base_interval`` を使うことを pin する。"""
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    proposals = tmp_path / "p.jsonl"
    proposals.write_text("", encoding="utf-8")
    from agentic_fx.store import ohlcv as ohlcv_store
    seed_conn = connect(tmp_path / "data" / "agentic.db")
    init_db(seed_conn)
    ohlcv_store.import_history_bars(
        seed_conn, [("USDJPY", "5m", "2026-07-01T00:00:00+00:00",
                    148.0, 148.2, 147.9, 148.1, 10.0, 0.01)],
        source="mt5")
    seed_conn.close()
    fake_result = BacktestResult(
        orders=[], equity_curve=[("2026-07-01T00:00:00+00:00", 1_000_000.0)],
        start=datetime(2026, 7, 1, tzinfo=timezone.utc),
        end=datetime(2026, 7, 2, tzinfo=timezone.utc),
        source="mt5", fallback_spread_used=False, account_currency="JPY")
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.run_replay") as rr, \
         patch("agentic_fx.backtest.cli.backtest_runs") as br:
        rr.return_value = fake_result
        br.save_human_run.return_value = 1
        br.settings_snapshot_hash.side_effect = \
            backtest_runs_real.settings_snapshot_hash
        br.core_commit.return_value = "deadbeef"
        rc = main(["backtest", "run", "--symbol", "USDJPY",
                   "--source", "mt5", "--base-interval", "5m",
                   "--from", "2026-07-01", "--to", "2026-07-02",
                   "--proposal-file", str(proposals)])
    assert rc == 0
    rr.assert_called_once()


def test_cli_backtest_run_rejects_naive_ts_in_proposal_file(tmp_path, monkeypatch):
    """ts の naive 性だけを不正要因として孤立させる (Fix Round 1 レビュー
    指摘: action='open' の完全な有効 intent に naive ts だけを混ぜることで、
    action 非 open 由来ではなく naive ts 由来で rc=1 になることをピンする —
    でないと F3 の action 制約がこのテストの合否理由を静かに乗っ取る)。"""
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    proposals = tmp_path / "p.jsonl"
    proposals.write_text(
        _OPEN_MARKET_LINE.format(ts="2026-07-01T00:00:00", reasoning="x"),
        encoding="utf-8")
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.run_replay") as rr:
        rc = main(["backtest", "run", "--symbol", "USDJPY",
                   "--source", "dukascopy",
                   "--from", "2026-07-01", "--to", "2026-07-02",
                   "--proposal-file", str(proposals)])
    assert rc == 1
    rr.assert_not_called()


def test_cli_backtest_run_rejects_unparsable_json(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    proposals = tmp_path / "p.jsonl"
    proposals.write_text("not json\n", encoding="utf-8")
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.run_replay") as rr:
        rc = main(["backtest", "run", "--symbol", "USDJPY",
                   "--source", "dukascopy",
                   "--from", "2026-07-01", "--to", "2026-07-02",
                   "--proposal-file", str(proposals)])
    assert rc == 1
    rr.assert_not_called()


def test_proposal_intent_source_consumes_oldest_first_one_per_bar():
    from agentic_fx.core.contracts import Bar

    t0 = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 7, 22, 13, 0, tzinfo=timezone.utc)
    proposals = [(t0, {"a": 1}), (t1, {"a": 2})]
    src = cli._ProposalIntentSource(proposals)

    bar_before = Bar(symbol="USDJPY", interval="1h", ts=t0 - timedelta(minutes=1),
                    open=1, high=1, low=1, close=1, volume=1)
    assert src(bar_before) is None  # まだ最古提案の ts に届いていない

    bar_at_t0 = Bar(symbol="USDJPY", interval="1h", ts=t0, open=1, high=1,
                    low=1, close=1, volume=1)
    assert src(bar_at_t0) == {"a": 1}  # 1 件消費
    assert src(bar_at_t0) is None      # 同バーでもう 1 件は出さない (次の提案は未到達)

    bar_at_t1 = Bar(symbol="USDJPY", interval="1h", ts=t1, open=1, high=1,
                    low=1, close=1, volume=1)
    assert src(bar_at_t1) == {"a": 2}


# ---- backtest run --plugin (プラン 7 Task 5 — --proposal-file と相互排他) ---


def _write_strategy_plugin(plugins_dir: Path, name: str, *, pairs: list[str],
                           timeframe: str = "1h",
                           plugin_body: str | None = None) -> Path:
    """discover/check_source を通る最小限の strategy plugin フォルダを作る。"""
    d = plugins_dir / name
    d.mkdir(parents=True)
    (d / "plugin.py").write_text(plugin_body or (
        "def evaluate(df, indicators, signals, params):\n"
        '    return {"action": "hold", "rationale": "noop"}\n'))
    pairs_yaml = "[" + ", ".join(pairs) + "]"
    (d / "config.yaml").write_text(
        f"kind: strategy\ntimeframe: {timeframe}\npairs: {pairs_yaml}\n"
        "exit_mode: levels\nmax_bars: 200\n")
    (d / "test_plugin.py").write_text("def test_placeholder():\n    pass\n")
    return d


def test_cli_backtest_run_requires_plugin_xor_proposal_file():
    """opus R2 M6: --proposal-file の required=True を解除し、--plugin との
    相互排他 (どちらか一方必須) にする — どちらも指定しないと argparse が
    SystemExit(2) で弾く (dispatch にすら到達しない)。"""
    with pytest.raises(SystemExit) as exc_info:
        main(["backtest", "run", "--symbol", "USDJPY", "--source", "dukascopy",
             "--from", "2026-07-01", "--to", "2026-07-02"])
    assert exc_info.value.code == 2


def test_cli_backtest_run_rejects_both_plugin_and_proposal_file():
    with pytest.raises(SystemExit) as exc_info:
        main(["backtest", "run", "--symbol", "USDJPY", "--source", "dukascopy",
             "--from", "2026-07-01", "--to", "2026-07-02",
             "--proposal-file", "p.jsonl", "--plugin", "strat"])
    assert exc_info.value.code == 2


def test_cli_backtest_run_plugin_records_strategy_scope(tmp_path, monkeypatch,
                                                          capsys):
    """`--plugin` 経路は discover → check_source (承認は要求しない) →
    pairs 照合 → `save_human_run(plugin_ref=..., content_hash=meta.content_hash,
    kind="strategy")`。run_replay を mock しているので intent_source は
    一度も発火せず (eval_count=0)、stderr に警告が出ることも併せて確認する。

    F2 (sonnet Important — レビュー fix round 1): 以前は `save_human_run`
    の kwargs しか見ておらず、`build_intent_source(pair=args.symbol)` を
    固定値へすり替える変異・`run_replay(eval_timeframe=args.timeframe)` を
    固定値へすり替える変異のいずれも 28 件 green のまま生存した (レビュ
    アー実測)。`strategy_adapter.build_intent_source` を patch して呼び
    出し kwargs (pair/source) を直接検証し、`run_replay` に渡った
    symbol/source/eval_timeframe と intent_source の同一性 (patch の
    戻り値そのものが渡っていること) も検証する。`--timeframe 2h` を明示
    指定する (既定 "1h" とも、レビュアーが実測した具体的な固定値 "4h" と
    も異なる値にすることで、どちらの偶然一致にも頼らない)。
    """
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    from agentic_fx.plugin.loader import content_hash as real_content_hash
    from agentic_fx.store import ohlcv as ohlcv_store
    plugin_dir = _write_strategy_plugin(tmp_path / "plugins", "strat",
                                        pairs=["USDJPY"])
    seed_conn = connect(tmp_path / "data" / "agentic.db")
    init_db(seed_conn)
    ohlcv_store.import_history_bars(
        seed_conn, [("USDJPY", "1m", "2026-07-01T00:00:00+00:00",
                    148.0, 148.2, 147.9, 148.1, 10.0, 0.01)],
        source="dukascopy")
    seed_conn.close()
    fake_result = BacktestResult(
        orders=[], equity_curve=[("2026-07-01T00:00:00+00:00", 1_000_000.0)],
        start=datetime(2026, 7, 1, tzinfo=timezone.utc),
        end=datetime(2026, 7, 2, tzinfo=timezone.utc),
        source="dukascopy", fallback_spread_used=False, account_currency="JPY")
    sentinel_source = MagicMock()
    sentinel_source.eval_count = 0
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.run_replay") as rr, \
         patch("agentic_fx.backtest.cli.backtest_runs") as br, \
         patch("agentic_fx.backtest.cli.strategy_adapter.build_intent_source",
               return_value=sentinel_source) as build_src:
        rr.return_value = fake_result
        br.save_human_run.return_value = 1
        br.settings_snapshot_hash.side_effect = \
            backtest_runs_real.settings_snapshot_hash
        br.core_commit.return_value = "deadbeef"
        rc = main(["backtest", "run", "--symbol", "USDJPY",
                   "--source", "dukascopy",
                   "--from", "2026-07-01", "--to", "2026-07-02",
                   "--timeframe", "2h",
                   "--plugin", "strat"])
    assert rc == 0

    assert build_src.called
    _, build_kwargs = build_src.call_args
    assert build_kwargs["pair"] == "USDJPY"
    assert build_kwargs["dataset"].source == "dukascopy"

    assert rr.called
    _, rr_kwargs = rr.call_args
    assert rr_kwargs["symbol"] == "USDJPY"
    assert rr_kwargs["dataset"].source == "dukascopy"
    assert rr_kwargs["eval_timeframe"] == "2h"
    assert rr_kwargs["intent_source"] is sentinel_source  # build_src の戻り値そのもの

    assert br.save_human_run.called
    _, kwargs = br.save_human_run.call_args
    assert kwargs["plugin_ref"] == "plugins/strat"
    assert kwargs["content_hash"] == real_content_hash(plugin_dir)
    assert kwargs["kind"] == "strategy"
    assert kwargs["pair"] == "USDJPY"
    assert kwargs["timeframe"] == "2h"
    assert kwargs["source"] == "dukascopy"
    err = capsys.readouterr().err
    assert "警告" in err  # eval_count=0 (sentinel_source) の観測性警告
    sentinel_source.close.assert_called_once()  # try/finally が close() を呼ぶ


@pytest.mark.parametrize("explicit_timeframe", [True, False])
def test_cli_backtest_run_plugin_normalizes_declared_or_explicit_daily_timeframe(
        tmp_path, monkeypatch, explicit_timeframe):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    _write_strategy_plugin(
        tmp_path / "plugins", "daily", pairs=["USDJPY"], timeframe="1d")
    seed_conn = connect(tmp_path / "data" / "agentic.db")
    init_db(seed_conn)
    from agentic_fx.store import ohlcv as ohlcv_store
    ohlcv_store.import_history_bars(
        seed_conn, [("USDJPY", "1m", "2026-07-01T00:00:00+00:00",
                    148.0, 148.2, 147.9, 148.1, 10.0, 0.01)],
        source="dukascopy")
    seed_conn.close()
    fake_result = BacktestResult(
        orders=[], equity_curve=[("2026-07-01T00:00:00+00:00", 1_000_000.0)],
        start=datetime(2026, 7, 1, tzinfo=timezone.utc),
        end=datetime(2026, 7, 2, tzinfo=timezone.utc),
        source="dukascopy", fallback_spread_used=False, account_currency="JPY")
    sentinel_source = MagicMock(eval_count=0)
    argv = ["backtest", "run", "--symbol", "USDJPY", "--source", "dukascopy",
            "--from", "2026-07-01", "--to", "2026-07-02", "--plugin", "daily"]
    if explicit_timeframe:
        argv.extend(["--timeframe", "1d"])

    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.run_replay", return_value=fake_result), \
         patch("agentic_fx.backtest.cli.strategy_adapter.build_intent_source",
               return_value=sentinel_source), \
         patch("agentic_fx.backtest.cli.backtest_runs.core_commit",
               return_value="deadbeef"):
        rc = main(argv)

    assert rc == 0
    check_conn = connect(tmp_path / "data" / "agentic.db")
    row = check_conn.execute(
        "SELECT timeframe FROM backtest_runs ORDER BY id DESC LIMIT 1").fetchone()
    check_conn.close()
    assert row["timeframe"] == "24h"


def test_cli_backtest_run_plugin_closes_session_even_if_run_replay_raises(
        tmp_path, monkeypatch, capsys):
    """F3 (sonnet Important — レビュー fix round 1): `try/finally:
    intent_source.close()` を丸ごと削っても既存テストは green のまま
    だった (レビュアー実測 — 既存テストは発火 0 回で close() が no-op の
    ため検出できなかった)。`run_replay` に例外 (`SandboxError` —
    strategy_adapter の fail closed 契約どおり評価時に伝播し得る) を投げ
    させ、close() が呼ばれることを確認する。

    F2 (最終レビュー — 両レビュー一致): 以前は SandboxError が dispatch
    まで素通しされ、人間向け CLI が生 traceback で落ちていた (「人間向け
    CLI は生 traceback を出さない」の唯一の例外)。ここでは CLI 境界
    (`_backtest_run_plugin`) で SandboxError を catch し、①`main()` が
    例外を送出せず rc=1 を返すこと (= 生 traceback が出ないこと)
    ②stderr に診断メッセージが出ること ③`backtest_runs.save_human_run`
    が呼ばれないこと (fail closed — human_custom 行を残さない) の 3 点を
    確認する。strategy_adapter 層の「SandboxError を hold へ読み替えず
    run_replay を止める」契約自体は変えていない (`run_replay` は依然
    SandboxError で例外終了する) — 変換するのはこの CLI 境界だけ。"""
    from agentic_fx.plugin.sandbox import SandboxError

    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    from agentic_fx.store import ohlcv as ohlcv_store
    _write_strategy_plugin(tmp_path / "plugins", "strat", pairs=["USDJPY"])
    seed_conn = connect(tmp_path / "data" / "agentic.db")
    init_db(seed_conn)
    ohlcv_store.import_history_bars(
        seed_conn, [("USDJPY", "1m", "2026-07-01T00:00:00+00:00",
                    148.0, 148.2, 147.9, 148.1, 10.0, 0.01)],
        source="dukascopy")
    seed_conn.close()

    sentinel_source = MagicMock()
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.run_replay",
               side_effect=SandboxError("plugin crashed mid-replay")) as rr, \
         patch("agentic_fx.backtest.cli.backtest_runs") as br, \
         patch("agentic_fx.backtest.cli.strategy_adapter.build_intent_source",
               return_value=sentinel_source):
        rc = main(["backtest", "run", "--symbol", "USDJPY",
                  "--source", "dukascopy",
                  "--from", "2026-07-01", "--to", "2026-07-02",
                  "--plugin", "strat"])
    assert rc == 1
    assert rr.called
    # SandboxError 経路は失敗文言を組む前に close で診断を取り込むため、
    # except と finally で close が呼ばれる (実アダプタの 2 回目は no-op)。
    assert sentinel_source.close.called
    br.save_human_run.assert_not_called()  # run_replay が例外なので保存まで進まない
    err = capsys.readouterr().err
    assert "plugin crashed mid-replay" in err
    assert "Traceback" not in err


def _seed_one_bar(tmp_path):
    from agentic_fx.store import ohlcv as ohlcv_store
    seed_conn = connect(tmp_path / "data" / "agentic.db")
    init_db(seed_conn)
    ohlcv_store.import_history_bars(
        seed_conn, [("USDJPY", "1m", "2026-07-01T00:00:00+00:00",
                    148.0, 148.2, 147.9, 148.1, 10.0, 0.01)],
        source="dukascopy")
    seed_conn.close()


def test_cli_backtest_run_plugin_without_isolation_is_rc1_with_a_fixed_reason(
        tmp_path, monkeypatch, capsys):
    """人間 CLI も共通 admission を lazy に通る。隔離できない環境では worker を起こさず、
    plugin の問題ではない固定の理由で rc=1。"""
    from agentic_fx.core import runtime_fingerprint
    from agentic_fx.plugin import sandbox

    runs = []
    monkeypatch.setattr(sandbox, "_RUNTIME_ADMISSION", runtime_fingerprint.RuntimeAdmission(
        selftest=lambda: runs.append(1) or runtime_fingerprint.SelftestOutcome(False, "x"),
        supported=()))
    monkeypatch.setattr(sandbox, "_ADMISSION_RESULT", None)
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    _write_strategy_plugin(tmp_path / "plugins", "strat", pairs=["USDJPY"])
    _seed_one_bar(tmp_path)

    def replay_that_starts_the_worker(settings, *, intent_source, **_kw):
        intent_source._ensure_session()

    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.run_replay",
               side_effect=replay_that_starts_the_worker), \
         patch("agentic_fx.backtest.cli.backtest_runs") as br:
        rc = main(["backtest", "run", "--symbol", "USDJPY", "--source", "dukascopy",
                   "--from", "2026-07-01", "--to", "2026-07-02", "--plugin", "strat"])
    assert rc == 1
    assert runs == [1]
    br.save_human_run.assert_not_called()
    err = capsys.readouterr().err
    assert "隔離して実行できない" in err and "plugin の問題ではありません" in err
    assert "sandbox_reason=runtime_fingerprint_selftest_failed" in err
    assert "Traceback" not in err


def test_cli_backtest_run_plugin_sigsys_crash_shows_the_kernel_log_hint(
        tmp_path, monkeypatch, capsys):
    from agentic_fx.plugin.sandbox import SandboxError

    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    _write_strategy_plugin(tmp_path / "plugins", "strat", pairs=["USDJPY"])
    _seed_one_bar(tmp_path)
    source = MagicMock()
    source.worker_pid = 4321
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.run_replay", side_effect=SandboxError(
             "x", code="crashed", sandbox_reason="sigsys_unattributed")), \
         patch("agentic_fx.backtest.cli.backtest_runs"), \
         patch("agentic_fx.backtest.cli.strategy_adapter.build_intent_source",
               return_value=source):
        rc = main(["backtest", "run", "--symbol", "USDJPY", "--source", "dukascopy",
                   "--from", "2026-07-01", "--to", "2026-07-02", "--plugin", "strat"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "SIGSYS" in err and "原因は確定していません" in err
    assert "journalctl -k -g 'type=1326.*pid=4321 '" in err


def test_cli_backtest_run_plugin_sigsys_hint_has_pid_from_diagnostics_at_call_time(
        tmp_path, monkeypatch, capsys):
    """call() 中に worker が死ぬと `worker_pid` は診断取り込み (close) までは
    None。失敗文言を組む前に診断を取り込まないと pid つきの journalctl 案内が
    出せない。pid は close で初めて埋まる source で、案内に pid が載ることを確認する。"""
    from agentic_fx.plugin.sandbox import SandboxError

    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    _write_strategy_plugin(tmp_path / "plugins", "strat", pairs=["USDJPY"])
    _seed_one_bar(tmp_path)

    class _Source:
        # 実アダプタと同じく、worker_pid は親の wait4 診断を取り込む close まで None
        def __init__(self):
            self.worker_pid = None
            self.eval_count = 0

        def close(self):
            self.worker_pid = 4321

    source = _Source()
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.run_replay", side_effect=SandboxError(
             "x", code="crashed", sandbox_reason="sigsys_unattributed")), \
         patch("agentic_fx.backtest.cli.backtest_runs"), \
         patch("agentic_fx.backtest.cli.strategy_adapter.build_intent_source",
               return_value=source):
        rc = main(["backtest", "run", "--symbol", "USDJPY", "--source", "dukascopy",
                   "--from", "2026-07-01", "--to", "2026-07-02", "--plugin", "strat"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "journalctl -k -g 'type=1326.*pid=4321 '" in err


def test_cli_backtest_run_plugin_not_found_rc1(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    (tmp_path / "plugins").mkdir()
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.run_replay") as rr, \
         patch("agentic_fx.backtest.cli.backtest_runs") as br:
        rc = main(["backtest", "run", "--symbol", "USDJPY",
                   "--source", "dukascopy",
                   "--from", "2026-07-01", "--to", "2026-07-02",
                   "--plugin", "does-not-exist"])
    assert rc == 1
    rr.assert_not_called()
    br.save_human_run.assert_not_called()


def test_cli_backtest_run_plugin_missing_plugins_dir_rc1(tmp_path, monkeypatch):
    """plugins/ フォルダ自体が無い場合も discover の FileNotFoundError で
    クラッシュせず rc=1 (loader.discover は存在確認を呼び出し元に要求する
    契約 — CLI 側で先に .is_dir() を見る)。"""
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.run_replay") as rr, \
         patch("agentic_fx.backtest.cli.backtest_runs") as br:
        rc = main(["backtest", "run", "--symbol", "USDJPY",
                   "--source", "dukascopy",
                   "--from", "2026-07-01", "--to", "2026-07-02",
                   "--plugin", "strat"])
    assert rc == 1
    rr.assert_not_called()
    br.save_human_run.assert_not_called()


def test_cli_backtest_run_plugin_symbol_not_in_pairs_rc1(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    _write_strategy_plugin(tmp_path / "plugins", "strat", pairs=["EURUSD"])
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.run_replay") as rr, \
         patch("agentic_fx.backtest.cli.backtest_runs") as br:
        rc = main(["backtest", "run", "--symbol", "USDJPY",
                   "--source", "dukascopy",
                   "--from", "2026-07-01", "--to", "2026-07-02",
                   "--plugin", "strat"])
    assert rc == 1
    rr.assert_not_called()
    br.save_human_run.assert_not_called()


def test_cli_backtest_run_plugin_check_source_rejects_rc1(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    _write_strategy_plugin(
        tmp_path / "plugins", "strat", pairs=["USDJPY"],
        plugin_body=(
            "import os\n"
            "def evaluate(df, indicators, signals, params):\n"
            '    return {"action": "hold", "rationale": "noop"}\n'))
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.run_replay") as rr, \
         patch("agentic_fx.backtest.cli.backtest_runs") as br:
        rc = main(["backtest", "run", "--symbol", "USDJPY",
                   "--source", "dukascopy",
                   "--from", "2026-07-01", "--to", "2026-07-02",
                   "--plugin", "strat"])
    assert rc == 1
    rr.assert_not_called()
    br.save_human_run.assert_not_called()


def test_cli_backtest_run_plugin_kind_mismatch_rc1(tmp_path, monkeypatch):
    """kind=indicator の plugin を --plugin に指定した場合も rc=1 (strategy
    以外の kind は strategy_adapter の契約と合わない — fail closed)。"""
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    d = tmp_path / "plugins" / "ind"
    d.mkdir(parents=True)
    (d / "plugin.py").write_text("def compute(df, params):\n    return {}\n")
    (d / "config.yaml").write_text("kind: indicator\n")
    (d / "test_plugin.py").write_text("def test_placeholder():\n    pass\n")
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.run_replay") as rr, \
         patch("agentic_fx.backtest.cli.backtest_runs") as br:
        rc = main(["backtest", "run", "--symbol", "USDJPY",
                   "--source", "dukascopy",
                   "--from", "2026-07-01", "--to", "2026-07-02",
                   "--plugin", "ind"])
    assert rc == 1
    rr.assert_not_called()
    br.save_human_run.assert_not_called()


# ---- backtest run (統合版 — 実 DB・実 run_replay。上書き節 F 逐語) ---------


def test_cli_backtest_run_integration_writes_human_custom_row(tmp_path,
                                                               monkeypatch):
    """一時 root + 実 DB ファイル + 実 run_replay で human_custom 行を確認する。

    期間は 2 時間 (~3.2ms/tick 実測、Task 9 照合済み)。市場オープン時間帯
    (factories の H = 水曜 12:00 UTC) を使う。core_commit は実 git を避けて
    patch する。

    Fix Round 1 F1 (sonnet I-1 — 自己変異 M-A SURVIVED の是正): 従来はこの
    テストが履歴なし・2099 年 ts (再生期間中は絶対消費されない) だったため、
    `intent_source=intent_source` を `intent_source=lambda _bar: None` に
    差し替える変異が全テスト green のまま SURVIVED していた。これは
    「人間が用意した提案が実際に run_replay 経由で executor まで届くこと」
    という Task 11 の中核機能を証明していなかった。ここでは (1) 再生期間の
    先頭 1 時間強を覆う 1m ohlcv を実 DB に事前 seed し、(2) 期間内の ts
    (=H) を持つ有効な open (market) intent を proposal-file に置き、
    (3) `run_replay` を実体呼び出しに委譲する spy で結果を捕捉して
    `orders` テーブル相当の行が実際に生成されたことを assert する —
    `metrics.trades` は closed のみを数えるため、2 時間程度の短い窓では
    ポジションが閉じない可能性が高く指標として不適切 (レビュー指摘どおり、
    `result.orders` の件数を直接見る)。
    """
    from tests.backtest.factories import H

    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    StateStore(tmp_path / "data" / "state" / "app_state.json").update(
        initialized=True)

    # (1) 再生期間の先頭を覆う 1m ohlcv を実 DB に事前 seed する。
    #     12:00-13:00 (61 本、フラット) — 13:01 tick での成行執行が使う
    #     quote (13:00 の完成バー) までを覆う。test_runner.py の
    #     `test_pending_execution_happens_after_tick_not_before` と同型。
    hist_conn = connect(tmp_path / "data" / "agentic.db")
    init_db(hist_conn)
    from agentic_fx.store import ohlcv as ohlcv_store
    rows = [
        (
            "USDJPY", "1m", (H + timedelta(minutes=i)).isoformat(),
            148.5, 148.6, 148.4, 148.5, 10.0, 0.01,
        )
        for i in range(61)  # H (12:00) から 13:00 まで inclusive
    ]
    ohlcv_store.import_history_bars(hist_conn, rows, source="dukascopy")
    hist_conn.close()

    # (2) 期間内 (ts=H) の有効な open (market) 提案。フラット相場なので
    #     SL/TP には触れず「open のまま」残る (closed にはならない —
    #     metrics.trades では検出できないことの実演でもある)。
    proposals = tmp_path / "p.jsonl"
    proposals.write_text(
        _OPEN_MARKET_LINE.format(ts=H.isoformat(), reasoning="f1 integration"),
        encoding="utf-8")

    start = H
    end = H + timedelta(hours=2)

    # (3) run_replay を実体へ委譲する spy — 実行経路は変えず、CLI が
    #     受け取るのと同じ BacktestResult を横取りして orders を検証する。
    captured: dict[str, object] = {}

    def _spy_run_replay(*args, **kwargs):
        result = runner_module.run_replay(*args, **kwargs)
        captured["result"] = result
        return result

    with patch("agentic_fx.backtest.cli.run_replay",
               side_effect=_spy_run_replay), \
         patch("agentic_fx.store.backtest_runs.core_commit",
               return_value="deadbeef"):
        rc = main(["backtest", "run", "--symbol", "USDJPY",
                   "--source", "dukascopy",
                   "--from", start.isoformat(), "--to", end.isoformat(),
                   "--proposal-file", str(proposals)])
    assert rc == 0

    # 提案が実際に intent_source 経由で消費され、executor まで届いたことの
    # 実証 (intent_source が無効化されると orders は空になり、ここが落ちる)。
    assert len(captured["result"].orders) >= 1
    assert captured["result"].orders[0]["pair"] == "USDJPY"

    conn = connect(tmp_path / "data" / "agentic.db")
    rows = conn.execute("SELECT * FROM backtest_runs").fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row["scope"] == "human_custom"
    assert row["issued_by"] == "human_cli"
    assert row["period_start"] == start.isoformat()
    assert row["period_end"] == end.isoformat()
    assert row["pair"] == "USDJPY"
    assert row["core_commit"] == "deadbeef"
    assert row["content_hash"] == hashlib.sha256(
        proposals.read_bytes()).hexdigest()
    assert row["plugin_ref"] == str(proposals.resolve())


def test_load_proposals_sorts_ascending_and_strips_ts(tmp_path):
    """``_load_proposals`` の実行内容 (JSONL parse・ts 昇順整列・ts キー除去)
    を直接検証する — CLI 経由のテストは中身に触れないため。"""
    path = tmp_path / "p.jsonl"
    path.write_text(
        _OPEN_MARKET_LINE.format(ts="2026-07-22T13:00:00+00:00",
                                 reasoning="second")
        + '\n'  # 空行は無視される
        + _OPEN_MARKET_LINE.format(ts="2026-07-22T12:00:00+00:00",
                                   reasoning="first"),
        encoding="utf-8")
    proposals = cli._load_proposals(path)
    assert [ts for ts, _ in proposals] == [
        datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc),
        datetime(2026, 7, 22, 13, 0, tzinfo=timezone.utc)]
    assert [intent["reasoning"] for _, intent in proposals] == ["first", "second"]
    for _, intent in proposals:
        assert "ts" not in intent


def test_load_proposals_rejects_non_open_action(tmp_path):
    """Fix Round 1 F3 (裁定: 許容 action は open のみ)。"""
    path = tmp_path / "p.jsonl"
    path.write_text(
        '{"ts": "2026-07-22T12:00:00+00:00", "action": "hold", '
        '"reasoning": "x"}\n', encoding="utf-8")
    with pytest.raises(ValueError):
        cli._load_proposals(path)


def test_load_proposals_rejects_malformed_open_intent_before_any_execution(
        tmp_path, monkeypatch):
    """Fix Round 1 F3 (sonnet I-4 = codex Important): intent 本体の形状不正
    (必須キー欠落) は run_replay 実行前に検出される — 前半行が有効でも
    後半行が不正なら何も実行しない (fail closed、部分実行しない)。"""
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    path = tmp_path / "p.jsonl"
    path.write_text(
        _OPEN_MARKET_LINE.format(ts="2026-07-22T12:00:00+00:00",
                                 reasoning="valid line")
        # 2 行目: stop_loss 欠落 (open の必須キー) — TradeIntent.from_llm_dict
        # が IntentParseError (ValueError のサブクラス) を送出するはず
        + '{"ts": "2026-07-22T13:00:00+00:00", "action": "open", '
        '"pair": "USDJPY", "direction": "long", "entry_type": "market", '
        '"horizon": "day", "reasoning": "missing stop_loss"}\n',
        encoding="utf-8")
    with pytest.raises(ValueError):
        cli._load_proposals(path)

    # dispatch 経由でも rc=1・run_replay は一度も呼ばれない (部分実行なし)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.run_replay") as rr:
        rc = main(["backtest", "run", "--symbol", "USDJPY",
                   "--source", "dukascopy",
                   "--from", "2026-07-01", "--to", "2026-07-02",
                   "--proposal-file", str(path)])
    assert rc == 1
    rr.assert_not_called()


# ---- analyze corr --------------------------------------------------------


def test_cli_analyze_corr_prints_pair_value_and_does_not_save(tmp_path,
                                                               monkeypatch,
                                                               capsys):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.corr_matrix") as cm:
        cm.return_value = {("USDJPY", "EURUSD"): 0.42}
        rc = main(["analyze", "corr", "--a", "USDJPY", "--b", "EURUSD",
                   "--timeframe", "1h", "--source", "dukascopy"])
    assert rc == 0
    _, kwargs = cm.call_args
    assert kwargs["in_sample_until"] == cli._NO_LIMIT  # --to 未指定 → far future
    assert kwargs["since"] is None                     # --from 未指定
    out = capsys.readouterr().out
    assert "0.42" in out


def test_cli_analyze_corr_passes_from_as_since_and_to_as_in_sample_until(
        tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.corr_matrix") as cm:
        cm.return_value = {("USDJPY", "EURUSD"): 0.1}
        rc = main(["analyze", "corr", "--a", "USDJPY", "--b", "EURUSD",
                   "--timeframe", "1h", "--source", "dukascopy",
                   "--from", "2026-01-01", "--to", "2026-06-01"])
    assert rc == 0
    _, kwargs = cm.call_args
    assert kwargs["since"] == datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert kwargs["in_sample_until"] == datetime(2026, 6, 1,
                                                 tzinfo=timezone.utc)


def test_cli_analyze_corr_does_not_write_to_analysis_runs_real_db(
        tmp_path, monkeypatch, capsys):
    """Fix Round 1 F4 (codex I2): mock `corr_matrix` では「analysis_runs に
    保存しない」契約を実質検証できていなかった。実 DB + 実 `corr_matrix`
    で `analysis_runs` が 0 行のままであることを直接ピンする。"""
    import math

    from agentic_fx.store import ohlcv as ohlcv_store

    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    StateStore(tmp_path / "data" / "state" / "app_state.json").update(
        initialized=True)

    conn = connect(tmp_path / "data" / "agentic.db")
    init_db(conn)
    start = datetime(2026, 1, 5, 0, 0, tzinfo=timezone.utc)
    rows_a, rows_b = [], []
    # プラン 7 Task 0: 分析関数は ohlcv の 1m 行から読み取り時リサンプルする
    # ので (本ブランチのインポータは 1m のみ書く)、ここも interval="1m" で
    # 1h 刻みに 1 本ずつ投入する (resample は「在る分だけ」の集約なので、
    # 旧 interval="1h" 直接投入と同じ close 系列・行数になる)。
    for i in range(45):  # MIN_COMMON_OBS(30) を十分上回る決定的系列
        t = (start + timedelta(hours=i)).isoformat()
        va = 100 + math.sin(i / 5.0)
        vb = 50 + math.sin(i / 5.0 + 0.3)
        rows_a.append(("USDJPY", "1m", t, va, va + 0.05, va - 0.05, va, 1.0,
                       0.01))
        rows_b.append(("EURUSD", "1m", t, vb, vb + 0.05, vb - 0.05, vb, 1.0,
                       0.01))
    ohlcv_store.import_history_bars(conn, rows_a, source="dukascopy")
    ohlcv_store.import_history_bars(conn, rows_b, source="dukascopy")
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM analysis_runs").fetchone()["n"] == 0
    conn.close()

    rc = main(["analyze", "corr", "--a", "USDJPY", "--b", "EURUSD",
               "--timeframe", "1h", "--source", "dukascopy"])
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert out  # 相関値が実際に出力されている (mock ではなく実計算)

    conn2 = connect(tmp_path / "data" / "agentic.db")
    assert conn2.execute(
        "SELECT COUNT(*) AS n FROM analysis_runs").fetchone()["n"] == 0


def test_cli_analyze_corr_invalid_timeframe_returns_rc1_without_traceback(
        tmp_path, monkeypatch, capsys):
    """Fix Round 1 F6 (sonnet I-3): 統一エラー境界。列挙外 `--timeframe` は
    `corr_matrix` 内部の `ValueError` (`_validate_timeframe`) を rc=1 に
    変換し、生の traceback を出さない。"""
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"):
        rc = main(["analyze", "corr", "--a", "USDJPY", "--b", "EURUSD",
                   "--timeframe", "3m", "--source", "dukascopy"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err


# ---- init 未完時の実ガード (上書き節 C / Fix Round 1 F5) -------------------


def test_cli_history_coverage_requires_init(tmp_path, monkeypatch):
    """Fix Round 1 F5 (codex I3): 全 CLI テストが `ensure_initialized` を
    patch しているため、dispatch からその呼び出しを削除しても検出できな
    かった。ここでは patch せず、init 未完 root からサブコマンドを 1 つ
    呼んで実ガード (`SystemExit(2)`) を固定する。"""
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    # StateStore を initialized=True にしない — 未初期化のまま
    with pytest.raises(SystemExit) as exc_info:
        main(["history", "coverage", "--symbol", "USDJPY",
              "--timeframe", "1h", "--source", "dukascopy",
              "--from", "2026-07-01", "--to", "2026-07-02"])
    assert exc_info.value.code == 2


# ---- Task 3: sqlite3.Error CLI 境界 -------------------------------------------

def test_dispatch_sqlite_error_returns_rc1_with_diagnostic(tmp_path, capsys, monkeypatch):
    """DB 層の sqlite3.Error が生の traceback ではなく診断メッセージ +
    rc=1 に正規化される (Task 6 deferred④、裁定書 F6)。"""
    import argparse
    import sqlite3

    def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(cli, "_history_coverage", boom)
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"):
        args = argparse.Namespace(command="history", history_command="coverage",
                                  symbol="USDJPY", timeframe="1h",
                                  source="dukascopy", base_interval="1m",
                                  **{"from": "2026-07-01", "to": "2026-07-02"})
        rc = cli.dispatch(args, tmp_path)
    assert rc == 1
    assert "database is locked" in capsys.readouterr().err


def test_dispatch_sqlite_error_on_connect_returns_rc1_with_diagnostic(
        tmp_path, capsys, monkeypatch):
    """cli.connect が sqlite3.Error を起こした場合、生の traceback ではなく
    診断メッセージ + rc=1 に正規化される (codex I-2: DB 初期化境界)。"""
    import argparse
    import sqlite3

    def boom(*a, **k):
        raise sqlite3.OperationalError("cannot open database file")

    monkeypatch.setattr(cli, "connect", boom)
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"):
        args = argparse.Namespace(command="history", history_command="coverage",
                                  symbol="USDJPY", timeframe="1h",
                                  source="dukascopy", base_interval="1m",
                                  **{"from": "2026-07-01", "to": "2026-07-02"})
        rc = cli.dispatch(args, tmp_path)
    assert rc == 1
    assert "cannot open database file" in capsys.readouterr().err


def test_dispatch_sqlite_error_on_init_db_returns_rc1_with_diagnostic(
        tmp_path, capsys, monkeypatch):
    """cli.init_db が sqlite3.Error を起こした場合、生の traceback ではなく
    診断メッセージ + rc=1 に正規化される (codex I-2: DB 初期化境界)。"""
    import argparse
    import sqlite3

    def boom(*a, **k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(cli, "init_db", boom)
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"):
        args = argparse.Namespace(command="history", history_command="coverage",
                                  symbol="USDJPY", timeframe="1h",
                                  source="dukascopy", base_interval="1m",
                                  **{"from": "2026-07-01", "to": "2026-07-02"})
        rc = cli.dispatch(args, tmp_path)
    assert rc == 1
    assert "disk I/O error" in capsys.readouterr().err


# ---- 既定サービス動作の不変性 (上書き節 A) --------------------------------


def test_cli_default_service_behavior_unchanged(monkeypatch):
    with patch("agentic_fx.service.run_service", return_value=0) as rs:
        rc = main([])
    assert rc == 0 and rs.called


def test_backtest_run_rejects_live_source(tmp_path, monkeypatch, capsys):
    """人間 CLI にライブ source を渡すと argparse が fail closed する
    (設計書 D2)。SystemExit(2) は argparse の標準的な引数エラー終了コード。

    段 0 の変異 M16-16 (`choices=sorted(ohlcv.IMPORT_SOURCES)` の削除) は
    exit code だけを見る版では**生存した** — choices が無くても後段の
    初期化ガードが同じ SystemExit(2) を出すため。拒否した主体が argparse の
    allowlist であることまで見る。
    """
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with pytest.raises(SystemExit) as exc:
        main(["backtest", "run", "--symbol", "USDJPY", "--source", "yfinance",
             "--from", "2026-01-01", "--to", "2026-01-02",
             "--proposal-file", "dummy.jsonl"])
    assert exc.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_history_coverage_rejects_live_source(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with pytest.raises(SystemExit) as exc:
        main(["history", "coverage", "--symbol", "USDJPY",
             "--timeframe", "1h", "--source", "mt5-live",
             "--from", "2026-01-01", "--to", "2026-01-02"])
    assert exc.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_analyze_corr_rejects_live_source(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with pytest.raises(SystemExit) as exc:
        main(["analyze", "corr", "--a", "USDJPY", "--b", "EURUSD",
             "--timeframe", "1h", "--source", "twelvedata"])
    assert exc.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_cli_improve_verify_backend_routes_to_verify_backend(tmp_path, monkeypatch):
    """`_BACKTEST_COMMANDS`/`register_subparsers`/`dispatch` のルーティング
    だけを pin する。実 backend へは一切到達しない (外向きリクエスト予算 —
    メモリ outbound-request-budget-is-a-design-constraint)。"""
    from unittest.mock import patch
    from agentic_fx.entry import main as entry_main
    from agentic_fx.loops.verify_backend import VerifyBackendResult
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.loops.verify_backend.verify_backend") as vb:
        vb.return_value = VerifyBackendResult(
            ok=True, backend="local", provider=None,
            fingerprint="0" * 64, detail="ok")
        rc = entry_main(["check", "backend", "--backend", "local"])
    assert rc == 0
    assert vb.call_args.kwargs["backend"] == "local"
    assert vb.call_args.kwargs["provider"] is None


def test_cli_improve_verify_backend_routes_opencode_through_to_verify_backend(
        tmp_path, monkeypatch):
    """F-C3 是正 (段0 診断4): 上の routing テストは `--backend local`
    (provider 未指定) の 1 ケースしか流していなかったため、
    backend を codex 固定にする変異を防ぐため、opencode が
    `verify_backend` へ実際に届くことを見る。"""
    from unittest.mock import patch
    from agentic_fx.entry import main as entry_main
    from agentic_fx.loops.verify_backend import VerifyBackendResult
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.loops.verify_backend.verify_backend") as vb:
        vb.return_value = VerifyBackendResult(
            ok=True, backend="opencode", provider=None,
            fingerprint="0" * 64, detail="ok")
        rc = entry_main(["check", "backend", "--backend", "opencode"])
    assert rc == 0
    assert vb.call_args.kwargs["backend"] == "opencode"
    assert vb.call_args.kwargs["provider"] is None


def test_cli_verify_backend_prints_enable_guidance_for_opencode(
        tmp_path, monkeypatch, capsys):
    """I1 是正 (codex 1周目, verified-codex-round1.md `cli.py:533` 脚):
    opencode の成功後にのみ verify フラグの有効化案内が出ることを pin する。"""
    from unittest.mock import patch
    from agentic_fx.entry import main as entry_main
    from agentic_fx.loops.verify_backend import VerifyBackendResult
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.loops.verify_backend.verify_backend") as vb:
        vb.return_value = VerifyBackendResult(
            ok=True, backend="opencode", provider=None,
            fingerprint="0" * 64, detail="ok")
        rc = entry_main(["check", "backend", "--backend", "opencode"])
    assert rc == 0
    assert vb.call_args.kwargs["provider"] is None
    assert "llama_swap_verified" in capsys.readouterr().out


def test_cli_verify_backend_prints_detail_and_fingerprint_on_success(
        tmp_path, monkeypatch, capsys):
    """L-F13 是正 (verified-local-round1.md §1【7】): 設計 §7.2「成功時に
    fingerprint を出力し、それが人間の llama_swap_verified 判断の根拠に
    なる」という因果の pin。`print(result.detail)` /
    `print(f"fingerprint: {result.fingerprint}")` を丸ごと消す変異が
    既定スイートで無防備だった (`grep -rn 'fingerprint:' tests/` = 0 件)。"""
    from unittest.mock import patch
    from agentic_fx.entry import main as entry_main
    from agentic_fx.loops.verify_backend import VerifyBackendResult
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    fp = "a" * 64
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.loops.verify_backend.verify_backend") as vb:
        vb.return_value = VerifyBackendResult(
            ok=True, backend="codex", provider="chatgpt",
            fingerprint=fp, detail="backend=codex provider=chatgpt model=m")
        rc = entry_main(["check", "backend", "--backend", "codex",
                        "--provider", "chatgpt"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "backend=codex provider=chatgpt model=m" in out
    assert f"fingerprint: {fp}" in out


def test_cli_improve_verify_backend_returns_1_when_verification_fails(
        tmp_path, monkeypatch, capsys):
    """F-C1 是正 (段0 致命2、最重要): `if not result.ok: ... return 1` の
    `return 1` を `return 0` に変える変異は、既存 routing テストが
    `ok=True` の 1 ケースしか流していなかったため生存していた
    (メモリ §6.11「fixture が一様だと条件分岐の片側が一度も踏まれない」)。
    検証専用 CLI の終了コードは契約そのもの (runbook 側は
    `afx improve verify-backend ... && ...` の形で判定する) — `ok=False`
    側で `rc == 1` かつ stderr に運用者向け detail が出ることを固定する。"""
    from unittest.mock import patch
    from agentic_fx.entry import main as entry_main
    from agentic_fx.loops.verify_backend import VerifyBackendResult
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.loops.verify_backend.verify_backend") as vb:
        vb.return_value = VerifyBackendResult(
            ok=False, backend="local", provider=None,
            fingerprint=None, detail="gate=incomplete status=failed reason=worker_eof",
            operator_detail=("mission did not complete: status=failed "
                             "reason=HTTP-like CLI exit rc=401: token expired"))
        rc = entry_main(["check", "backend", "--backend", "local"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "HTTP-like CLI exit rc=401: token expired" in err
    assert "gate=incomplete" not in err


def test_cli_verify_backend_reports_ready_mismatch_as_rc1_not_traceback(
        tmp_path, monkeypatch, capsys):
    """L-F1/L-F14 是正 (verified-local-round1.md §1【1】【8】、裁定 C 案):
    親ゲート (a) (`on_ready` の run_context mismatch) は他の 3 ゲート
    (b)(c)(d) と異なり `VerifyBackendResult(ok=False, ...)` を返さず
    生の `RuntimeError` を送出していたため、`dispatch` の統一エラー境界
    (`except (ValueError, KeyError, OSError, sqlite3.Error)`) を素通りして
    人間に生 traceback が出ていた。専用例外 `VerifyBackendGateError` へ
    変え、`dispatch` の except にその型を足したことで、他の 3 ゲート同様
    `エラー: ...` + rc=1 に畳まれることを固定する。"""
    from unittest.mock import patch
    from agentic_fx.entry import main as entry_main
    from agentic_fx.loops.verify_backend import VerifyBackendGateError
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.loops.verify_backend.verify_backend") as vb:
        vb.side_effect = VerifyBackendGateError(
            "verify-backend: ready frame run_context mismatch (expected "
            "mission_id=-1 ...)")
        rc = entry_main(["check", "backend", "--backend", "local"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "run_context mismatch" in err
    assert "Traceback" not in err


def test_cli_improve_verify_backend_requires_backend_argument(
        tmp_path, monkeypatch, capsys):
    """F-C2 是正 (段0 診断4): `--backend` の `required=True` → `False` の
    変異は、既存テストが `--backend` を常に渡していたため生存していた。
    `--backend` を省略すると argparse が rc=2 で拒否することを固定する
    (省略時に `backend=None` が `verify_backend` へ渡り、Literal 契約
    違反が `build_launcher_argv` まで落ちてから初めて死ぬ退行を防ぐ)。"""
    from agentic_fx.entry import main as entry_main
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with pytest.raises(SystemExit) as exc:
        entry_main(["check", "backend"])
    assert exc.value.code == 2
    assert "--backend" in capsys.readouterr().err


def test_check_backend_rejects_parent_read_options_before_the_backend(tmp_path, monkeypatch, capsys):
    from agentic_fx.entry import main as entry_main
    monkeypatch.chdir(tmp_path)
    called = False

    def backend(*_args, **_kwargs):
        nonlocal called
        called = True

    monkeypatch.setattr("agentic_fx.backtest.cli.verify_backend_command", backend)
    assert entry_main(["check", "--json", "backend", "--backend", "local"]) == 2
    assert called is False
    assert capsys.readouterr().err == "`--json` / `--unit-env` は `afx check backend` と併用できません。\n"


def test_check_backend_prints_the_fixed_warning_and_uses_no_isolation_sentinel(
        tmp_path, monkeypatch, capsys):
    from unittest.mock import patch
    from agentic_fx.entry import main as entry_main
    from agentic_fx.loops.verify_backend import OPERATOR_SHELL_NO_ISOLATION, VerifyBackendResult
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.loops.verify_backend.verify_backend") as verify:
        verify.return_value = VerifyBackendResult(
            ok=True, backend="local", provider=None, fingerprint="0" * 64, detail="ok")
        assert entry_main(["check", "backend", "--backend", "local"]) == 0
    assert verify.call_args.kwargs["isolation_options"] is OPERATOR_SHELL_NO_ISOLATION
    assert capsys.readouterr().out.splitlines()[:2] == [
        "この確認は運用者の shell で、service の追加隔離 (seccomp / cgroup) なしに疎通だけを見る。隔離適合の合格ではない。隔離付きの自己試験の結果は service 起動時の技術ログ (`improve isolation: enabled; … fingerprint=`) を見る",
        "実 backend へ 1 往復し、課金またはサブスク枠を使う。",
    ]


_BACKEND_WARNING = (
    "この確認は運用者の shell で、service の追加隔離 (seccomp / cgroup) なしに疎通だけを見る。"
    "隔離適合の合格ではない。隔離付きの自己試験の結果は service 起動時の技術ログ "
    "(`improve isolation: enabled; … fingerprint=`) を見る\n"
    "実 backend へ 1 往復し、課金またはサブスク枠を使う。\n")
_PARENT_OPTIONS_MESSAGE = "`--json` / `--unit-env` は `afx check backend` と併用できません。\n"


def _ok_result(backend="local", provider=None):
    from agentic_fx.loops.verify_backend import VerifyBackendResult
    return VerifyBackendResult(ok=True, backend=backend, provider=provider,
                               fingerprint="0" * 64, detail="ok")


def test_check_backend_stdout_is_byte_identical_and_the_sentinel_reaches_the_backend_once(
        tmp_path, monkeypatch, capsys):
    from unittest.mock import patch
    from agentic_fx.loops.verify_backend import OPERATOR_SHELL_NO_ISOLATION
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.loops.verify_backend.verify_backend") as verify:
        verify.return_value = _ok_result("codex", "chatgpt")
        assert main(["check", "backend", "--backend", "codex", "--provider", "chatgpt"]) == 0
    assert verify.call_count == 1
    assert verify.call_args.kwargs["backend"] == "codex"
    assert verify.call_args.kwargs["provider"] == "chatgpt"
    assert verify.call_args.kwargs["isolation_options"] is OPERATOR_SHELL_NO_ISOLATION
    captured = capsys.readouterr()
    assert captured.out == _BACKEND_WARNING + "ok\n" + "fingerprint: " + "0" * 64 + "\n"
    assert captured.err == ""


@pytest.mark.parametrize("parent", [["--json"], ["--unit-env"], ["--json", "--unit-env"]])
def test_check_backend_rejects_every_parent_option_combination_before_any_round_trip(
        tmp_path, monkeypatch, capsys, parent):
    from unittest.mock import patch
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    before = tree_snapshot(tmp_path)
    with patch("agentic_fx.loops.verify_backend.verify_backend") as verify:
        assert main(["check", *parent, "backend", "--backend", "local"]) == 2
    verify.assert_not_called()
    captured = capsys.readouterr()
    assert captured.err == _PARENT_OPTIONS_MESSAGE and captured.out == ""
    assert tree_snapshot(tmp_path) == before


def test_check_backend_json_after_the_subcommand_is_the_argparse_error_route(
        tmp_path, monkeypatch, capsys):
    from unittest.mock import patch
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch("agentic_fx.loops.verify_backend.verify_backend") as verify:
        with pytest.raises(SystemExit) as exc:
            main(["check", "backend", "--backend", "local", "--json"])
    assert exc.value.code == 2
    verify.assert_not_called()
    err = capsys.readouterr().err
    assert "unrecognized arguments: --json" in err
    assert _PARENT_OPTIONS_MESSAGE not in err


@pytest.mark.parametrize("argv", [
    ["check", "backend", "--backend", "invalid"],
    ["check", "backend", "--backend", "local", "--provider", "invalid"],
    ["check", "backend", "--backend", "codex", "--provider", "other"],
    ["check", "backend", "--backend", ""],
])
def test_check_backend_rejects_invalid_values_before_any_round_trip(
        tmp_path, monkeypatch, capsys, argv):
    from unittest.mock import patch
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    before = tree_snapshot(tmp_path)
    with patch("agentic_fx.loops.verify_backend.verify_backend") as verify:
        with pytest.raises(SystemExit) as exc:
            main(argv)
    assert exc.value.code == 2
    verify.assert_not_called()
    assert "invalid choice" in capsys.readouterr().err
    assert tree_snapshot(tmp_path) == before


@pytest.mark.parametrize("initialized", [False, True])
def test_check_backend_leaves_the_root_tree_untouched_and_creates_no_database(
        tmp_path, monkeypatch, capsys, initialized):
    from unittest.mock import patch
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    if initialized:
        StateStore(tmp_path / "data" / "state" / "app_state.json").save(
            replace(StateStore(tmp_path / "data" / "state" / "app_state.json").load(),
                    initialized=True))
    before = tree_snapshot(tmp_path)
    with patch("agentic_fx.loops.verify_backend.verify_backend") as verify:
        verify.return_value = _ok_result()
        assert main(["check", "backend", "--backend", "local"]) == 0
    assert verify.call_count == 1
    assert tree_snapshot(tmp_path) == before
    assert not (tmp_path / "data" / "agentic.db").exists()


@pytest.mark.parametrize("error", [
    OSError("tmp dir"), ValueError("backend launch"), KeyError("model"),
    sqlite3.OperationalError("database is locked")])
def test_check_backend_folds_expected_failures_into_rc1_without_a_traceback(
        tmp_path, monkeypatch, capsys, error):
    from unittest.mock import patch
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    before = tree_snapshot(tmp_path)
    with patch("agentic_fx.loops.verify_backend.verify_backend", side_effect=error):
        assert main(["check", "backend", "--backend", "local"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("エラー: ") and "Traceback" not in err
    assert err.count("\n") == 1
    assert tree_snapshot(tmp_path) == before


def test_check_backend_with_broken_settings_is_rc1_before_the_warning(tmp_path, monkeypatch, capsys):
    from unittest.mock import patch
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "settings.yaml").write_text("schema_version: [broken\n")
    with patch("agentic_fx.loops.verify_backend.verify_backend") as verify:
        assert main(["check", "backend", "--backend", "local"]) == 1
    verify.assert_not_called()
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith("エラー: ")


# --- [indicator-consumption-wiring] T3: CLI の依存解決 (A1'/A1'') ----------

from tests.fixtures import indicator_wiring as fx


def _cli_root_with_deployed_rsi_pullback(tmp_path):
    """配備済 (pinned) `rsi_pullback` + 承認済 `rsi` を持つ CLI root を作る。

    [indicator-consumption-wiring] T3 (逸脱、plan 未記載): 本ファイルの
    他の `--plugin` CLI テスト (`test_cli_backtest_run_plugin_records_
    strategy_scope` 等) は `_install_settings(tmp_path)` + `patch(
    "agentic_fx.backtest.cli.ensure_initialized")` を必ず対にしている
    (config/settings.yaml が無い・`state.initialized` が False だと
    `dispatch` が `SystemExit(2)` で落ちる)。plan の Step 3-4a コード片は
    これを書いておらず、実測で `SystemExit: 2` になった (verify に必須)。
    このファイルの既存規約に合わせ、ここで `_install_settings` を呼ぶ。"""
    from agentic_fx.plugin.loader import content_hash
    from agentic_fx.store import approvals
    from agentic_fx.store.db import connect, init_db
    root = tmp_path
    _install_settings(root)
    (root / "data").mkdir(parents=True, exist_ok=True)
    plugins = root / "plugins"
    plugins.mkdir(exist_ok=True)
    conn = connect(root / "data" / "agentic.db")
    init_db(conn)
    fx.seed_history(conn)
    fx.write_indicator(plugins, "rsi")
    hashes = fx.deploy_approved(conn, plugins, ["rsi"], now=fx.NOW)
    strat = fx.write_rsi_pullback(plugins, pins={"rsi": hashes["rsi"]})
    aid = approvals.create(conn, "plugin",
                           {"name": "rsi_pullback", "kind": "strategy",
                            "content_hash": content_hash(strat)}, fx.NOW)
    approvals.apply_decision(conn, aid, status="approved", decided_by="t",
                             now=fx.NOW)
    conn.commit()
    conn.close()
    return root


def test_cli_backtest_run_plugin_with_dependency(tmp_path, capsys, monkeypatch):
    """A1': rc=0、`scope='human_custom'` 行 1 本。承認行を消しても走る
    (手元評価は承認不要という既存契約の維持)。"""
    from agentic_fx.store.db import connect
    root = _cli_root_with_deployed_rsi_pullback(tmp_path)
    monkeypatch.chdir(root)
    with patch("agentic_fx.backtest.cli.ensure_initialized"):
        rc = main(["backtest", "run", "--plugin", "rsi_pullback",
                   "--symbol", "USDJPY", "--source", "dukascopy",
                   "--base-interval", "5m",
                   "--from", "2025-12-01", "--to", "2026-01-01"])
    assert rc == 0
    conn = connect(root / "data" / "agentic.db")
    rows = conn.execute(
        "SELECT scope, plugin_ref FROM backtest_runs").fetchall()
    assert [(r["scope"], r["plugin_ref"]) for r in rows] == \
        [("human_custom", "plugins/rsi_pullback")]
    conn.execute("DELETE FROM approval_requests "
                 "WHERE json_extract(payload_json,'$.name')='rsi_pullback'")
    conn.commit()
    conn.close()
    with patch("agentic_fx.backtest.cli.ensure_initialized"):
        assert main(["backtest", "run", "--plugin", "rsi_pullback",
                     "--symbol", "USDJPY", "--source", "dukascopy",
                     "--base-interval", "5m",
                     "--from", "2025-12-01", "--to", "2026-01-01"]) == 0


def _redeploy_rsi_variant(root: Path, mutate) -> None:
    """配備済 `rsi` を削除し、`mutate` を当てた実体で配備し直す。

    `.versions/<name>/<artifact_hash>` の中身を直接書き換えると
    `loader.py:342-353` の artifact_hash 照合で discover ごと落ち、
    reason が常に `not_found` になってしまう (= `not_indicator` /
    `over_max_bars_limit` を観測できない)。よって**正規の配備手順を
    もう一度回す**。`rsi_pullback` の pin は古い `content_hash` のまま
    になるが、resolver は kind / outputs / max_bars を pin より先に
    見るので観測したい reason が先に出る (Step 1-4c の順序)。"""
    import shutil

    import yaml

    from agentic_fx.store.db import connect
    from tests.fixtures import indicator_wiring as fx
    conn = connect(root / "data" / "agentic.db")
    conn.execute("DELETE FROM approval_requests "
                 "WHERE json_extract(payload_json,'$.name')='rsi'")
    conn.commit()
    plugins = root / "plugins"
    link = plugins / "rsi"
    version_dir = link.resolve()
    link.unlink()
    shutil.rmtree(version_dir)
    d = fx.write_indicator(plugins, "rsi")
    cfg = yaml.safe_load((d / "config.yaml").read_text(encoding="utf-8"))
    mutate(cfg, d)
    (d / "config.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
    fx.deploy_approved(conn, plugins, ["rsi"], now=fx.NOW)
    conn.close()


@pytest.mark.parametrize("break_it,alias,reason", [
    ("delete_indicator", "rsi", "not_found"),
    ("kind_swap", "rsi", "not_indicator"),
    ("max_bars", "rsi", "over_max_bars_limit"),
])
def test_cli_backtest_run_plugin_unresolved(tmp_path, capsys, monkeypatch,
                                            break_it, alias, reason):
    """A1'': rc=1、stderr が固定 1 行、backtest_runs 行数不変、traceback なし。"""
    import yaml

    from agentic_fx.store.db import connect
    root = _cli_root_with_deployed_rsi_pullback(tmp_path)
    monkeypatch.chdir(root)
    conn = connect(root / "data" / "agentic.db")
    before = conn.execute("SELECT COUNT(*) FROM backtest_runs").fetchone()[0]
    conn.close()
    plugins = root / "plugins"
    if break_it == "delete_indicator":
        conn2 = connect(root / "data" / "agentic.db")
        conn2.execute("DELETE FROM approval_requests "
                      "WHERE json_extract(payload_json,'$.name')='rsi'")
        conn2.commit()
        conn2.close()
    elif break_it == "kind_swap":
        def mutate(cfg, d):
            cfg.pop("outputs")
            cfg.update({"kind": "signal", "timeframe": "1h",
                        "pairs": ["USDJPY"]})
            (d / "plugin.py").write_text(
                "def detect(df, params):\n    return []\n")
        _redeploy_rsi_variant(root, mutate)
    else:
        def mutate(cfg, d):
            cfg["max_bars"] = 100000
        _redeploy_rsi_variant(root, mutate)

    with patch("agentic_fx.backtest.cli.ensure_initialized"):
        rc = main(["backtest", "run", "--plugin", "rsi_pullback",
                   "--symbol", "USDJPY", "--source", "dukascopy",
                   "--base-interval", "5m",
                   "--from", "2025-12-01", "--to", "2026-01-01"])
    assert rc == 1
    captured = capsys.readouterr()
    assert captured.err.strip().splitlines()[-1] == \
        f"indicator_unresolved:{alias}:{reason}"
    assert "Traceback" not in captured.err
    conn3 = connect(root / "data" / "agentic.db")
    assert conn3.execute(
        "SELECT COUNT(*) FROM backtest_runs").fetchone()[0] == before
    conn3.close()


# --- [indicator-consumption-wiring] T3 Step 3-5: afx plugin lock ----------

def test_plugin_lock_writes_pins_and_prints_diff(tmp_path, capsys, monkeypatch):
    """P1 (人間 CLI): pin を書き、content_hash が変わり、書き換え後も
    discover を通る。差分を表示する。"""
    from agentic_fx.plugin.loader import content_hash, discover_one_with_reason
    root = _cli_root_with_deployed_rsi_pullback(tmp_path)
    monkeypatch.chdir(root)
    human = root / "plugins" / "_human"
    fx.write_rsi_pullback(human, pins=None)     # unpinned な候補
    before = content_hash(human / "rsi_pullback")

    with patch("agentic_fx.backtest.cli.ensure_initialized"):
        rc = main(["plugin", "lock", "--from", "_human", "rsi_pullback"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "rsi" in out and "pin" in out
    meta, reason = discover_one_with_reason(human / "rsi_pullback", "rsi_pullback")
    assert reason is None
    assert meta.indicators[0].pin is not None
    assert content_hash(human / "rsi_pullback") != before
    # 2 回目は no-op (内容が変わらない)
    after_first = (human / "rsi_pullback" / "config.yaml").read_text()
    with patch("agentic_fx.backtest.cli.ensure_initialized"):
        assert main(["plugin", "lock", "--from", "_human",
                    "rsi_pullback"]) == 0
    assert (human / "rsi_pullback" / "config.yaml").read_text() == after_first


def test_plugin_lock_without_from_is_refused(tmp_path, capsys, monkeypatch):
    root = _cli_root_with_deployed_rsi_pullback(tmp_path)
    monkeypatch.chdir(root)
    with patch("agentic_fx.backtest.cli.ensure_initialized"):
        assert main(["plugin", "lock", "rsi_pullback"]) == 1
    assert "--from _human" in capsys.readouterr().err


def test_plugin_lock_overwrites_stale_pin(tmp_path, monkeypatch):
    from agentic_fx.plugin.loader import discover_one_with_reason
    root = _cli_root_with_deployed_rsi_pullback(tmp_path)
    monkeypatch.chdir(root)
    human = root / "plugins" / "_human"
    fx.write_rsi_pullback(human, pins={"rsi": "a" * 64})
    with patch("agentic_fx.backtest.cli.ensure_initialized"):
        assert main(["plugin", "lock", "--from", "_human",
                    "rsi_pullback"]) == 0
    meta, _ = discover_one_with_reason(human / "rsi_pullback", "rsi_pullback")
    assert meta.indicators[0].pin != "a" * 64


def test_plugin_lock_reports_content_hash_disagreement_without_assert(
        tmp_path, capsys, monkeypatch):
    """1 周目 ローカル LLM (c15 ornith Important、指揮者裁定 2026-09-18 (6)):
    `afx plugin lock` の lock 後整合も **`assert` ではなく明示チェック**。

    `lock_config` が返す `new_hash` と `discover_one_with_reason` の再取得値は
    どちらも書き込み後の disk を独立に読むので、食い違い = 書き込みと再読取の
    あいだに何かが起きた (TOCTOU) ということ。ここは以前 `assert` だったが、
    `assert` は `python -O` で**消える**ため防御に数えられなかった
    (`lock_staging_deps` 側と同一の不変条件 — そちらは `c5177ee` で是正済)。

    **`AssertionError` に依存していないこと**を観測するために、
    `pytest.raises` ではなく「rc == 1 と stderr の文言」で判定する:
    `assert` 実装ではここまで到達せず `AssertionError` が送出されて
    テストが error になる (= `-O` 下では素通りする実装だと分かる形)。
    """
    from agentic_fx.plugin import loader as plugin_loader
    import dataclasses
    root = _cli_root_with_deployed_rsi_pullback(tmp_path)
    monkeypatch.chdir(root)
    human = root / "plugins" / "_human"
    d = fx.write_rsi_pullback(human, pins=None)
    before = (d / "config.yaml").read_text(encoding="utf-8")

    real = plugin_loader.discover_one_with_reason
    calls = {"n": 0}

    def _skew_hash_after_lock(plugin_dir, name):
        calls["n"] += 1
        meta, reason = real(plugin_dir, name)
        if calls["n"] >= 2 and meta is not None:
            meta = dataclasses.replace(meta, content_hash="f" * 64)
        return meta, reason

    monkeypatch.setattr("agentic_fx.backtest.cli.plugin_loader"
                        ".discover_one_with_reason", _skew_hash_after_lock)
    with patch("agentic_fx.backtest.cli.ensure_initialized"):
        rc = main(["plugin", "lock", "--from", "_human", "rsi_pullback"])

    assert rc == 1
    err = capsys.readouterr().err
    assert "ロック後の content_hash が食い違います" in err
    assert "f" * 64 in err and "元に戻してください" in err
    # `_human` は人間所有領域なので自動では書き戻さない (直前の
    # `relocked is None` 分岐と同じ作法 — 人間に委ねる)。
    assert (d / "config.yaml").read_text(encoding="utf-8") != before


def test_plugin_lock_reports_unresolvable_dependency(tmp_path, capsys, monkeypatch):
    import yaml
    root = _cli_root_with_deployed_rsi_pullback(tmp_path)
    monkeypatch.chdir(root)
    human = root / "plugins" / "_human"
    d = fx.write_rsi_pullback(human, pins=None)
    cfg = yaml.safe_load((d / "config.yaml").read_text())
    cfg["indicators"]["rsi"]["plugin"] = "nope"
    (d / "config.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
    with patch("agentic_fx.backtest.cli.ensure_initialized"):
        assert main(["plugin", "lock", "--from", "_human",
                    "rsi_pullback"]) == 1
    assert capsys.readouterr().err.strip().splitlines()[-1] == \
        "indicator_unresolved:rsi:not_found"


def test_plugin_materialize_containment_error_is_rc1_message(tmp_path, monkeypatch, capsys):
    """[switch-ops-hardening] AC-11: `materialize_plugin` の containment 拒否
    (`ValueError`) は `_plugin_materialize` の中で処理され、rc=1 と
    `エラー: ` の 1 行になる (外側の包括 catch に落ちない)。"""
    import argparse as _argparse

    from agentic_fx.backtest import cli as _cli
    from agentic_fx.plugin import switch as _switch

    def _boom(root, name):
        raise ValueError(
            "materialize_plugin: live symlink target escapes plugins_root: /x")

    monkeypatch.setattr(_switch, "materialize_plugin", _boom)
    rc = _cli._plugin_materialize(
        None, None, _argparse.Namespace(name="sma"), tmp_path)

    assert rc == 1
    err = capsys.readouterr().err
    assert err.startswith("エラー: ")
    assert "escapes plugins_root" in err


def test_plugin_materialize_os_error_subclass_is_rc1_message(tmp_path, monkeypatch, capsys):
    """1 周目トリアージ T-04 = S0-03: `_plugin_materialize` の except タプル
    `(FileExistsError, FileNotFoundError, OSError, ValueError)` から
    `OSError` を外しても、上の `test_plugin_materialize_containment_error_
    is_rc1_message` (`ValueError` 注入) は green のまま通る — `OSError` の
    他のサブクラス (`FileExistsError`/`FileNotFoundError` 以外、例えば
    `PermissionError`) を注入する負例が無かった (段 0 pin 済 S0-03)。"""
    import argparse as _argparse

    from agentic_fx.backtest import cli as _cli
    from agentic_fx.plugin import switch as _switch

    def _boom(root, name):
        raise PermissionError("materialize_plugin: permission denied")

    monkeypatch.setattr(_switch, "materialize_plugin", _boom)
    rc = _cli._plugin_materialize(
        None, None, _argparse.Namespace(name="sma"), tmp_path)

    assert rc == 1
    err = capsys.readouterr().err
    assert err.startswith("エラー: ")
    assert "permission denied" in err


def test_plugin_bless_after_switch_runtime_error_has_recovery_hint(
        tmp_path, monkeypatch, capsys):
    import argparse as _argparse

    from agentic_fx.backtest import cli as _cli
    from agentic_fx.plugin import switch as _switch

    def _boom(*args, **kwargs):
        raise _switch.LiveHashMismatchAfterSwitchError(
            "plugin 'x': live content_hash mismatch after switch (...)")

    monkeypatch.setattr(_switch, "bless_candidate", _boom)
    rc = _cli._plugin_bless(
        None, None, _argparse.Namespace(name="x", from_kind="_human"), tmp_path)

    assert rc == 1
    captured = capsys.readouterr()
    assert "エラー:" in captured.err
    assert "live content_hash mismatch after switch (...)" in captured.err
    assert "afx ctl --as approver approval retry <id>" in captured.err
    assert "afx ctl approval show <id>" in captured.err
    assert "afx ctl --as approver reject <id>" in captured.err
    assert ".versions/" in captured.err
    assert "対話シェル" not in captured.err and "afx>" not in captured.err
    assert "fsck" not in captured.err
    assert "approval id=" not in captured.out
    assert "Traceback" not in captured.err


def test_plugin_bless_version_runtime_error_has_version_dir_hint(
        tmp_path, monkeypatch, capsys):
    import argparse as _argparse

    from agentic_fx.backtest import cli as _cli
    from agentic_fx.plugin import switch as _switch

    def _boom(*args, **kwargs):
        raise _switch.VersionHashMismatchError(
            "plugin 'x': version content_hash mismatch")

    monkeypatch.setattr(_switch, "bless_candidate", _boom)
    rc = _cli._plugin_bless(
        None, None, _argparse.Namespace(name="x", from_kind="_human"), tmp_path)

    assert rc == 1
    captured = capsys.readouterr()
    assert "エラー:" in captured.err
    assert "plugin 'x': version content_hash mismatch" in captured.err
    assert "afx ctl --as approver approval retry <id>" in captured.err
    assert "afx ctl approval show <id>" in captured.err
    assert "afx ctl --as approver reject <id>" in captured.err
    assert ".versions/" in captured.err
    assert "対話シェル" not in captured.err and "afx>" not in captured.err
    assert "fsck" not in captured.err
    assert "approval id=" not in captured.out
    assert "Traceback" not in captured.err


def test_plugin_bless_history_git_error_has_fsck_hint(
        tmp_path, monkeypatch, capsys):
    import argparse as _argparse

    from agentic_fx.backtest import cli as _cli
    from agentic_fx.plugin import history_git as _history_git
    from agentic_fx.plugin import switch as _switch

    def _boom(*args, **kwargs):
        raise _history_git.HistoryGitError("plugins/.history.git: damaged")

    monkeypatch.setattr(_switch, "bless_candidate", _boom)
    rc = _cli._plugin_bless(
        None, None, _argparse.Namespace(name="x", from_kind="_human"), tmp_path)

    assert rc == 1
    captured = capsys.readouterr()
    assert "エラー:" in captured.err
    assert "plugins/.history.git: damaged" in captured.err
    assert "afx ctl approval list" in captured.err
    assert "afx ctl --as approver approval retry <id>" in captured.err
    assert "対話シェル" not in captured.err and "afx>" not in captured.err
    assert "fsck" in captured.err
    assert ".versions/" not in captured.err
    assert "approval id=" not in captured.out
    assert "Traceback" not in captured.err


def test_plugin_bless_base_runtime_error_propagates(tmp_path, monkeypatch):
    import argparse as _argparse

    from agentic_fx.backtest import cli as _cli
    from agentic_fx.plugin import switch as _switch

    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(_switch, "bless_candidate", _boom)
    with pytest.raises(RuntimeError, match="boom"):
        _cli._plugin_bless(
            None, None, _argparse.Namespace(name="x", from_kind="_human"), tmp_path)


def _cli_root_for_plugin_commands(tmp_path: Path) -> Path:
    """`afx plugin ...` が要求する tmp root
    (`tests/plugin/test_indicator_initial_set.py::_cli_env` と同じ作り —
    `ensure_initialized` / `config/settings.yaml` / `data/agentic.db`)。"""
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    shutil.copy(_REPO_ROOT / "config" / "settings.yaml.example",
               tmp_path / "config" / "settings.yaml")
    (tmp_path / "data" / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "logs").mkdir(exist_ok=True)
    (tmp_path / "plugins" / "_human").mkdir(parents=True, exist_ok=True)
    StateStore(tmp_path / "data" / "state" / "app_state.json").update(
        initialized=True)
    conn = connect(tmp_path / "data" / "agentic.db")
    init_db(conn)
    conn.close()
    return tmp_path


def test_plugin_retire_unresolved_journal_is_rc1_with_next_step(
        tmp_path, monkeypatch, capsys):
    """[switch-ops-hardening] T12 / AC-18: `afx plugin retire <name>` が
    未終端の切替ジャーナルで拒否されるとき、`_plugin_bless` (AC-10) と
    **同じ 2 行目の案内**を出す (`approval list` → `approval retry`)。
    `retire_plugin` は未終端ジャーナルの確認を live の実在確認より**先**に
    行う (`switch.py:1842-1851`) ので、live (`plugins/sma`) を用意しなくても
    この経路に到達できる。"""
    from agentic_fx.plugin import switch as _switch

    root = _cli_root_for_plugin_commands(tmp_path)
    monkeypatch.chdir(root)
    conn = connect(root / "data" / "agentic.db")
    try:
        _switch.begin_switch_journal(
            conn, kind="approve", approval_id=1, name="sma",
            old_kind="symlink", old_target=f".versions/sma/{'a' * 64}",
            new_target=f".versions/sma/{'b' * 64}",
            switch_required=True, actor="human",
            now=datetime(2026, 9, 20, 0, 0, tzinfo=timezone.utc), commit=True)
        journal_row = _switch.journal_store.get_open_by_name(conn, "sma")
    finally:
        conn.close()
    assert journal_row is not None

    rc = main(["plugin", "retire", "sma"])

    assert rc == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err, err
    assert f"op_id={journal_row['op_id']}" in err, err
    assert "approval list" in err, err
    assert "approval retry" in err, err
    # bless (AC-10) と同じ 2 行目であることを逐語一致で確認する
    # (片方だけ変わる drift を殺す)。
    second_line = err.splitlines()[1]
    assert second_line == (
        "  収束手順: `afx ctl approval list` → "
        "`afx ctl --as approver approval retry <approval_id>`"), second_line


def test_plugin_retire_value_error_is_rc1_without_next_step(
        tmp_path, monkeypatch, capsys):
    """[switch-ops-hardening] T12: `except` を 2 節に割っても
    `(ValueError, OSError)` 側の捕捉集合と表示は不変であることの pin
    (節を割っただけで新しい握りつぶしを作らないことの観測)。live が
    symlink のとき `retire_plugin` は `ValueError` を投げる
    (`switch.py:1849-1851`) — この経路には「次の 1 手」が付かない。"""
    root = _cli_root_for_plugin_commands(tmp_path)
    monkeypatch.chdir(root)
    (root / "plugins" / ".versions" / "sma" / ("a" * 64)).mkdir(parents=True)
    live = root / "plugins" / "sma"
    live.symlink_to(f".versions/sma/{'a' * 64}")

    rc = main(["plugin", "retire", "sma"])

    assert rc == 1
    err = capsys.readouterr().err
    assert err.strip() == (
        "エラー: plugins/sma is not a canonical verified symlink (code=invalid_request)")
    assert "approval list" not in err
    assert "approval retry" not in err


def _open_deploy_op_error():
    from agentic_fx.plugin import switch as _switch
    return _switch.OpenDeployOpError(
        "plugin 'sma' has open deploy op op_id=7 blocking bless")


def _assert_deploy_op_hint(capsys):
    captured = capsys.readouterr()
    assert "op_id=7" in captured.err
    assert "配備操作が未完です" in captured.err
    assert "approval retry" not in captured.err
    assert "Traceback" not in captured.err


def test_plugin_bless_open_deploy_op_has_deploy_op_hint(tmp_path, monkeypatch, capsys):
    import argparse as _argparse

    from agentic_fx.backtest import cli as _cli
    from agentic_fx.plugin import switch as _switch

    def _boom(*args, **kwargs):
        raise _open_deploy_op_error()

    monkeypatch.setattr(_switch, "bless_candidate", _boom)
    rc = _cli._plugin_bless(
        None, None, _argparse.Namespace(name="sma", from_kind="_human"), tmp_path)
    assert rc == 1
    _assert_deploy_op_hint(capsys)


def test_plugin_retire_open_deploy_op_has_deploy_op_hint(tmp_path, monkeypatch, capsys):
    import argparse as _argparse

    from agentic_fx.backtest import plugin_deploy_cli as _cli
    from agentic_fx.plugin import deploy_retire as _retire

    def _boom(*args, **kwargs):
        raise _open_deploy_op_error()

    monkeypatch.setattr(_retire, "retire_plugin", _boom)
    rc = _cli.plugin_retire(None, None, _argparse.Namespace(name="sma"), tmp_path)
    assert rc == 1
    _assert_deploy_op_hint(capsys)


def _retire_plain_root(tmp_path, monkeypatch):
    root = _cli_root_for_plugin_commands(tmp_path)
    monkeypatch.chdir(root)
    return root


def test_plugin_retire_dependents_blocked_is_rc1_with_dependents(
        tmp_path, monkeypatch, capsys):
    from agentic_fx.plugin import deploy_retire as _retire

    root = _retire_plain_root(tmp_path, monkeypatch)
    monkeypatch.setattr(
        _retire, "retire_plugin",
        lambda *a, **k: _retire.RetireOutcome(
            "dependents_blocked", "sma", dependents=(("strat", "fast", "unpinned"),)))

    rc = main(["plugin", "retire", "sma"])

    assert rc == 1
    captured = capsys.readouterr()
    assert "dependents_blocked" in captured.err and "strat" in captured.err
    assert "retire しました" not in captured.out
    assert root.exists()


def test_plugin_retire_needs_retry_is_rc1_with_fail_reason(
        tmp_path, monkeypatch, capsys):
    from agentic_fx.plugin import deploy_retire as _retire
    from agentic_fx.store import plugin_deploy_ops as _store

    root = _retire_plain_root(tmp_path, monkeypatch)
    conn = connect(root / "data" / "agentic.db")
    try:
        op_id = _store.insert_intent(
            conn, op_kind="retire_plain", name="sma", from_kind="plain",
            to_kind="retired", from_target=None, to_target=None,
            retired_path="_retired/sma-x-1", subject_content_hash=None,
            subject_artifact_hash=None, target_content_hash=None,
            target_artifact_hash=None, approval_id=None, force=False, revoke=False,
            revoke_row_id=None, actor="human_cli",
            now=datetime(2026, 10, 16, tzinfo=timezone.utc), commit=True)
        _store.set_phase(conn, op_id, "needs_retry",
                         now=datetime(2026, 10, 16, tzinfo=timezone.utc),
                         fail_reason="syscall_failed")
    finally:
        conn.close()
    monkeypatch.setattr(
        _retire, "retire_plugin",
        lambda *a, **k: _retire.RetireOutcome(
            "needs_retry", "sma", op_id, "_retired/sma-x-1"))

    rc = main(["plugin", "retire", "sma"])

    assert rc == 1
    err = capsys.readouterr().err
    assert "needs_retry" in err and "syscall_failed" in err and "_retired/sma-x-1" in err


def test_plugin_retire_refused_prints_the_reason_on_stderr(
        tmp_path, monkeypatch, capsys):
    from agentic_fx.plugin import deploy_retire as _retire

    _retire_plain_root(tmp_path, monkeypatch)
    monkeypatch.setattr(
        _retire, "retire_plugin",
        lambda *a, **k: _retire.RetireOutcome(
            "refused", "sma", reason="cannot use existing destination _retired/sma-x-1"))

    rc = main(["plugin", "retire", "sma"])

    assert rc == 1
    err = capsys.readouterr().err
    assert "refused" in err and "cannot use existing destination _retired/sma-x-1" in err


def test_plugin_retire_dry_run_is_rc0_and_does_not_claim_retired(
        tmp_path, monkeypatch, capsys):
    from agentic_fx.plugin import deploy_retire as _retire

    _retire_plain_root(tmp_path, monkeypatch)
    monkeypatch.setattr(
        _retire, "retire_plugin",
        lambda *a, **k: _retire.RetireOutcome("dry_run", "sma", cascade_strategies=("s",)))

    rc = main(["plugin", "retire", "sma", "--dry-run"])

    out = capsys.readouterr().out
    assert rc == 0 and "dry-run" in out and "retire しました" not in out


def test_cli_backtest_run_plugin_refuses_a_reference_without_any_history(
        tmp_path, capsys, monkeypatch):
    """The main pair has history, the declared reference has none: rc!=0, fixed
    stderr line, no replay, no run row."""
    from pathlib import Path as _P

    from agentic_fx.plugin.resolve import ResolvedIndicatorSet
    from agentic_fx.store.db import connect
    from tests.plugin.test_signal_producer_reference import _item
    root = _cli_root_with_deployed_rsi_pullback(tmp_path)
    monkeypatch.chdir(root)
    resolved = ResolvedIndicatorSet(inventory_root=_P("/nonexistent"),
                                    items=(_item(),), all_pinned=True)
    monkeypatch.setattr(cli, "resolve_indicator_deps", lambda *a, **k: resolved)
    replay, saved = MagicMock(), MagicMock()
    monkeypatch.setattr(cli, "run_replay", replay)
    monkeypatch.setattr(cli.backtest_runs, "save_human_run", saved)
    with patch("agentic_fx.backtest.cli.ensure_initialized"):
        rc = main(["backtest", "run", "--plugin", "rsi_pullback",
                   "--symbol", "USDJPY", "--source", "dukascopy",
                   "--base-interval", "5m",
                   "--from", "2025-12-01", "--to", "2026-01-01"])
    assert rc != 0
    err = capsys.readouterr().err
    assert err.strip().splitlines()[-1] == "reference_history_missing(JP225, 1h, no_rows)"
    replay.assert_not_called()
    saved.assert_not_called()
    conn = connect(root / "data" / "agentic.db")
    assert conn.execute("SELECT COUNT(*) FROM backtest_runs").fetchone()[0] == 0
    conn.close()


def _repair_args(root, **kw):
    import argparse
    base = dict(command="history", history_command="repair-time", apply=False,
                out=root / "plan.json", plan=None, confirm=None, indicator_pending="keep")
    base.update(kw)
    return argparse.Namespace(**base)


def _repair_root(tmp_path, monkeypatch):
    root = tmp_path
    (root / "data").mkdir()
    _install_settings(root)
    db_path = root / "data" / "agentic.db"
    conn = connect(db_path)
    init_db(conn)
    conn.close()
    monkeypatch.setattr(cli, "ensure_initialized", lambda _root: None)
    return root, db_path


@pytest.mark.parametrize("name", ["agentic.db", "agentic.db-wal", "agentic.db-shm",
                                  "agentic.db.time-repair.manifest.json"])
def test_repair_plan_output_never_lands_on_the_database(tmp_path, monkeypatch, name):
    from agentic_fx.backtest import time_repair
    root, db_path = _repair_root(tmp_path, monkeypatch)
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    monkeypatch.setattr(time_repair, "build_plan",
                        lambda *a, **k: pytest.fail("plan built before the output path was checked"))
    assert cli.dispatch(_repair_args(root, out=root / "data" / name), root) == 2
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before


def test_repair_plan_output_does_not_overwrite_an_existing_file(tmp_path, monkeypatch):
    from agentic_fx.backtest import time_repair
    root, _db = _repair_root(tmp_path, monkeypatch)
    existing = root / "plan.json"
    existing.write_text("keep me")
    monkeypatch.setattr(time_repair, "build_plan", lambda *a, **k: {"plan_hash": "h", "targets": {}})
    assert cli.dispatch(_repair_args(root, out=existing), root) == 2
    assert existing.read_text() == "keep me"


def test_repair_dry_run_requires_a_bridge_url(tmp_path, monkeypatch):
    from agentic_fx.backtest import time_repair
    root, _db = _repair_root(tmp_path, monkeypatch)
    real_load = cli.load_settings
    def no_bridge(*a, **k):
        s = real_load(*a, **k)
        s.datafeed.mt5.bridge_url = ""
        return s
    monkeypatch.setattr(cli, "load_settings", no_bridge)
    monkeypatch.setattr(time_repair, "build_plan", lambda *a, **k: pytest.fail("plan built without a bridge"))
    assert cli.dispatch(_repair_args(root), root) == 1


def test_repair_apply_refuses_a_plan_without_bridge_verification(tmp_path):
    import argparse
    root = tmp_path
    (root / "data").mkdir()
    plan_path = root / "plan.json"
    plan_path.write_text(json.dumps({"plan_hash": "p", "bridge_check": None}))
    args = argparse.Namespace(apply=True, out=None, plan=plan_path, confirm="p")
    from agentic_fx.backtest import time_repair
    with pytest.raises(time_repair.RepairError) as err:
        cli._history_repair_time(None, args, root, None)
    assert err.value.exit_code == 4


def test_history_import_rejects_fill_spread_for_dukascopy(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch('agentic_fx.backtest.cli.ensure_initialized'), patch('agentic_fx.backtest.cli.import_dukascopy') as imp:
        rc = main(['history', 'import', '--source', 'dukascopy', '--fill-spread', '--symbol', 'USDJPY', '--from', '2026-07-01', '--to', '2026-07-02'])
    assert rc == 1
    assert 'mt5' in capsys.readouterr().err
    imp.assert_not_called()


def test_history_import_fill_spread_reports_counts_and_forwards_flag(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    with patch('agentic_fx.backtest.cli.ensure_initialized'), patch('agentic_fx.backtest.cli.import_mt5', return_value=_series(spread_filled=2)) as imp:
        rc = main(['history', 'import', '--source', 'mt5', '--fill-spread', '--symbol', 'USDJPY', '--from', '2026-07-01', '--to', '2026-07-02'])
    assert rc == 0
    assert imp.call_args.kwargs['fill_spread'] is True
    assert 'spread 補完=2 空のまま=0' in capsys.readouterr().out


def test_history_import_fill_spread_reports_empty_effective_interval(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    monkeypatch.setattr(cli, '_utc_now', lambda: datetime(2026, 7, 1, tzinfo=timezone.utc))
    with patch('agentic_fx.backtest.cli.ensure_initialized'), patch('agentic_fx.backtest.cli.import_mt5') as imp:
        rc = main(['history', 'import', '--source', 'mt5', '--fill-spread', '--symbol', 'USDJPY', '--from', '2026-07-02', '--to', '2026-07-03'])
    assert rc == 0
    assert 'spread 補完=0 空のまま=0' in capsys.readouterr().out
    imp.assert_not_called()


def test_fill_spread_lists_one_empty_range_across_the_weekend(tmp_path, monkeypatch, capsys):
    from agentic_fx.core import market_hours
    from agentic_fx.store import ohlcv as ohlcv_store

    monkeypatch.chdir(tmp_path)
    _install_settings(tmp_path)
    width = timedelta(minutes=5)
    close = market_hours.next_rollover(datetime(2026, 7, 3, 12, tzinfo=timezone.utc))
    reopen = market_hours.next_expected_trading_time(close - width, width)
    hole = reopen + 3 * width                       # 開場中の欠けは別の区間
    times = [close - width, reopen, reopen + width, hole]

    def fake_import(conn, *a, **k):
        ohlcv_store.import_history_bars(
            conn, [("USDJPY", "5m", t.isoformat(), 1.0, 1.0, 1.0, 1.0, 1.0, None) for t in times],
            source="mt5")
        return _series(inserted=len(times))

    with patch("agentic_fx.backtest.cli.ensure_initialized"), \
         patch("agentic_fx.backtest.cli.import_mt5", side_effect=fake_import):
        rc = main(["history", "import", "--source", "mt5", "--fill-spread", "--interval", "5m",
                   "--symbol", "USDJPY", "--from", "2026-07-03", "--to", "2026-07-07"])
    assert rc == 0
    ranges = [line for line in capsys.readouterr().out.splitlines() if line.startswith("空の区間")]
    assert ranges == [
        f"空の区間 [{times[0].isoformat()}, {(reopen + 2 * width).isoformat()})",
        f"空の区間 [{hole.isoformat()}, {(hole + width).isoformat()})"]
