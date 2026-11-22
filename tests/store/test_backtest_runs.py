"""backtest_runs のテスト (プラン 6 Task 8)。

上書き節 C/D/E (task-8-brief.md, コントローラ照合 2026-08-01) の契約:
- save_harness_run: scope は in_sample/holdout_gate のみ、issued_by は
  'harness' 固定。save_human_run: scope 引数を持たない (TypeError で偽装
  不可)、issued_by='human_cli' / scope='human_custom' 固定。
- in_sample_view: scope='in_sample' AND issued_by='harness' のみ、
  period_start/period_end は返却列に含めない (遮断 1)。
- period/now は aware datetime 必須 (naive は ValueError)。
- tests/store/ には共有 conftest が無い規約 — ローカル _conn(tmp_path)。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest

from agentic_fx.store import backtest_runs
from agentic_fx.store.db import connect, init_db

from tests.backtest.factories import H, DATASET_1M


def _conn(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


def test_backtest_runs_issuer_and_view(tmp_path):
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
              period=(H, H), metrics={"trades": 0}, settings_hash="s",
              core_commit="c", initial_balance=1e6, now=H)
    backtest_runs.save_harness_run(conn, scope="in_sample", **kw)
    backtest_runs.save_harness_run(conn, scope="holdout_gate", **kw)
    backtest_runs.save_human_run(conn, **kw)     # scope は内部で human_custom 固定
    rows = backtest_runs.in_sample_view(conn)
    assert len(rows) == 1 and rows[0]["issued_by"] == "harness"
    assert {"period_start", "period_end"}.isdisjoint(rows[0].keys())  # 遮断 1
    assert rows[0]["base_interval"] == "1m"


def test_latest_in_sample_metrics_filters_by_dataset_interval(tmp_path):
    conn = _conn(tmp_path)
    common = dict(plugin_ref="p", content_hash="h", kind="strategy", pair="USDJPY",
                  timeframe="1h", source="dukascopy", period=(H, H),
                  settings_hash="s", core_commit="c", initial_balance=1.0, now=H)
    backtest_runs.save_harness_run(conn, scope="in_sample", base_interval="1m",
                                   metrics={"trades": 1}, **common)
    backtest_runs.save_harness_run(conn, scope="in_sample", base_interval="5m",
                                   metrics={"trades": 5}, **common)
    assert backtest_runs.latest_in_sample_metrics(
        conn, "h", pair="USDJPY", variant="candidate", source="dukascopy",
        base_interval="1m") == {"trades": 1}


def test_human_run_cannot_forge_in_sample(tmp_path):
    """human 面から in_sample を偽装できない (API 形状 + DB CHECK の二重)。"""
    conn = _conn(tmp_path)
    with pytest.raises(TypeError):
        backtest_runs.save_human_run(conn, scope="in_sample",
                                     plugin_ref="p", content_hash="h",
                                     kind="strategy", pair="USDJPY",
                                     timeframe="1h", source="dukascopy", base_interval="1m",
                                     period=(H, H), metrics={},
                                     settings_hash="s", core_commit="c",
                                     initial_balance=1e6, now=H)  # scope 引数を受けない
    with pytest.raises(sqlite3.IntegrityError):  # CHECK: 旧二値 'holdout' は不可
        conn.execute(
            "INSERT INTO backtest_runs (plugin_ref, content_hash, kind, pair,"
            " timeframe, source, period_start, period_end, scope, issued_by,"
            " metrics_json, settings_hash, core_commit, initial_balance,"
            " created_at) VALUES ('p','h','strategy','USDJPY','1h','dukascopy',"
            "'t','t','holdout','human_cli','{}','s','c',1,'t')")


def test_issued_by_check_rejects_unknown_value(tmp_path):
    conn = _conn(tmp_path)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO backtest_runs (plugin_ref, content_hash, kind, pair,"
            " timeframe, source, period_start, period_end, scope, issued_by,"
            " metrics_json, settings_hash, core_commit, initial_balance,"
            " created_at) VALUES ('p','h','strategy','USDJPY','1h','dukascopy',"
            "'t','t','in_sample','robot','{}','s','c',1,'t')")


def test_save_harness_run_rejects_human_custom_scope(tmp_path):
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
              period=(H, H), metrics={}, settings_hash="s",
              core_commit="c", initial_balance=1e6, now=H)
    with pytest.raises(ValueError):
        backtest_runs.save_harness_run(conn, scope="human_custom", **kw)


def test_in_sample_view_excludes_forged_issued_by_via_raw_insert(tmp_path):
    """scope='in_sample' の CHECK と issued_by='human_cli' の CHECK は
    独立に検査される (複合 CHECK ではない) — 生 INSERT で scope='in_sample'
    かつ issued_by='human_cli' の行を作れてしまう。この行を弾くのは
    save_* の API 形状ではなく in_sample_view の issued_by='harness' 条件
    (view 側の防御レイヤ)。"""
    conn = _conn(tmp_path)
    conn.execute(
        "INSERT INTO backtest_runs (plugin_ref, content_hash, kind, pair,"
        " timeframe, source, period_start, period_end, scope, issued_by,"
        " metrics_json, settings_hash, core_commit, initial_balance,"
        " created_at) VALUES ('p','h','strategy','USDJPY','1h','dukascopy',"
        "'t','t','in_sample','human_cli','{}','s','c',1,'t')")
    conn.commit()
    rows = backtest_runs.in_sample_view(conn)
    assert rows == []


def test_save_human_run_persists_human_custom_scope_and_issued_by(tmp_path):
    """save_human_run が実際に保存する行の scope/issued_by を検証する
    (シグネチャの TypeError テストだけでは、内部固定値が
    scope='in_sample' に化けても検出できない)。"""
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
              period=(H, H), metrics={}, settings_hash="s",
              core_commit="c", initial_balance=1e6, now=H)
    rowid = backtest_runs.save_human_run(conn, **kw)
    row = conn.execute(
        "SELECT scope, issued_by FROM backtest_runs WHERE id=?",
        (rowid,)).fetchone()
    assert (row["scope"], row["issued_by"]) == ("human_custom", "human_cli")


def test_in_sample_view_orders_by_created_at_then_id(tmp_path):
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
              period=(H, H), metrics={}, settings_hash="s",
              core_commit="c", initial_balance=1e6)
    later = datetime(2026, 7, 23, 12, 0, tzinfo=timezone.utc)
    id_later = backtest_runs.save_harness_run(conn, scope="in_sample", now=later, **kw)
    id_earlier = backtest_runs.save_harness_run(conn, scope="in_sample", now=H, **kw)
    rows = backtest_runs.in_sample_view(conn)
    assert [r["id"] for r in rows] == [id_earlier, id_later]


def test_in_sample_view_filters_by_pair(tmp_path):
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              timeframe="1h", source="dukascopy", base_interval="1m", period=(H, H),
              metrics={"trades": 0}, settings_hash="s", core_commit="c",
              initial_balance=1e6, now=H)
    backtest_runs.save_harness_run(conn, scope="in_sample", pair="USDJPY", **kw)
    backtest_runs.save_harness_run(conn, scope="in_sample", pair="EURUSD", **kw)
    rows = backtest_runs.in_sample_view(conn, pair="EURUSD")
    assert len(rows) == 1 and rows[0]["pair"] == "EURUSD"


def test_in_sample_view_expands_metrics_json(tmp_path):
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
              period=(H, H), metrics={"pf": 1.5, "trades": 40},
              settings_hash="s", core_commit="c", initial_balance=1e6, now=H)
    backtest_runs.save_harness_run(conn, scope="in_sample", **kw)
    rows = backtest_runs.in_sample_view(conn)
    assert rows[0]["metrics"] == {"pf": 1.5, "trades": 40}
    assert "metrics_json" not in rows[0]


def test_latest_in_sample_metrics_works_without_row_factory(tmp_path):
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="hash", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
              period=(H, H), metrics={"pf": 1.4, "trades": 12}, settings_hash="s",
              core_commit="c", initial_balance=1e6, now=H)
    backtest_runs.save_harness_run(conn, scope="in_sample", **kw)
    conn.row_factory = None

    result = backtest_runs.latest_in_sample_metrics(
        conn, "hash", pair="USDJPY", variant="candidate", source="dukascopy",
        base_interval="1m")

    assert result == {"pf": 1.4, "trades": 12}


def test_in_sample_view_whitelists_metric_keys_against_period_smuggling(tmp_path):
    """F1 (fix round 1, codex Important): metrics dict は save_harness_run
    の任意入力なので、"period_start"/"period_end" を metrics に混入すると
    列遮断 (holdout 遮断 1) を metrics_json 経由で密輸できてしまう。
    in_sample_view の白リスト濾過がそれを弾き、正規キーは残ることを検証。
    """
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
              period=(H, H),
              metrics={"trades": 40, "pf": 1.5,
                      "period_start": "2020-01-01T00:00:00+00:00",
                      "period_end": "2020-06-01T00:00:00+00:00"},
              settings_hash="s", core_commit="c", initial_balance=1e6, now=H)
    backtest_runs.save_harness_run(conn, scope="in_sample", **kw)
    rows = backtest_runs.in_sample_view(conn)
    assert {"period_start", "period_end"}.isdisjoint(rows[0]["metrics"].keys())
    assert rows[0]["metrics"]["trades"] == 40
    assert rows[0]["metrics"]["pf"] == 1.5


def test_in_sample_view_excludes_created_at(tmp_path):
    """F2 (最終レビュー codex I1): created_at は返却列に含めない —
    run_in_sample が保存する created_at (= now_norm, 分格子切り捨て済み) を
    改善ループが読めると、holdout_months (既定値/設定/コードから既知) と
    合わせて holdout_boundary(created_at, holdout_months) で period_end を
    分精度で完全復元できてしまう (遮断 1 の派生漏洩)。"""
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
              period=(H, H), metrics={"trades": 0}, settings_hash="s",
              core_commit="c", initial_balance=1e6, now=H)
    backtest_runs.save_harness_run(conn, scope="in_sample", **kw)
    rows = backtest_runs.in_sample_view(conn)
    assert "created_at" not in rows[0]


def test_naive_period_rejected(tmp_path):
    conn = _conn(tmp_path)
    naive = datetime(2026, 7, 22, 12, 0)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
              period=(naive, H), metrics={}, settings_hash="s",
              core_commit="c", initial_balance=1e6, now=H)
    with pytest.raises(ValueError):
        backtest_runs.save_harness_run(conn, scope="in_sample", **kw)


def test_naive_now_rejected(tmp_path):
    conn = _conn(tmp_path)
    naive = datetime(2026, 7, 22, 12, 0)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
              period=(H, H), metrics={}, settings_hash="s",
              core_commit="c", initial_balance=1e6, now=naive)
    with pytest.raises(ValueError):
        backtest_runs.save_harness_run(conn, scope="in_sample", **kw)


def test_reversed_period_rejected(tmp_path):
    """裁定 D3① (2026-08-24): `period[0] > period[1]` (期間逆転) を
    fail-closed で拒否する。`period[0] == period[1]` (既存テスト群が使う
    ゼロ幅期間) は引き続き許容する。"""
    from datetime import timedelta
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
              period=(H, H - timedelta(hours=1)), metrics={}, settings_hash="s",
              core_commit="c", initial_balance=1e6, now=H)
    with pytest.raises(ValueError, match="period"):
        backtest_runs.save_harness_run(conn, scope="in_sample", **kw)


def test_settings_snapshot_hash_stable_and_sensitive_to_risk(tmp_path):
    from agentic_fx.config import load_settings
    from pathlib import Path
    settings = load_settings(
        Path(__file__).resolve().parents[2] / "config" /
        "settings.yaml.example")
    h1 = backtest_runs.settings_snapshot_hash(settings)
    h2 = backtest_runs.settings_snapshot_hash(settings)
    assert h1 == h2 and isinstance(h1, str) and len(h1) == 64

    mutated = settings.model_copy(update={
        "risk": settings.risk.model_copy(
            update={"rr_min": settings.risk.rr_min + 1.0})})
    h3 = backtest_runs.settings_snapshot_hash(mutated)
    assert h3 != h1


def test_settings_snapshot_hash_sensitive_to_backtest_section():
    """F6 (fix round 1, sonnet M-1 killer): payload に backtest セクションが
    実際に含まれていること (backtest.initial_balance の変化でハッシュが
    変わること) を検証する — risk のみへの敏感性テストでは
    "backtest": ... の行を削除しても検出できない。"""
    from agentic_fx.config import load_settings
    from pathlib import Path
    settings = load_settings(
        Path(__file__).resolve().parents[2] / "config" /
        "settings.yaml.example")
    h1 = backtest_runs.settings_snapshot_hash(settings)

    mutated = settings.model_copy(update={
        "backtest": settings.backtest.model_copy(
            update={"initial_balance":
                    settings.backtest.initial_balance + 1.0})})
    h2 = backtest_runs.settings_snapshot_hash(mutated)
    assert h2 != h1


def test_core_commit_success(monkeypatch):
    class _Result:
        returncode = 0
        stdout = "abc123\n"

    def _fake_run(*args, **kwargs):
        return _Result()

    monkeypatch.setattr(backtest_runs.subprocess, "run", _fake_run)
    assert backtest_runs.core_commit() == "abc123"


def test_core_commit_nonzero_returncode_is_unknown(monkeypatch):
    class _Result:
        returncode = 128
        stdout = ""

    def _fake_run(*args, **kwargs):
        return _Result()

    monkeypatch.setattr(backtest_runs.subprocess, "run", _fake_run)
    assert backtest_runs.core_commit() == "unknown"


def test_core_commit_exception_is_unknown(monkeypatch):
    def _fake_run(*args, **kwargs):
        raise FileNotFoundError("git not found")

    monkeypatch.setattr(backtest_runs.subprocess, "run", _fake_run)
    assert backtest_runs.core_commit() == "unknown"


# ---- ⑥latest_in_sample_metrics (プラン 7 Task 9) ----------------------------
#
# get_signals ツールが strategy 行に成績を添付するための面。in_sample_view
# は content_hash 絞りを持たず created_at も返さないため流用できない
# (opus R2 M8) — scope='in_sample' AND issued_by='harness' AND
# content_hash=? AND pair=? に絞り、最新判定は id 降順で行う。
#
# fix round 1 F2 (sonnet 実証): content_hash はコード由来で pair 非依存。
# 多 pair strategy は同一 hash で pair ごとに行ができるため、pair 絞りが
# 無いと他 pair の成績が誤帰属される — シグネチャに pair を必須化した。

def test_latest_in_sample_metrics_returns_none_when_no_match(tmp_path):
    conn = _conn(tmp_path)
    assert backtest_runs.latest_in_sample_metrics(
        conn, "nope", pair="USDJPY", variant="candidate", source="dukascopy",
        base_interval="1m") is None


def test_latest_in_sample_metrics_filters_content_hash(tmp_path):
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", kind="strategy", pair="USDJPY",
              timeframe="1h", source="dukascopy", base_interval="1m", period=(H, H),
              settings_hash="s", core_commit="c", initial_balance=1e6, now=H)
    backtest_runs.save_harness_run(
        conn, scope="in_sample", content_hash="a", metrics={"trades": 1}, **kw)
    backtest_runs.save_harness_run(
        conn, scope="in_sample", content_hash="b", metrics={"trades": 2}, **kw)
    assert backtest_runs.latest_in_sample_metrics(
        conn, "a", pair="USDJPY", variant="candidate", source="dukascopy",
        base_interval="1m") == {"trades": 1}
    assert backtest_runs.latest_in_sample_metrics(
        conn, "b", pair="USDJPY", variant="candidate", source="dukascopy",
        base_interval="1m") == {"trades": 2}


def test_latest_in_sample_metrics_picks_latest_by_id_desc(tmp_path):
    """同一 content_hash に複数行あるとき、id が最大 (最新挿入) の行を返す。
    created_at (H 固定) が同一でも id で一意に決まることを検証する。"""
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
              period=(H, H), settings_hash="s", core_commit="c",
              initial_balance=1e6, now=H)
    backtest_runs.save_harness_run(
        conn, scope="in_sample", metrics={"trades": 1}, **kw)
    backtest_runs.save_harness_run(
        conn, scope="in_sample", metrics={"trades": 99}, **kw)
    assert backtest_runs.latest_in_sample_metrics(
        conn, "h", pair="USDJPY", variant="candidate", source="dukascopy",
        base_interval="1m") == {"trades": 99}


def test_latest_in_sample_metrics_whitelists_metric_keys(tmp_path):
    """metrics に period_start 等を混入しても密輸できない (in_sample_view
    と同じ濾過境界)。"""
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
              period=(H, H),
              metrics={"trades": 40, "period_start": "2020-01-01T00:00:00+00:00"},
              settings_hash="s", core_commit="c", initial_balance=1e6, now=H)
    backtest_runs.save_harness_run(conn, scope="in_sample", **kw)
    metrics = backtest_runs.latest_in_sample_metrics(
        conn, "h", pair="USDJPY", variant="candidate", source="dukascopy",
        base_interval="1m")
    assert metrics == {"trades": 40}
    assert "period_start" not in metrics


def test_latest_in_sample_metrics_excludes_holdout_gate_and_human_custom(tmp_path):
    """scope='in_sample' AND issued_by='harness' 以外は対象外。"""
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
              period=(H, H), metrics={"trades": 1}, settings_hash="s",
              core_commit="c", initial_balance=1e6, now=H)
    backtest_runs.save_harness_run(conn, scope="holdout_gate", **kw)
    backtest_runs.save_human_run(conn, **kw)
    assert backtest_runs.latest_in_sample_metrics(
        conn, "h", pair="USDJPY", variant="candidate", source="dukascopy",
        base_interval="1m") is None


# ---- fix round 1 F1 (Critical, codex): ネスト密輸の遮断 ---------------------
#
# METRIC_KEYS の白リスト濾過はトップレベルキーしか見ていなかったため、
# 白リストキーの値の中に {"trades": {"period_start": ...}} のようにネスト
# して holdout 期間を密輸できた。値がスカラー (int/float/bool/None/str) の
# ものだけを通すよう強化し、in_sample_view / latest_in_sample_metrics 両方
# で確認する (濾過ヘルパを共有しているため両方で同一の欠陥・同一の修正)。

def test_in_sample_view_filters_nested_dict_value_smuggling(tmp_path):
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
              period=(H, H),
              metrics={"trades": {"period_start": "2020-01-01T00:00:00+00:00",
                                  "period_end": "2020-06-01T00:00:00+00:00"},
                      "pf": 1.5},
              settings_hash="s", core_commit="c", initial_balance=1e6, now=H)
    backtest_runs.save_harness_run(conn, scope="in_sample", **kw)
    rows = backtest_runs.in_sample_view(conn)
    assert rows[0]["metrics"] == {"pf": 1.5}  # ネストした trades は落ちる
    assert "trades" not in rows[0]["metrics"]


def test_latest_in_sample_metrics_filters_nested_dict_value_smuggling(tmp_path):
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
              period=(H, H),
              metrics={"trades": {"period_start": "2020-01-01T00:00:00+00:00"},
                      "pf": 1.5},
              settings_hash="s", core_commit="c", initial_balance=1e6, now=H)
    backtest_runs.save_harness_run(conn, scope="in_sample", **kw)
    metrics = backtest_runs.latest_in_sample_metrics(
        conn, "h", pair="USDJPY", variant="candidate", source="dukascopy",
        base_interval="1m")
    assert metrics == {"pf": 1.5}
    assert "trades" not in metrics


def test_latest_in_sample_metrics_filters_list_value_smuggling(tmp_path):
    """値が list のネスト密輸も同様に落ちる (dict だけを弾く変異への防波堤)。"""
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
              period=(H, H),
              metrics={"trades": ["2020-01-01T00:00:00+00:00"], "pf": 1.5},
              settings_hash="s", core_commit="c", initial_balance=1e6, now=H)
    backtest_runs.save_harness_run(conn, scope="in_sample", **kw)
    metrics = backtest_runs.latest_in_sample_metrics(
        conn, "h", pair="USDJPY", variant="candidate", source="dukascopy",
        base_interval="1m")
    assert metrics == {"pf": 1.5}


# ---- fix round 1 F2 (Important, sonnet): pair 帰属 --------------------------

def test_latest_in_sample_metrics_scoped_by_pair_not_content_hash_alone(tmp_path):
    """同一 content_hash (多 pair strategy) で pair ごとに成績を分離する。
    pair 絞りが無いと EURUSD 側の呼び出しに USDJPY の成績が付く
    (レビュアーが実 DB で再現した誤帰属)。"""
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="multi", kind="strategy",
              timeframe="1h", source="dukascopy", base_interval="1m", period=(H, H),
              settings_hash="s", core_commit="c", initial_balance=1e6, now=H)
    backtest_runs.save_harness_run(
        conn, scope="in_sample", pair="USDJPY", metrics={"pf": 1.1}, **kw)
    backtest_runs.save_harness_run(
        conn, scope="in_sample", pair="EURUSD", metrics={"pf": 2.2}, **kw)
    assert backtest_runs.latest_in_sample_metrics(
        conn, "multi", pair="USDJPY", variant="candidate", source="dukascopy",
        base_interval="1m") == {"pf": 1.1}
    assert backtest_runs.latest_in_sample_metrics(
        conn, "multi", pair="EURUSD", variant="candidate", source="dukascopy",
        base_interval="1m") == {"pf": 2.2}


# ---- fix round 1 F4 (Important, codex): metrics_json 破損の fail-open -------

def test_latest_in_sample_metrics_malformed_json_returns_none_fail_open(tmp_path):
    """DB 破損や手動行で metrics_json が壊れていても None を返す (例外を
    伝播させない) — get_signals が他の正常な行まで道連れにしないための
    fail-open。"""
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
              period=(H, H), metrics={"trades": 1}, settings_hash="s",
              core_commit="c", initial_balance=1e6, now=H)
    backtest_runs.save_harness_run(conn, scope="in_sample", **kw)
    conn.execute("UPDATE backtest_runs SET metrics_json='not json' "
                "WHERE content_hash='h'")
    conn.commit()
    assert backtest_runs.latest_in_sample_metrics(
        conn, "h", pair="USDJPY", variant="candidate", source="dukascopy",
        base_interval="1m") is None


def test_latest_in_sample_metrics_malformed_json_logs_warning(tmp_path, caplog):
    """裁定 D3② (2026-08-24): fail-open の挙動 (None 返却) は維持しつつ、
    内部で何が起きたかを WARNING ログで観測可能にする — 既に実装済みの
    ログを直接 pin する (`caplog` で `_log.warning` 呼び出しを観測)。"""
    import logging
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
              period=(H, H), metrics={"trades": 1}, settings_hash="s",
              core_commit="c", initial_balance=1e6, now=H)
    backtest_runs.save_harness_run(conn, scope="in_sample", **kw)
    conn.execute("UPDATE backtest_runs SET metrics_json='not json' "
                "WHERE content_hash='h'")
    conn.commit()
    with caplog.at_level(logging.WARNING, logger="agentic_fx.store.backtest_runs"):
        backtest_runs.latest_in_sample_metrics(
            conn, "h", pair="USDJPY", variant="candidate", source="dukascopy",
            base_interval="1m")
    assert any("decode failed" in r.message for r in caplog.records)


# ---- 8-D: variant/ref_* + latest_in_sample_metrics candidate 限定 --------

def test_save_harness_run_accepts_variant_and_ref_fields(tmp_path):
    """variant/ref_plugin_ref/ref_content_hash を明示指定できる (既定は
    'candidate'/None/None — 既存呼び出しは無変更のまま動く)。

    L52 (8-D M3): 従来は ref_plugin_ref/ref_content_hash に None を渡し
    variant しか読み戻さなかったため、両列が INSERT から落ちても green
    だった。非 None 値を渡して読み戻す。"""
    conn = _conn(tmp_path)
    run_id = backtest_runs.save_harness_run(
        conn, scope="in_sample", plugin_ref="no_strategy:rsi_v2",
        content_hash="cand-hash", kind="strategy", pair="USDJPY",
        timeframe="1h", source="test", base_interval="1m", period=(H, H),
        metrics={"pf": 1.0}, settings_hash="s", core_commit="c",
        initial_balance=10000.0, now=H,
        variant="no_strategy", ref_plugin_ref="p.py", ref_content_hash="h")
    row = conn.execute(
        "SELECT variant, ref_plugin_ref, ref_content_hash FROM backtest_runs "
        "WHERE id=?", (run_id,)).fetchone()
    assert row["variant"] == "no_strategy"
    assert row["ref_plugin_ref"] == "p.py"
    assert row["ref_content_hash"] == "h"


def test_save_harness_run_default_variant_is_candidate(tmp_path):
    """既存呼び出し (variant を渡さない) は 'candidate' になる (回帰なし)。"""
    conn = _conn(tmp_path)
    run_id = backtest_runs.save_harness_run(
        conn, scope="in_sample", plugin_ref="rsi_v2",
        content_hash="h", kind="indicator", pair="USDJPY", timeframe="1h",
        source="test", base_interval="1m", period=(H, H), metrics={"pf": 1.0},
        settings_hash="s", core_commit="c", initial_balance=10000.0, now=H)
    row = conn.execute("SELECT variant FROM backtest_runs WHERE id=?",
                       (run_id,)).fetchone()
    assert row["variant"] == "candidate"


def test_latest_in_sample_metrics_ignores_baseline_and_no_strategy_rows(tmp_path):
    """§8.1-40: latest_in_sample_metrics は variant='candidate' に絞る
    (挙動変更、pin)。baseline 行が候補の content_hash と衝突しても無視する。"""
    conn = _conn(tmp_path)
    backtest_runs.save_harness_run(
        conn, scope="in_sample", plugin_ref="p", content_hash="h",
        kind="strategy", pair="USDJPY", timeframe="1h", source="test", base_interval="1m",
        period=(H, H), metrics={"pf": 9.9}, settings_hash="s",
        core_commit="c", initial_balance=10000.0, now=H, variant="baseline",
        ref_plugin_ref="p", ref_content_hash="h")  # 同じ content_hash で baseline 行
    got = backtest_runs.latest_in_sample_metrics(
        conn, "h", pair="USDJPY", variant="candidate", source="test",
        base_interval="1m")
    assert got is None  # candidate 行が無いので None (baseline は無視)

    backtest_runs.save_harness_run(
        conn, scope="in_sample", plugin_ref="p", content_hash="h",
        kind="strategy", pair="USDJPY", timeframe="1h", source="test", base_interval="1m",
        period=(H, H), metrics={"pf": 1.5}, settings_hash="s",
        core_commit="c", initial_balance=10000.0, now=H, variant="candidate")
    got2 = backtest_runs.latest_in_sample_metrics(
        conn, "h", pair="USDJPY", variant="candidate", source="test",
        base_interval="1m")
    assert got2["pf"] == 1.5  # candidate 行だけが返る


def test_save_harness_run_commit_false_does_not_commit(tmp_path):
    """直前修正の申し送り②: commit=False は conn.commit() を呼ばない —
    呼び出し元 (10.10節 Tx-2) が自分でロールバック可能な状態を保つ。"""
    conn = _conn(tmp_path)
    conn.execute("BEGIN IMMEDIATE")
    run_id = backtest_runs.save_harness_run(
        conn, scope="in_sample", plugin_ref="p", content_hash="h",
        kind="indicator", pair="USDJPY", timeframe="1h", source="test", base_interval="1m",
        period=(H, H), metrics={"pf": 1.0},
        settings_hash="s", core_commit="c", initial_balance=10000.0,
        now=H, commit=False)
    conn.rollback()
    row = conn.execute(
        "SELECT COUNT(*) c FROM backtest_runs WHERE id=?",
        (run_id,)).fetchone()
    assert row["c"] == 0   # rollback で消えている = commit されていなかった


def test_save_harness_run_accepts_mission_id_kw_and_persists_it(tmp_path):
    """プラン10 Task10-13 Step7 (RW4): Task 12 の `WHERE mission_id=?`
    assert が成立するための書込経路。"""
    conn = _conn(tmp_path)
    run_id = backtest_runs.save_harness_run(
        conn, scope="in_sample", plugin_ref="p", content_hash="h" * 8,
        kind="indicator", pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
        period=(datetime(2026, 1, 1, tzinfo=timezone.utc),
                datetime(2026, 1, 2, tzinfo=timezone.utc)),
        metrics={}, settings_hash="s", core_commit="c",
        initial_balance=10000.0, now=datetime(2026, 8, 22, tzinfo=timezone.utc),
        mission_id=42)
    row = conn.execute(
        "SELECT mission_id FROM backtest_runs WHERE id=?", (run_id,)).fetchone()
    assert row["mission_id"] == 42


def test_save_harness_run_mission_id_defaults_to_null(tmp_path):
    conn = _conn(tmp_path)
    run_id = backtest_runs.save_harness_run(
        conn, scope="in_sample", plugin_ref="p", content_hash="h" * 8,
        kind="indicator", pair="USDJPY", timeframe="1h", source="dukascopy", base_interval="1m",
        period=(datetime(2026, 1, 1, tzinfo=timezone.utc),
                datetime(2026, 1, 2, tzinfo=timezone.utc)),
        metrics={}, settings_hash="s", core_commit="c",
        initial_balance=10000.0, now=datetime(2026, 8, 22, tzinfo=timezone.utc))
    row = conn.execute(
        "SELECT mission_id FROM backtest_runs WHERE id=?", (run_id,)).fetchone()
    assert row["mission_id"] is None


def test_save_harness_run_persists_mission_outcome_and_defaults_to_null(tmp_path):
    conn = _conn(tmp_path)
    kw = dict(scope="in_sample", plugin_ref="p", content_hash="h",
              kind="strategy", pair="USDJPY", timeframe="1h", source="test",
              base_interval="1m", period=(H, H), metrics={"pf": 1.0},
              settings_hash="s", core_commit="c", initial_balance=1.0, now=H)
    default_id = backtest_runs.save_harness_run(conn, **kw)
    failed_id = backtest_runs.save_harness_run(
        conn, mission_outcome="failed", **kw)
    rows = conn.execute(
        "SELECT id, mission_outcome FROM backtest_runs WHERE id IN (?,?) ORDER BY id",
        (default_id, failed_id)).fetchall()
    assert [(r["id"], r["mission_outcome"]) for r in rows] == [
        (default_id, None), (failed_id, "failed")]


def test_in_sample_view_includes_mission_identity_and_outcome(tmp_path):
    conn = _conn(tmp_path)
    backtest_runs.save_harness_run(
        conn, scope="in_sample", plugin_ref="p", content_hash="h",
        kind="strategy", pair="USDJPY", timeframe="1h", source="test",
        base_interval="1m", period=(H, H), metrics={}, settings_hash="s",
        core_commit="c", initial_balance=1.0, now=H, mission_id=7,
        mission_outcome="gate_failed")
    row = backtest_runs.in_sample_view(conn)[0]
    assert row["mission_id"] == 7
    assert row["mission_outcome"] == "gate_failed"


@pytest.mark.parametrize(
    ("outcomes", "expected"),
    [
        ([(None, 1.1)], {"pf": 1.1}),
        ([("approval", 1.2)], {"pf": 1.2}),
        ([("failed", 9.9)], None),
        ([(None, 1.1), ("failed", 9.9)], {"pf": 1.1}),
        ([("approval", 1.2), ("failed", 9.9)], {"pf": 1.2}),
    ],
)
def test_latest_in_sample_metrics_only_uses_live_eligible_outcomes(
        tmp_path, outcomes, expected):
    conn = _conn(tmp_path)
    kw = dict(scope="in_sample", plugin_ref="p", content_hash="same",
              kind="strategy", pair="USDJPY", timeframe="1h", source="test",
              base_interval="1m", period=(H, H), settings_hash="s",
              core_commit="c", initial_balance=1.0, now=H)
    for outcome, pf in outcomes:
        backtest_runs.save_harness_run(
            conn, metrics={"pf": pf}, mission_outcome=outcome, **kw)
    assert backtest_runs.latest_in_sample_metrics(
        conn, "same", pair="USDJPY", variant="candidate", source="test",
        base_interval="1m") == expected


def test_save_harness_run_params_default_is_not_shared_mutable(tmp_path):
    """M1 (codex 段階2/3 是正 1周目 Minor): `params: dict = {}` の mutable
    default を排す。既定 (params 未指定) の複数保存間で、内部で使う辞書が
    同一オブジェクトを共有していないこと (将来 `_insert` 内で正規化処理を
    足しても run 間で汚染しない不変条件を pin する)。"""
    conn = _conn(tmp_path)
    kw = dict(plugin_ref="p.py", content_hash="h", kind="strategy",
              pair="USDJPY", timeframe="1h", source="dukascopy",
              base_interval="1m", period=(H, H), metrics={"trades": 0},
              settings_hash="s", core_commit="c", initial_balance=1e6, now=H)
    id1 = backtest_runs.save_harness_run(conn, scope="in_sample", **kw)
    id2 = backtest_runs.save_harness_run(conn, scope="in_sample", **kw)
    row1 = conn.execute("SELECT params_json FROM backtest_runs WHERE id=?",
                        (id1,)).fetchone()
    row2 = conn.execute("SELECT params_json FROM backtest_runs WHERE id=?",
                        (id2,)).fetchone()
    assert row1["params_json"] == row2["params_json"] == "{}"
    import inspect
    for fn in (backtest_runs._insert, backtest_runs.save_harness_run,
              backtest_runs.save_human_run):
        default = inspect.signature(fn).parameters["params"].default
        assert default is None, (
            f"{fn.__name__}.params の既定値は None であること (mutable "
            f"default {default!r} が残っている)")


# ---- approval-quality 設計書 §A: find_matching_approved_metrics ------------

def _approved_kw(**overrides):
    kw = dict(scope="in_sample", plugin_ref="p", content_hash="approved-hash",
              kind="strategy", pair="USDJPY", timeframe="1h", source="test",
              base_interval="1m", period=(H, H), settings_hash="s",
              core_commit="c", initial_balance=1.0, now=H,
              mission_outcome="approval",
              metrics={"trades": 194, "pf": 1.4981, "avg_r": 0.2})
    kw.update(overrides)
    return kw


def _conn_approved(tmp_path, content_hash="approved-hash", *, status="pending"):
    """`_approved_kw()` の候補 (既定 content_hash='approved-hash') を
    approval_requests 母集団にも載せた conn を返す (I1 是正後の既定形)。"""
    conn = _conn(tmp_path)
    from agentic_fx.store import approvals
    approval_id = approvals.create(
        conn, kind="plugin",
        payload={"name": "n", "mission_id": 1, "content_hash": content_hash},
        now=H, commit=True)
    if status != "pending":
        conn.execute("UPDATE approval_requests SET status=? WHERE id=?",
                    (status, approval_id))
        conn.commit()
    return conn


def test_find_matching_approved_metrics_exact_match_returns_content_hash(tmp_path):
    conn = _conn_approved(tmp_path)
    backtest_runs.save_harness_run(conn, **_approved_kw())
    got = backtest_runs.find_matching_approved_metrics(
        conn, pair="USDJPY", variant="candidate", source="test",
        base_interval="1m", trades=194, pf=1.4981, avg_r=0.2)
    assert got == "approved-hash"



def test_find_matching_approved_metrics_without_row_factory(tmp_path):
    conn = _conn_approved(tmp_path)
    backtest_runs.save_harness_run(conn, **_approved_kw())
    conn.row_factory = None
    assert backtest_runs.find_matching_approved_metrics(
        conn, pair="USDJPY", variant="candidate", source="test",
        base_interval="1m", trades=194, pf=1.4981, avg_r=0.2) == "approved-hash"


def test_find_matching_approved_metrics_no_match_returns_none(tmp_path):
    conn = _conn_approved(tmp_path)
    backtest_runs.save_harness_run(conn, **_approved_kw())
    got = backtest_runs.find_matching_approved_metrics(
        conn, pair="USDJPY", variant="candidate", source="test",
        base_interval="1m", trades=195, pf=1.4981, avg_r=0.2)
    assert got is None


@pytest.mark.parametrize("field", ["trades", "pf", "avg_r"])
def test_find_matching_approved_metrics_any_single_field_mismatch_is_no_match(
        tmp_path, field):
    conn = _conn_approved(tmp_path)
    backtest_runs.save_harness_run(conn, **_approved_kw())
    values = {"trades": 194, "pf": 1.4981, "avg_r": 0.2}
    values[field] = values[field] + 1 if field == "trades" else values[field] + 0.5
    got = backtest_runs.find_matching_approved_metrics(
        conn, pair="USDJPY", variant="candidate", source="test",
        base_interval="1m", **values)
    assert got is None


def test_find_matching_approved_metrics_ignores_non_approval_outcome(tmp_path):
    """`mission_outcome` が 'approval' 以外 (承認されていない候補) は母集団
    から除外される。"""
    conn = _conn_approved(tmp_path)
    backtest_runs.save_harness_run(
        conn, **_approved_kw(mission_outcome="observation"))
    got = backtest_runs.find_matching_approved_metrics(
        conn, pair="USDJPY", variant="candidate", source="test",
        base_interval="1m", trades=194, pf=1.4981, avg_r=0.2)
    assert got is None


def test_f4_8_unprofitable_outcome_excluded_from_dedup_population(tmp_path):
    """F4-8 (2026-09-13、F 番号 gap 充足、[profitability-floor] 設計書
    §3 T1「§A の dedup 母集団には影響しない」): `mission_outcome=
    'unprofitable'` の行 (フロア不合格) は
    `find_matching_approved_metrics` の母集団に入らない —
    `WHERE ... AND mission_outcome='approval'` が既に絞るため
    (新規コード変更は不要、回帰 pin)。"""
    conn = _conn_approved(tmp_path)
    backtest_runs.save_harness_run(
        conn, **_approved_kw(mission_outcome="unprofitable"))
    got = backtest_runs.find_matching_approved_metrics(
        conn, pair="USDJPY", variant="candidate", source="test",
        base_interval="1m", trades=194, pf=1.4981, avg_r=0.2)
    assert got is None


def test_find_matching_approved_metrics_none_pf_matches_none_pf(tmp_path):
    """avg_r/pf が両方 `None` のケース (§A 検証節: `avg_r` が `None` 同士の
    一致)。"""
    conn = _conn_approved(tmp_path)
    backtest_runs.save_harness_run(
        conn, **_approved_kw(metrics={"trades": 0, "pf": None, "avg_r": None}))
    got = backtest_runs.find_matching_approved_metrics(
        conn, pair="USDJPY", variant="candidate", source="test",
        base_interval="1m", trades=0, pf=None, avg_r=None)
    assert got == "approved-hash"


def test_find_matching_approved_metrics_none_vs_value_is_no_match(tmp_path):
    conn = _conn_approved(tmp_path)
    backtest_runs.save_harness_run(
        conn, **_approved_kw(metrics={"trades": 0, "pf": None, "avg_r": None}))
    got = backtest_runs.find_matching_approved_metrics(
        conn, pair="USDJPY", variant="candidate", source="test",
        base_interval="1m", trades=0, pf=0.0, avg_r=None)
    assert got is None


def test_find_matching_approved_metrics_float_tol_boundary(tmp_path):
    """§A 検証節: `FLOAT_TOL` (1e-9) 境界 (ちょうど閾値上・閾値未満)。

    基準値を `0.0` に取る — `1.0 + FLOAT_TOL` のような加算は浮動小数の
    丸め誤差で実際の差が `FLOAT_TOL` からわずかにずれる (`1.0 +
    1.0000000827...e-9` になる環境がある)。`0.0` からの差は加算誤差が
    無く、`FLOAT_TOL` ちょうど/その半分を正確に表現できるため、比較演算子
    `<` を `<=` に反転する変異を確実に red にできる (段 0 変異で
    SURVIVED を実測、原因は加算誤差 — 2026-09-12)。"""
    from agentic_fx.store.db import FLOAT_TOL
    conn = _conn_approved(tmp_path)
    backtest_runs.save_harness_run(
        conn, **_approved_kw(metrics={"trades": 1, "pf": 0.0, "avg_r": 0.0}))
    # 閾値未満の差 (一致)
    got_close = backtest_runs.find_matching_approved_metrics(
        conn, pair="USDJPY", variant="candidate", source="test",
        base_interval="1m", trades=1, pf=FLOAT_TOL / 2, avg_r=0.0)
    assert got_close == "approved-hash"
    # ちょうど閾値上の差 (不一致 — `<` は閾値と等しい差を弾く)
    got_far = backtest_runs.find_matching_approved_metrics(
        conn, pair="USDJPY", variant="candidate", source="test",
        base_interval="1m", trades=1, pf=FLOAT_TOL, avg_r=0.0)
    assert got_far is None


def test_find_matching_approved_metrics_respects_pair_source_base_interval(
        tmp_path):
    conn = _conn_approved(tmp_path)
    backtest_runs.save_harness_run(conn, **_approved_kw())
    for kw in (
        dict(pair="EURUSD", variant="candidate", source="test", base_interval="1m"),
        dict(pair="USDJPY", variant="candidate", source="other", base_interval="1m"),
        dict(pair="USDJPY", variant="candidate", source="test", base_interval="5m"),
        dict(pair="USDJPY", variant="baseline", source="test", base_interval="1m"),
    ):
        got = backtest_runs.find_matching_approved_metrics(
            conn, trades=194, pf=1.4981, avg_r=0.2, **kw)
        assert got is None, kw


def test_find_matching_approved_metrics_ignores_intermediate_candidate_not_in_approval_requests(
        tmp_path):
    """codex 1周目 I1 是正の pin: `mission_outcome='approval'` の行でも
    approval_requests に載っていない (approval mission 中に捨てた中間
    候補の) `content_hash` は母集団から除外する — 未提出の成績が正当な
    新規候補への恒久的な veto にならない。approval_requests テーブルに
    一切行が無い状態 (= どの候補も提出されていない) で確認する。"""
    conn = _conn(tmp_path)
    backtest_runs.save_harness_run(conn, **_approved_kw())
    got = backtest_runs.find_matching_approved_metrics(
        conn, pair="USDJPY", variant="candidate", source="test",
        base_interval="1m", trades=194, pf=1.4981, avg_r=0.2)
    assert got is None


def test_find_matching_approved_metrics_matches_row_in_approval_requests(
        tmp_path):
    """approval_requests に content_hash が載っている行 (= 実際に提出
    された候補) は母集団に含まれ、降格対象になる — 候補自身が同じ
    content_hash で再申請するケースも含む (意図どおり)。"""
    conn = _conn_approved(tmp_path)
    backtest_runs.save_harness_run(conn, **_approved_kw())
    got = backtest_runs.find_matching_approved_metrics(
        conn, pair="USDJPY", variant="candidate", source="test",
        base_interval="1m", trades=194, pf=1.4981, avg_r=0.2)
    assert got == "approved-hash"


def test_find_matching_approved_metrics_matches_rejected_approval_request(
        tmp_path):
    """approval_requests の status が 'rejected' でも母集団に含まれる
    (status は問わない — rejected の再申請も止めたい対象)。"""
    conn = _conn_approved(tmp_path, status="rejected")
    backtest_runs.save_harness_run(conn, **_approved_kw())
    got = backtest_runs.find_matching_approved_metrics(
        conn, pair="USDJPY", variant="candidate", source="test",
        base_interval="1m", trades=194, pf=1.4981, avg_r=0.2)
    assert got == "approved-hash"


def test_find_matching_approved_metrics_excludes_human_custom_scope(tmp_path):
    """`issued_by='harness'` 以外 (人間発行行) は母集団から除外する
    (`in_sample_view`/`latest_in_sample_metrics` と同じ防御レイヤ)。
    `save_human_run` は scope='human_custom' 固定 (scope 自体で弾かれる)
    なので、`issued_by` 絞りだけを独立に検査するには
    `test_in_sample_view_excludes_forged_issued_by_via_raw_insert` と同じ
    手法 (生 INSERT で scope='in_sample' かつ issued_by='human_cli' の行を
    作る) が要る — さもないと `issued_by='harness'` 絞りを削る変異が
    SURVIVED する (段 0 変異で実測)。"""
    conn = _conn(tmp_path)
    backtest_runs.save_human_run(
        conn, plugin_ref="p", content_hash="human-hash", kind="strategy",
        pair="USDJPY", timeframe="1h", source="test", base_interval="1m",
        period=(H, H), metrics={"trades": 194, "pf": 1.4981, "avg_r": 0.2},
        settings_hash="s", core_commit="c", initial_balance=1.0, now=H)
    got = backtest_runs.find_matching_approved_metrics(
        conn, pair="USDJPY", variant="candidate", source="test",
        base_interval="1m", trades=194, pf=1.4981, avg_r=0.2)
    assert got is None


def test_find_matching_approved_metrics_excludes_forged_issued_by_in_sample_row(
        tmp_path):
    """`scope='in_sample'` かつ `issued_by='human_cli'`（生 INSERT でのみ
    作れる、CHECK は独立検査のため通る）は `issued_by='harness'` 絞りが
    無いと母集団に混入する。"""
    conn = _conn(tmp_path)
    conn.execute(
        "INSERT INTO backtest_runs (plugin_ref, content_hash, kind, pair,"
        " timeframe, source, base_interval, period_start, period_end, scope,"
        " issued_by, metrics_json, settings_hash, core_commit,"
        " initial_balance, created_at, variant, mission_outcome)"
        " VALUES ('p','forged-hash','strategy','USDJPY','1h','test','1m',"
        "'t','t','in_sample','human_cli',"
        "'{\"trades\": 194, \"pf\": 1.4981, \"avg_r\": 0.2}','s','c',1,'t',"
        "'candidate','approval')")
    conn.commit()
    got = backtest_runs.find_matching_approved_metrics(
        conn, pair="USDJPY", variant="candidate", source="test",
        base_interval="1m", trades=194, pf=1.4981, avg_r=0.2)
    assert got is None


def test_latest_in_sample_metrics_filters_by_source(tmp_path):
    """ローカル 1 周目 #16 (2026-09-10): WHERE の `source=?` が実際に効いて
    いること。同じ束の `variant=?` (ignores_baseline_and_no_strategy_rows) と
    `base_interval=?` (filters_by_dataset_interval) には対応するテストが
    あるが、source だけは全テストで全行が同値なので
    `(source=? OR 1=1)` への緩和が通ってしまっていた。"""
    conn = _conn(tmp_path)
    kw = dict(scope="in_sample", plugin_ref="p", content_hash="same",
              kind="strategy", pair="USDJPY", timeframe="1h",
              base_interval="1m", period=(H, H), settings_hash="s",
              core_commit="c", initial_balance=1.0, now=H)
    backtest_runs.save_harness_run(
        conn, source="dukascopy", metrics={"pf": 1.1}, **kw)
    # id が大きい = 「最新」だが source が違うので選ばれてはならない
    backtest_runs.save_harness_run(
        conn, source="mt5", metrics={"pf": 9.9}, **kw)
    assert backtest_runs.latest_in_sample_metrics(
        conn, "same", pair="USDJPY", variant="candidate",
        source="dukascopy", base_interval="1m") == {"pf": 1.1}
    assert backtest_runs.latest_in_sample_metrics(
        conn, "same", pair="USDJPY", variant="candidate",
        source="mt5", base_interval="1m") == {"pf": 9.9}


def test_find_matching_approved_metrics_excludes_non_in_sample_scope(tmp_path):
    """ローカル approval-quality 1 周目 #A1 (2026-09-12): 質検査の母集団は
    `scope='in_sample'` に限る。`holdout_gate` の承認済み行 (approval_requests
    にも載っている) が母集団に混入すると、in_sample 成績と holdout 成績を
    取り違えて正当な候補を降格しうる。既存テストは全候補行を
    `scope='in_sample'` で作っていたため、SQL から `scope='in_sample' AND`
    を落とす変異が SURVIVED だった。"""
    conn = _conn_approved(tmp_path)
    backtest_runs.save_harness_run(conn, **_approved_kw(scope="holdout_gate"))
    got = backtest_runs.find_matching_approved_metrics(
        conn, pair="USDJPY", variant="candidate", source="test",
        base_interval="1m", trades=194, pf=1.4981, avg_r=0.2)
    assert got is None


def test_find_matching_approved_metrics_malformed_row_fails_open_and_logs(
        tmp_path, caplog):
    """/code-review 2 周目 CR4 是正 (2026-09-12): 承認済み行のうち 1 件の
    `metrics_json` が壊れていても質検査全体を壊さず (fail-open で
    `continue`)、`latest_in_sample_metrics` と同じ WARNING ログを残す —
    従来は無言で `continue` していたため、承認済み行が破損しているだけで
    質検査が「一致無し」を返し続けても運用者は気づけなかった。他の正常な
    承認済み行との一致判定は継続する (1 行の破損で質検査全体を fail-open
    にしない)。"""
    import logging
    conn = _conn_approved(tmp_path, content_hash="broken-hash")
    backtest_runs.save_harness_run(
        conn, **_approved_kw(content_hash="broken-hash"))
    conn.execute("UPDATE backtest_runs SET metrics_json='not json' "
                "WHERE content_hash='broken-hash'")
    conn.commit()
    with caplog.at_level(
            logging.WARNING, logger="agentic_fx.store.backtest_runs"):
        got = backtest_runs.find_matching_approved_metrics(
            conn, pair="USDJPY", variant="candidate", source="test",
            base_interval="1m", trades=194, pf=1.4981, avg_r=0.2)
    assert got is None
    assert any("decode failed" in r.message for r in caplog.records)


def test_find_matching_approved_metrics_malformed_row_does_not_hide_other_matches(
        tmp_path):
    """壊れた行 1 件の隣に正常な一致行があれば、質検査はその一致を見失わ
    ない (malformed 行での `continue` が母集団の走査そのものを止めない)。"""
    conn = _conn_approved(tmp_path, content_hash="broken-hash")
    from agentic_fx.store import approvals
    approvals.create(
        conn, kind="plugin",
        payload={"name": "n2", "mission_id": 2,
                "content_hash": "good-hash"},
        now=H, commit=True)
    backtest_runs.save_harness_run(
        conn, **_approved_kw(content_hash="broken-hash"))
    backtest_runs.save_harness_run(
        conn, **_approved_kw(content_hash="good-hash"))
    conn.execute("UPDATE backtest_runs SET metrics_json='not json' "
                "WHERE content_hash='broken-hash'")
    conn.commit()
    got = backtest_runs.find_matching_approved_metrics(
        conn, pair="USDJPY", variant="candidate", source="test",
        base_interval="1m", trades=194, pf=1.4981, avg_r=0.2)
    assert got == "good-hash"


def test_find_matching_approved_metrics_float_tol_is_frozen_at_import(
        tmp_path, monkeypatch):
    """ローカル approval-quality 2 周目 #N4 (2026-09-12): 質検査の比較は
    `db.values_match` が import 時に閉じ込めた frozen `_FLOAT_TOL` (1e-9)
    を使う — 走行中に `db.FLOAT_TOL` を差し替えても判定境界は動かない。

    CR6 前の形 (呼び出しごとに `from agentic_fx.store.db import FLOAT_TOL`
    する独自複製 `_metric_value_matches`) は live binding なので
    monkeypatch に追従し、質検査の境界が走行中に変わってしまう
    (`tests/store/test_ohlcv.py` の
    `test_store_float_tolerance_is_shared_and_has_the_same_boundaries` が
    `ohlcv._close_enough`/`db._values_match` について同じことを pin して
    いるが、質検査側には対応する pin が無く、live binding への revert 変異
    が広域 1422 件を生き延びた)。"""
    from agentic_fx.store import db as db_mod
    conn = _conn_approved(tmp_path)
    backtest_runs.save_harness_run(
        conn, **_approved_kw(metrics={"trades": 1, "pf": 0.0, "avg_r": 0.0}))
    monkeypatch.setattr(db_mod, "FLOAT_TOL", 1e-3)

    # pin: 5e-4 の差は frozen 1e-9 では不一致 (live binding なら一致する)。
    assert backtest_runs.find_matching_approved_metrics(
        conn, pair="USDJPY", variant="candidate", source="test",
        base_interval="1m", trades=1, pf=5e-4, avg_r=0.0) is None
    # 対照: frozen 境界未満の差は monkeypatch 後も一致する (fixture が生きて
    # いる証明 — 上の None が「そもそも母集団に届いていない」ではない)。
    assert backtest_runs.find_matching_approved_metrics(
        conn, pair="USDJPY", variant="candidate", source="test",
        base_interval="1m", trades=1, pf=5e-10, avg_r=0.0) == "approved-hash"


_EVAL_BARS_KW = dict(plugin_ref="p", content_hash="h", kind="strategy",
                     pair="USDJPY", timeframe="1h", source="dukascopy",
                     base_interval="1m", period=(H, H), settings_hash="s",
                     core_commit="c", initial_balance=1.0, now=H)


def test_eval_bars_round_trips_through_both_read_surfaces(tmp_path):
    conn = _conn(tmp_path)
    backtest_runs.save_harness_run(
        conn, scope="in_sample", metrics={"trades": 3, "eval_bars": 1938},
        **_EVAL_BARS_KW)
    assert backtest_runs.in_sample_view(conn)[0]["metrics"]["eval_bars"] == 1938
    latest = backtest_runs.latest_in_sample_metrics(
        conn, "h", pair="USDJPY", variant="candidate", source="dukascopy",
        base_interval="1m")
    assert latest["eval_bars"] == 1938


def test_rows_without_eval_bars_read_back_without_the_key(tmp_path):
    conn = _conn(tmp_path)
    backtest_runs.save_harness_run(
        conn, scope="in_sample", metrics={"trades": 3}, **_EVAL_BARS_KW)
    assert "eval_bars" not in backtest_runs.in_sample_view(conn)[0]["metrics"]


@pytest.mark.parametrize("bad", [True, False, "1938", 1938.0, -1, None, [1]])
def test_eval_bars_only_non_negative_int_survives_the_read_whitelist(
        tmp_path, bad):
    conn = _conn(tmp_path)
    backtest_runs.save_harness_run(
        conn, scope="in_sample", metrics={"trades": 3, "eval_bars": bad},
        **_EVAL_BARS_KW)
    assert "eval_bars" not in backtest_runs.in_sample_view(conn)[0]["metrics"]
    latest = backtest_runs.latest_in_sample_metrics(
        conn, "h", pair="USDJPY", variant="candidate", source="dukascopy",
        base_interval="1m")
    assert "eval_bars" not in latest


def test_eval_bars_zero_is_kept(tmp_path):
    conn = _conn(tmp_path)
    backtest_runs.save_harness_run(
        conn, scope="in_sample", metrics={"trades": 0, "eval_bars": 0},
        **_EVAL_BARS_KW)
    assert backtest_runs.in_sample_view(conn)[0]["metrics"]["eval_bars"] == 0
