"""SQLite 接続 + 21 テーブルスキーマ (`_SCHEMA` が作る分。移行専用の旧
`ohlcv` は含まない) — 設計書 §12。"""
from __future__ import annotations

import json
import math
import logging
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import quote

from agentic_fx.store import history_snapshot

_log = logging.getLogger("agentic_fx.store.db")

_OHLCV_V2_DDL = """
CREATE TABLE IF NOT EXISTS ohlcv (
  symbol TEXT NOT NULL, interval TEXT NOT NULL, bar_time TEXT NOT NULL,
  open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL,
  close REAL NOT NULL, volume REAL NOT NULL DEFAULT 0,
  source TEXT NOT NULL DEFAULT 'yfinance', spread REAL,
  PRIMARY KEY (symbol, interval, bar_time, source)
);
"""

# Task 13 (プラン9 束D、設計書 D5): signals.claimed_by_mission_id に
# missions(id) への FK を追加する。既存 DB では table rebuild が要るため
# (SQLite は ADD CONSTRAINT を持たない)、DDL を _migrate_signals_fk からも
# 再利用できるよう定数として切り出す (_OHLCV_V2_DDL と同型)。
_SIGNALS_V2_DDL = """
CREATE TABLE IF NOT EXISTS signals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  plugin TEXT NOT NULL, content_hash TEXT NOT NULL,
  pair TEXT NOT NULL, timeframe TEXT NOT NULL, bar_ts TEXT NOT NULL,
  kind TEXT NOT NULL, payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK(status IN ('pending','claimed','consumed','abandoned')),
  claimed_by_mission_id INTEGER REFERENCES missions(id), claimed_at TEXT,
  requeue_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  UNIQUE(plugin, content_hash, pair, timeframe, bar_ts)
);
"""

# signals v3: 採否契約の版 (`contract_version`) と abandoned の理由・時刻を持つ。
# `signals` は `plugin_deploy_op_signals` / `signal_decisions` / `signal_shadow`
# から参照される側なので、既存 DB の rebuild は新名で作ってから旧表を DROP
# して RENAME する (`_migrate_signals_v3`)。fresh (_SCHEMA) と rebuild は同じ
# 本文を使い、`name` / `ine` だけを差し替える。`_SIGNALS_V2_DDL` は FK 追加前の
# 旧 DB を v2 へ移す `_migrate_signals_fk` が使うので残す。
#
# abandoned 以外は理由も時刻も持たない。abandoned は理由を必ず持ち、時刻を
# 持たないのは v3 rebuild 前から abandoned だった `legacy_unknown` だけ。
# `IS NOT NULL` を明示するのは、NULL を含む比較が NULL になり CHECK を素通り
# させないため (trade_intents の CHECK と同じ三値の扱い)。
SIGNAL_ABANDON_REASONS = (
    "freshness_expired", "requeued_expired", "retry_exhausted",
    "source_inactive", "normalization_failed", "deploy_op", "deploy_linked",
    "ineligible_cleanup", "legacy_unknown")
SIGNAL_CONTRACT_VERSIONS = ("executable_v1",)
_SIGNALS_V2_COLUMNS = (
    "id", "plugin", "content_hash", "pair", "timeframe", "bar_ts", "kind",
    "payload_json", "status", "claimed_by_mission_id", "claimed_at",
    "requeue_count", "created_at")
_SIGNALS_V3_DDL = """
CREATE TABLE {ine}{name} (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  plugin TEXT NOT NULL, content_hash TEXT NOT NULL,
  pair TEXT NOT NULL, timeframe TEXT NOT NULL, bar_ts TEXT NOT NULL,
  kind TEXT NOT NULL, payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK(status IN ('pending','claimed','consumed','abandoned')),
  claimed_by_mission_id INTEGER REFERENCES missions(id), claimed_at TEXT,
  requeue_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  contract_version TEXT
    CHECK(contract_version IS NULL OR contract_version IN (""" + ",".join(
        f"'{v}'" for v in SIGNAL_CONTRACT_VERSIONS) + """)),
  abandon_reason TEXT,
  abandoned_at TEXT,
  UNIQUE(plugin, content_hash, pair, timeframe, bar_ts),
  CHECK ((status='abandoned' AND abandon_reason IS NOT NULL
          AND abandon_reason IN (""" + ",".join(
        f"'{v}'" for v in SIGNAL_ABANDON_REASONS) + """)
          AND (abandoned_at IS NOT NULL OR abandon_reason='legacy_unknown'))
         OR (status<>'abandoned' AND abandon_reason IS NULL
             AND abandoned_at IS NULL))
);
"""

# Task 19 (プラン9 束D、設計書 D7): improvement_runs から pr_url を落とし
# result を approval|report に限定する (旧 PR 経路の廃止、設計書改訂17)。
# 理由は _SIGNALS_V2_DDL と同じ — rebuild からも再利用するため定数化する。
_IMPROVEMENT_RUNS_V2_DDL = """
CREATE TABLE IF NOT EXISTS improvement_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  backlog_id INTEGER REFERENCES improvement_backlog(id),
  result TEXT CHECK (result IN ('approval','report')),
  approval_id INTEGER, report_path TEXT,
  started_at TEXT NOT NULL, finished_at TEXT
);
"""

# 裁定 D1 (2026-08-24): improvement_runs.mission_id に missions(id) への FK
# を追加する rebuild 用 DDL。この rebuild は「mission_id 列は既にあるが
# FK が無い」DB (プラン10 Task 8 で `_ensure_column` により無 FK で追加
# された既存 DB) 専用。
#
# **着手前検証で修正**: 当初「report_state 等の追加列は init_db の呼び出し
# 順序上まだ追加されていない」と想定していたが誤り — report_state を追加
# する `_ensure_column` は Task 8 導入時からこの rebuild と同じ init_db 内で
# 先に (旧コードでは同じ位置で) 実行されていたため、Task 8 を 1 度でも
# 通過した実 DB は既に report_state 列を持つ。この DDL に report_state を
# 含めず INSERT からも外すと、rebuild が report_state の値を黙って捨て、
# 直後の `_ensure_column` がデフォルト 'none' で再作成してしまう
# (データ消失、着手前検証で発見)。そのため DDL 自体に report_state を含め、
# 移行関数側は v1 に report_state が実在する場合のみコピーする
# (無い場合は DEFAULT 'none' に委ねる — 新規どちらの状態でも `_ensure_column`
# 側の呼び出しは冪等に no-op する)。
_IMPROVEMENT_RUNS_MISSION_ID_FK_DDL = """
CREATE TABLE IF NOT EXISTS improvement_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  backlog_id INTEGER REFERENCES improvement_backlog(id),
  result TEXT CHECK (result IN ('approval','report')),
  approval_id INTEGER, report_path TEXT,
  mission_id INTEGER REFERENCES missions(id),
  started_at TEXT NOT NULL, finished_at TEXT,
  report_state TEXT NOT NULL DEFAULT 'none'
    CHECK(report_state IN ('none','prepared','published','failed'))
);
"""

# プラン 9 Task 17 (設計書 D3): `action` / `reject_category` を持つ
# trade_intents。**fresh (_SCHEMA) と migration (rebuild) が同一本文を
# 参照する** — 束 D (_SIGNALS_V2_DDL) と同じ規約。`name` / `ine` だけを
# 差し替える。
_TRADE_INTENTS_DDL = """
CREATE TABLE {ine}{name} (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  mission_id INTEGER NOT NULL REFERENCES missions(id),
  payload_json TEXT NOT NULL,
  action TEXT,                   -- open | close | cancel | hold (NULL = 移行前の行)
  gate_result TEXT,              -- accepted | rejected (NULL = 未判定)
  reject_reason TEXT,
  reject_category TEXT,          -- risk_gate | origin | mission | execution | signal | econ_window
  created_at TEXT NOT NULL,
  -- `action IS NULL` は移行前の行を対象外にする意図の明示である。
  -- **SQL の NULL 意味論により、この節が無くても legacy 行は通る**
  -- (`reject_category` が NULL のとき `NULL IN (...)` は NULL、
  --  SQLite は CHECK 結果が NULL の行を受理する — 着手前検証 2026-08-15 で
  --  実測)。したがって「この節を外す」変異は**原理的に殺せない**が、
  -- 契約の文書化として残す (Step 5 の変異表に「受容」と明記)。
  --
  -- **同じ NULL 意味論が rejected 枝にも効く (レビュー 1 周目 ローカル LLM
  -- 3 モデル一致、2026-08-16 修正)。** `reject_category IS NOT NULL` を
  -- 明示しないと `NULL IN (...)` が NULL を返し `TRUE AND NULL` も NULL
  -- になるため、SQLite は CHECK 結果 NULL の行を受理し
  -- `('rejected', NULL)` の組が素通りしてしまう。`action IS NULL` 節と
  -- 同じ三値意味論 (NULL は TRUE でも FALSE でもない) が原因であり、
  -- `IS NOT NULL` を足すと `FALSE AND NULL` = FALSE に確定して弾ける。
  CHECK (action IS NULL
         OR gate_result IS NULL
         OR (gate_result='accepted' AND reject_category IS NULL)
         OR (gate_result='rejected' AND reject_category IS NOT NULL
             AND reject_category IN
             ('risk_gate','origin','mission','execution','signal',
              'econ_window')))
);
"""

# signal の最終採否。accept (LLM、intent あり)、LLM reject (固定 2 語)、
# system reject (回避帯) の 3 正規形だけを許す。
_SIGNAL_DECISIONS_DDL = """
CREATE TABLE IF NOT EXISTS signal_decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  mission_id INTEGER NOT NULL REFERENCES missions(id),
  signal_id INTEGER NOT NULL UNIQUE REFERENCES signals(id),
  trade_intent_id INTEGER REFERENCES trade_intents(id),
  decision TEXT NOT NULL,
  actor TEXT NOT NULL,
  reject_code TEXT,
  decided_at TEXT NOT NULL,
  UNIQUE(id, signal_id),
  CHECK ((decision='accept' AND actor='llm' AND trade_intent_id IS NOT NULL
          AND reject_code IS NULL)
         OR (decision='reject' AND actor='llm' AND trade_intent_id IS NULL
             AND reject_code IS NOT NULL
             AND reject_code IN ('news_shock','opposite_position'))
         OR (decision='reject' AND actor='system' AND trade_intent_id IS NULL
             AND reject_code IS NOT NULL AND reject_code='econ_window'))
);
"""

# accept / reject の両方に 1 行作る仮想約定の追跡。decision の値は snapshot。
# state と結果列は pending_entry / filled / resolved / expired の 4 正規形だけ。
_SIGNAL_SHADOW_DDL = """
CREATE TABLE IF NOT EXISTS signal_shadow (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  decision_id INTEGER NOT NULL UNIQUE,
  signal_id INTEGER NOT NULL UNIQUE REFERENCES signals(id),
  decision TEXT NOT NULL,
  actor TEXT NOT NULL,
  reject_code TEXT,
  state TEXT NOT NULL,
  entry_price REAL, entry_at TEXT,
  result_code TEXT,
  exit_price REAL, pnl_pips REAL, resolved_at TEXT,
  pip_size REAL NOT NULL,
  spread_pips REAL NOT NULL,
  spread_source TEXT NOT NULL CHECK(spread_source IN ('quote','assumed')),
  rule_version INTEGER NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  insufficient_reason TEXT, gap_bars INTEGER, gap_longest INTEGER,
  FOREIGN KEY (decision_id, signal_id)
    REFERENCES signal_decisions(id, signal_id),
  CHECK ((decision='accept' AND actor='llm' AND reject_code IS NULL)
         OR (decision='reject' AND actor='llm' AND reject_code IS NOT NULL
             AND reject_code IN ('news_shock','opposite_position'))
         OR (decision='reject' AND actor='system' AND reject_code IS NOT NULL
             AND reject_code='econ_window')),
  CHECK ((entry_price IS NULL) = (entry_at IS NULL)),
  CHECK ((state='pending_entry' AND result_code IS NULL
          AND entry_price IS NULL AND entry_at IS NULL
          AND exit_price IS NULL AND pnl_pips IS NULL AND resolved_at IS NULL)
         OR (state='filled' AND result_code IS NULL
             AND entry_price IS NOT NULL AND entry_at IS NOT NULL
             AND exit_price IS NULL AND pnl_pips IS NULL AND resolved_at IS NULL)
         OR (state='resolved' AND result_code IS NOT NULL
             AND result_code IN ('sl','tp','day_close')
             AND entry_price IS NOT NULL AND entry_at IS NOT NULL
             AND exit_price IS NOT NULL AND pnl_pips IS NOT NULL
             AND resolved_at IS NOT NULL)
         OR (state='resolved' AND result_code IS NOT NULL
             AND result_code='data_insufficient'
             AND exit_price IS NULL AND pnl_pips IS NULL AND resolved_at IS NULL)
         OR (state='expired' AND result_code IS NOT NULL
             AND result_code='no_fill'
             AND entry_price IS NULL AND entry_at IS NULL
             AND exit_price IS NULL AND pnl_pips IS NULL AND resolved_at IS NULL))
);
"""

# 採点のやり直し。元の採点 (`signal_shadow`) は書き換えず、(採点, 版) ごとに 1 行足す。
_SIGNAL_SCORE_REVISIONS_DDL = """
CREATE TABLE IF NOT EXISTS signal_score_revisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  shadow_id INTEGER NOT NULL REFERENCES signal_shadow(id),
  rule_version INTEGER NOT NULL,
  state TEXT NOT NULL,
  result_code TEXT NOT NULL,
  entry_price REAL, entry_at TEXT,
  exit_price REAL, pnl_pips REAL, resolved_at TEXT,
  insufficient_reason TEXT,
  gap_bars INTEGER NOT NULL CHECK(gap_bars >= 0),
  gap_longest INTEGER NOT NULL CHECK(gap_longest >= 0 AND gap_longest <= gap_bars),
  computed_at TEXT NOT NULL,
  UNIQUE(shadow_id, rule_version),
  CHECK ((entry_price IS NULL) = (entry_at IS NULL)),
  CHECK ((result_code='data_insufficient') = (insufficient_reason IS NOT NULL)),
  CHECK ((state='resolved' AND result_code IN ('sl','tp','day_close')
          AND entry_price IS NOT NULL AND exit_price IS NOT NULL
          AND pnl_pips IS NOT NULL AND resolved_at IS NOT NULL)
         OR (state='resolved' AND result_code='data_insufficient'
             AND exit_price IS NULL AND pnl_pips IS NULL AND resolved_at IS NULL)
         OR (state='expired' AND result_code='no_fill' AND entry_price IS NULL
             AND exit_price IS NULL AND pnl_pips IS NULL AND resolved_at IS NULL))
);
"""

_SCORE_OVERLAY_COLUMNS = (
    "state", "result_code", "entry_price", "entry_at", "exit_price", "pnl_pips",
    "resolved_at", "insufficient_reason", "gap_bars", "gap_longest", "rule_version")
# 採点を集計する側が読む唯一の面。元より新しい版のやり直しがあればそれ、無ければ元の採点。
# `updated_at` は元のまま (過去の時点の集計にも、やり直した結果を使う)。
_SIGNAL_SCORES_VIEW_DDL = (
    "CREATE VIEW signal_scores AS SELECT sh.id, sh.decision_id, sh.signal_id, "
    "sh.decision, sh.actor, sh.reject_code, sh.pip_size, sh.spread_pips, "
    "sh.spread_source, sh.created_at, sh.updated_at, r.id AS revision_id, "
    + ", ".join(f"CASE WHEN r.id IS NULL THEN sh.{c} ELSE r.{c} END AS {c}"
                for c in _SCORE_OVERLAY_COLUMNS)
    + " FROM signal_shadow sh LEFT JOIN signal_score_revisions r "
    "ON r.shadow_id = sh.id AND r.rule_version > sh.rule_version "
    "AND r.rule_version = (SELECT MAX(m.rule_version) FROM signal_score_revisions m "
    "WHERE m.shadow_id = sh.id)")

# slice worker の起動世代。AUTOINCREMENT なので id は再利用されず単調増加する。
_OHLCV_SLICE_GENERATIONS_DDL = """
CREATE TABLE IF NOT EXISTS ohlcv_slice_generations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at TEXT NOT NULL
);
"""

# 1m 足の退避単位 (event × pair、または shadow 1 行) と完備 marker。
# 区間は UTC の半開区間 [range_start, range_end)。
_OHLCV_SLICE_SETS_DDL = """
CREATE TABLE IF NOT EXISTS ohlcv_slice_sets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id INTEGER REFERENCES econ_events(id),
  shadow_id INTEGER REFERENCES signal_shadow(id),
  pair TEXT NOT NULL,
  range_start TEXT NOT NULL, range_end TEXT NOT NULL,
  expected_rows INTEGER NOT NULL CHECK(expected_rows >= 0),
  state TEXT NOT NULL CHECK(state IN
    ('awaiting','staging','complete','unrecoverable','cancelled')),
  generation INTEGER REFERENCES ohlcv_slice_generations(id),
  spread_pips REAL, spread_source TEXT,
  created_at TEXT NOT NULL, completed_at TEXT, purged_at TEXT,
  rule_version INTEGER NOT NULL,
  UNIQUE(event_id, pair),
  UNIQUE(shadow_id),
  CHECK (range_start < range_end),
  CHECK ((event_id IS NULL) <> (shadow_id IS NULL)),
  CHECK ((state='staging') = (generation IS NOT NULL)),
  CHECK ((state IN ('complete','unrecoverable','cancelled'))
         = (completed_at IS NOT NULL)),
  CHECK (purged_at IS NULL OR state IN ('complete','unrecoverable')),
  CHECK ((spread_pips IS NULL) = (spread_source IS NULL)),
  CHECK (spread_source IS NULL OR spread_source IN ('quote','assumed')),
  CHECK (shadow_id IS NULL OR spread_pips IS NULL)
);
"""

# 退避した 1m 足。observed は OHLC と volume を持ち、有限正数で
# low <= open, close <= high を満たす。datafeed_outage_gap は障害欠損の印で、
# OHLC と volume を持たない。
# 1e308 未満は無限を弾くため (NaN は SQLite が NULL として格納する)。
_OHLCV_SLICES_DDL = """
CREATE TABLE IF NOT EXISTS ohlcv_slices (
  set_id INTEGER NOT NULL REFERENCES ohlcv_slice_sets(id),
  bar_time TEXT NOT NULL,
  open REAL, high REAL, low REAL, close REAL, volume REAL,
  source TEXT NOT NULL,
  quality TEXT NOT NULL CHECK(quality IN
    ('observed','datafeed_outage_gap')),
  gap_reason TEXT,
  UNIQUE(set_id, bar_time),
  CHECK ((quality='datafeed_outage_gap'
          AND open IS NULL AND high IS NULL AND low IS NULL
          AND close IS NULL AND volume IS NULL)
         OR (quality='observed'
             AND open IS NOT NULL AND high IS NOT NULL AND low IS NOT NULL
             AND close IS NOT NULL AND volume IS NOT NULL
             AND low > 0 AND high < 1e308
             AND low <= open AND open <= high
             AND low <= close AND close <= high
             AND volume >= 0 AND volume < 1e308))
);
"""

# 反応集計の一意キー (event, 通貨) と、算定時点の canonical pair の set。
_ECON_REACTION_KEYS_DDL = """
CREATE TABLE IF NOT EXISTS econ_reaction_keys (
  event_id INTEGER NOT NULL REFERENCES econ_events(id),
  currency TEXT NOT NULL,
  set_id INTEGER NOT NULL REFERENCES ohlcv_slice_sets(id),
  decided_at TEXT NOT NULL,
  UNIQUE(event_id, currency)
);
"""

# event set ごとの窓別反応値の snapshot。slice 行の purge 後も残る。
_ECON_REACTION_VALUES_DDL = """
CREATE TABLE IF NOT EXISTS econ_reaction_values (
  set_id INTEGER NOT NULL REFERENCES ohlcv_slice_sets(id),
  window_min INTEGER NOT NULL CHECK(window_min IN (15,60,240)),
  status TEXT NOT NULL CHECK(status IN ('resolved','unresolvable')),
  range_pips REAL, close_change_pips REAL,
  abs_close_change_pips REAL, net_abs_close_change_pips REAL,
  rule_version INTEGER NOT NULL,
  computed_at TEXT NOT NULL,
  UNIQUE(set_id, window_min),
  CHECK ((status='resolved' AND range_pips IS NOT NULL
          AND close_change_pips IS NOT NULL
          AND abs_close_change_pips IS NOT NULL
          AND net_abs_close_change_pips IS NOT NULL)
         OR (status='unresolvable' AND range_pips IS NULL
             AND close_change_pips IS NULL
             AND abs_close_change_pips IS NULL
             AND net_abs_close_change_pips IS NULL))
);
"""

_ECON_SIGNAL_TABLES_DDL = (
    _SIGNAL_DECISIONS_DDL + _SIGNAL_SHADOW_DDL + _SIGNAL_SCORE_REVISIONS_DDL
    + _OHLCV_SLICE_GENERATIONS_DDL
    + _OHLCV_SLICE_SETS_DDL + _OHLCV_SLICES_DDL + _ECON_REACTION_KEYS_DDL
    + _ECON_REACTION_VALUES_DDL)

_OHLCV_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS ohlcv_cache (
  symbol TEXT NOT NULL, interval TEXT NOT NULL, bar_time TEXT NOT NULL,
  open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL,
  close REAL NOT NULL, volume REAL NOT NULL DEFAULT 0,
  source TEXT NOT NULL,
  spread REAL,
  PRIMARY KEY (symbol, interval, bar_time, source)
);
"""

_OHLCV_HISTORY_DDL = """
CREATE TABLE IF NOT EXISTS ohlcv_history (
  symbol TEXT NOT NULL, interval TEXT NOT NULL, bar_time TEXT NOT NULL,
  open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL,
  close REAL NOT NULL, volume REAL NOT NULL DEFAULT 0,
  source TEXT NOT NULL, spread REAL,
  PRIMARY KEY (symbol, interval, bar_time, source)
);
"""

_HISTORY_CONFLICTS_DDL = """
CREATE TABLE IF NOT EXISTS history_conflicts (
  id INTEGER PRIMARY KEY,
  source TEXT NOT NULL, interval TEXT NOT NULL, symbol TEXT NOT NULL,
  bar_time TEXT NOT NULL, history_epoch TEXT NOT NULL,
  existing_json TEXT NOT NULL, incoming_json TEXT NOT NULL,
  existing_digest TEXT NOT NULL, incoming_digest TEXT NOT NULL,
  origin TEXT NOT NULL CHECK(origin IN ('import','sync','live_compare')),
  last_origin TEXT NOT NULL CHECK(last_origin IN ('import','sync','live_compare')),
  state TEXT NOT NULL DEFAULT 'open' CHECK(state IN ('open','kept','replaced','superseded')),
  first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
  seen_count INTEGER NOT NULL DEFAULT 1 CHECK(seen_count >= 1),
  first_run_id TEXT, last_run_id TEXT,
  resolved_at TEXT, resolved_by TEXT,
  resolution_action TEXT CHECK(resolution_action IN ('keep_existing','replace_with_incoming','supersede')),
  reason_ref TEXT, revision_id TEXT,
  bridge_verified_run_id TEXT,
  UNIQUE(source, interval, symbol, bar_time, history_epoch, existing_digest, incoming_digest)
);
"""

_HISTORY_SYNC_DDL = """
-- 評価用履歴の同期。run への参照は論理参照で、FK は張らない (詳細の保持 GC 後も識別子を残す)。
CREATE TABLE IF NOT EXISTS history_sync_runs (
  id TEXT PRIMARY KEY,
  request_id TEXT,
  owner TEXT NOT NULL,
  trigger TEXT NOT NULL CHECK(trigger IN ('manual','startup','scheduled','preclose','retry')),
  status TEXT NOT NULL CHECK(status IN ('running','ok','completed_with_gaps',
    'completed_with_conflicts','conflict_circuit_open','partial','failed','deferred',
    'interrupted')),
  rc INTEGER,
  source TEXT NOT NULL, interval TEXT NOT NULL,
  calendar_version TEXT NOT NULL, lookback_days INTEGER NOT NULL,
  history_epoch TEXT NOT NULL,
  t_utc TEXT NOT NULL, b_utc TEXT NOT NULL, e_utc TEXT NOT NULL,
  started_at TEXT NOT NULL, finished_at TEXT,
  series_total INTEGER NOT NULL DEFAULT 0, series_failed INTEGER NOT NULL DEFAULT 0,
  inserted INTEGER NOT NULL DEFAULT 0, unchanged INTEGER NOT NULL DEFAULT 0,
  conflicted_new INTEGER NOT NULL DEFAULT 0, conflicted_known INTEGER NOT NULL DEFAULT 0,
  requests INTEGER NOT NULL DEFAULT 0,
  failure_code TEXT, deferred_reason TEXT, unprocessed_json TEXT,
  unrecorded_series INTEGER NOT NULL DEFAULT 0,
  health TEXT,
  tombstone INTEGER NOT NULL DEFAULT 0 CHECK(tombstone IN (0,1))
);
CREATE INDEX IF NOT EXISTS idx_history_sync_runs_started ON history_sync_runs(started_at);
CREATE TABLE IF NOT EXISTS history_sync_series (
  id INTEGER PRIMARY KEY,
  run_id TEXT NOT NULL,
  op_seq INTEGER NOT NULL,
  operation TEXT NOT NULL CHECK(operation IN ('recent','gap')),
  generation INTEGER NOT NULL DEFAULT 1,
  symbol TEXT NOT NULL,
  range_kind TEXT NOT NULL,
  range_start TEXT NOT NULL, range_end TEXT NOT NULL,
  day_utc TEXT,
  status TEXT NOT NULL CHECK(status IN ('running','ok','completed_with_conflicts',
    'conflict_circuit_open','partial','failed','deferred')),
  inserted INTEGER NOT NULL DEFAULT 0, unchanged INTEGER NOT NULL DEFAULT 0,
  conflicted_new INTEGER NOT NULL DEFAULT 0, conflicted_known INTEGER NOT NULL DEFAULT 0,
  requests INTEGER NOT NULL DEFAULT 0,
  committed_prefix_end TEXT, next_cursor TEXT, last_committed_bar_time TEXT,
  error_code TEXT,
  started_at TEXT NOT NULL, finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_history_sync_series_run ON history_sync_series(run_id, op_seq);
CREATE TABLE IF NOT EXISTS history_sync_series_state (
  source TEXT NOT NULL, interval TEXT NOT NULL, symbol TEXT NOT NULL,
  last_processed_e TEXT,
  attempts INTEGER NOT NULL DEFAULT 0, next_retry_at TEXT,
  rr_cursor TEXT, last_health TEXT, last_error TEXT, last_run_id TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (source, interval, symbol)
);
CREATE TABLE IF NOT EXISTS history_sync_gaps (
  source TEXT NOT NULL, interval TEXT NOT NULL, symbol TEXT NOT NULL,
  day_utc TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('primary_exact','reference_suspected','unprocessed')),
  state TEXT NOT NULL DEFAULT 'open' CHECK(state IN ('open','resolved','expired')),
  missing_count INTEGER, detail_json TEXT,
  first_seen_at TEXT NOT NULL, last_observed_at TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, no_improve_count INTEGER NOT NULL DEFAULT 0,
  next_retry_at TEXT, resolution TEXT,
  first_run_id TEXT, last_run_id TEXT,
  PRIMARY KEY (source, interval, symbol, day_utc, kind)
);
-- 日別の run 集計 (永続)。series 詳細を 90 日で消した後も、日ごとの件数を復元できる。
CREATE TABLE IF NOT EXISTS history_sync_daily (
  day_utc TEXT NOT NULL, source TEXT NOT NULL, interval TEXT NOT NULL,
  runs INTEGER NOT NULL DEFAULT 0, runs_ok INTEGER NOT NULL DEFAULT 0,
  runs_with_gaps INTEGER NOT NULL DEFAULT 0, runs_with_conflicts INTEGER NOT NULL DEFAULT 0,
  runs_deferred INTEGER NOT NULL DEFAULT 0, runs_failed INTEGER NOT NULL DEFAULT 0,
  series_total INTEGER NOT NULL DEFAULT 0, series_failed INTEGER NOT NULL DEFAULT 0,
  inserted INTEGER NOT NULL DEFAULT 0, unchanged INTEGER NOT NULL DEFAULT 0,
  conflicted_new INTEGER NOT NULL DEFAULT 0, conflicted_known INTEGER NOT NULL DEFAULT 0,
  requests INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (day_utc, source, interval)
);
-- 中断した取得操作の再開点。固定した検査尾の始端と確定 prefix の終端を持ち、次回は尾と suffix だけを取る。
CREATE TABLE IF NOT EXISTS history_sync_resume (
  source TEXT NOT NULL, interval TEXT NOT NULL, symbol TEXT NOT NULL,
  op_key TEXT NOT NULL,
  range_start TEXT NOT NULL, range_end TEXT NOT NULL,
  tail_start TEXT NOT NULL, prefix_end TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (source, interval, symbol, op_key)
);
CREATE TABLE IF NOT EXISTS history_revisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL CHECK(kind IN ('replace_with_incoming')),
  source TEXT NOT NULL, interval TEXT NOT NULL, symbol TEXT NOT NULL, bar_time TEXT NOT NULL,
  history_epoch TEXT NOT NULL,
  conflict_id INTEGER NOT NULL,
  actor TEXT NOT NULL, created_at TEXT NOT NULL,
  reason_ref TEXT
);
"""

_IMPROVE_WAVES_DDL = """
-- expected=0 は初期設定が書く消費印 (slot を 1 件も持たない)。通常の wave は
-- expected>=1 で slot を expected 件持つ。
CREATE TABLE IF NOT EXISTS improve_waves (
  period_key TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  expected INTEGER NOT NULL
);
"""

_IMPROVE_WAVE_SLOTS_DDL = """
CREATE TABLE IF NOT EXISTS improve_wave_slots (
  wave_period_key TEXT NOT NULL REFERENCES improve_waves(period_key),
  k INTEGER NOT NULL,
  status TEXT NOT NULL
    CHECK(status IN ('reserved','claimed','running','done','failed')),
  mission_id INTEGER REFERENCES missions(id),
  spawn_attempts INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  PRIMARY KEY(wave_period_key, k)
);
"""

_PLUGIN_SWITCH_JOURNAL_DDL = """
CREATE TABLE IF NOT EXISTS plugin_switch_journal (
  op_id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK(kind IN ('approve','bless')),
  approval_id INTEGER NOT NULL,
  name TEXT NOT NULL,
  old_kind TEXT NOT NULL CHECK(old_kind IN ('absent','symlink')),
  old_target TEXT,
  temp_path TEXT NOT NULL,
  new_target TEXT NOT NULL,
  switch_required INTEGER NOT NULL,
  phase TEXT NOT NULL CHECK(phase IN
    ('preparing','versioned','recorded','switched','decided','reverted')),
  actor TEXT NOT NULL, updated_at TEXT NOT NULL
);
"""

_PLUGIN_SWITCH_JOURNAL_OPEN_UNIQUE_DDL = """
CREATE UNIQUE INDEX IF NOT EXISTS ix_plugin_switch_journal_open_name
  ON plugin_switch_journal(name)
  WHERE phase NOT IN ('decided', 'reverted');
"""

OPEN_PHASE_SQL = (
    "phase='intent' OR (phase='needs_retry' AND fail_reason='syscall_failed')"
)

_PLUGIN_DEPLOY_OPS_DDL = """
CREATE TABLE IF NOT EXISTS plugin_deploy_ops (
  op_id INTEGER PRIMARY KEY,
  op_kind TEXT NOT NULL CHECK(op_kind IN
    ('disable_symlink','rollback_symlink','retire_plain','revoke')),
  name TEXT NOT NULL,
  from_kind TEXT NOT NULL CHECK(from_kind IN ('symlink','plain','absent','none')),
  to_kind TEXT NOT NULL CHECK(to_kind IN ('absent','symlink','retired','none')),
  from_target TEXT, to_target TEXT, retired_path TEXT,
  subject_content_hash TEXT, subject_artifact_hash TEXT,
  target_content_hash TEXT, target_artifact_hash TEXT,
  approval_id INTEGER,
  revoke INTEGER NOT NULL CHECK(revoke IN (0,1)),
  revoke_row_id INTEGER,
  force INTEGER NOT NULL CHECK(force IN (0,1)),
  phase TEXT NOT NULL CHECK(phase IN ('intent','done','needs_retry','foreign')),
  fail_reason TEXT CHECK(fail_reason IN ('verify_failed','syscall_failed')),
  notify_attempted INTEGER NOT NULL CHECK(notify_attempted IN (0,1)),
  actor TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  CHECK(
    (op_kind='disable_symlink' AND from_kind='symlink' AND to_kind='absent'
     AND from_target IS NOT NULL AND to_target IS NULL AND retired_path IS NULL
     AND subject_content_hash IS NOT NULL AND subject_artifact_hash IS NOT NULL
     AND target_content_hash IS NULL AND target_artifact_hash IS NULL)
    OR
    (op_kind='rollback_symlink' AND to_kind='symlink' AND to_target IS NOT NULL
     AND retired_path IS NULL AND target_content_hash IS NOT NULL
     AND target_artifact_hash IS NOT NULL AND from_kind IN ('symlink','absent')
     AND ((from_kind='symlink' AND from_target IS NOT NULL
           AND subject_content_hash IS NOT NULL AND subject_artifact_hash IS NOT NULL)
          OR (from_kind='absent' AND from_target IS NULL
              AND subject_content_hash IS NULL AND subject_artifact_hash IS NULL
              AND revoke=0)))
    OR
    (op_kind='retire_plain' AND from_kind='plain' AND to_kind='retired'
     AND retired_path IS NOT NULL AND from_target IS NULL AND to_target IS NULL
     AND target_content_hash IS NULL AND target_artifact_hash IS NULL AND revoke=0)
    OR
    (op_kind='revoke' AND from_kind='none' AND to_kind='none'
     AND from_target IS NULL AND to_target IS NULL AND retired_path IS NULL
     AND subject_content_hash IS NOT NULL AND subject_artifact_hash IS NOT NULL
     AND target_content_hash IS NULL AND target_artifact_hash IS NULL
     AND approval_id IS NOT NULL AND revoke=1 AND force=0 AND phase='done')
  ),
  CHECK((revoke=1) = (revoke_row_id IS NOT NULL)),
  CHECK((phase='needs_retry') = (fail_reason IS NOT NULL)),
  CHECK(fail_reason IS NULL OR fail_reason!='syscall_failed' OR op_kind!='revoke'),
  CHECK(fail_reason IS NULL OR fail_reason!='verify_failed' OR op_kind='rollback_symlink'),
  CHECK(revoke=0 OR approval_id IS NOT NULL),
  CHECK(phase!='intent' OR notify_attempted=0)
);
"""

_PLUGIN_DEPLOY_OPS_OPEN_UNIQUE_DDL = f"""
CREATE UNIQUE INDEX IF NOT EXISTS ix_plugin_deploy_ops_open_name
  ON plugin_deploy_ops(name)
  WHERE {OPEN_PHASE_SQL};
"""

_PLUGIN_DEPLOY_OP_SIGNALS_DDL = """
CREATE TABLE IF NOT EXISTS plugin_deploy_op_signals (
  op_id INTEGER NOT NULL REFERENCES plugin_deploy_ops(op_id),
  signal_id INTEGER NOT NULL REFERENCES signals(id),
  status_at_link TEXT NOT NULL CHECK(status_at_link IN ('pending','claimed')),
  PRIMARY KEY(op_id, signal_id)
);
CREATE INDEX IF NOT EXISTS plugin_deploy_op_signals_signal_id
  ON plugin_deploy_op_signals(signal_id);
"""

# 履歴ガードの強行で始まった op の印。op と同じ transaction で書く。force_token は
# 開始の監査行 (activity) と同じ値で、op と監査行を結ぶ。人間の理由の本文は持たない。
_PLUGIN_DEPLOY_OP_HISTORY_FORCED_DDL = """
CREATE TABLE IF NOT EXISTS plugin_deploy_op_history_forced (
  op_id INTEGER PRIMARY KEY REFERENCES plugin_deploy_ops(op_id),
  target_artifact_hash TEXT NOT NULL,
  actor TEXT NOT NULL,
  forced_at TEXT NOT NULL,
  force_token TEXT NOT NULL
);
"""

_IMPROVEMENT_RUNS_MISSION_ID_UNIQUE_DDL = """
CREATE UNIQUE INDEX IF NOT EXISTS ix_improvement_runs_mission_id
  ON improvement_runs(mission_id)
  WHERE mission_id IS NOT NULL;
"""

# 候補台帳。`pair` は属性なので NULL を許す (indicator 候補は pair を持たない)。
# 既存 DB では table rebuild が要るため、DDL を `_migrate_candidate_archives`
# からも再利用できるよう定数として切り出す。追加列は末尾に置く。
_CANDIDATE_ARCHIVES_OUTCOMES = (
    "not_submitted", "pending", "approved", "rejected_by_human", "expired",
    "invalidated", "revoked", "unprofitable", "insufficient_trades",
    "gate_failed", "noop_copy", "duplicate_logic", "duplicate_metrics",
    "family_redirect")
_CANDIDATE_ARCHIVES_COLUMNS = (
    "id", "mission_id", "name", "content_hash", "artifact_hash",
    "archive_path", "pair", "metrics_json", "created_at", "logic_hash",
    "family_key", "outcome_class", "quality_flags", "relation")
_CANDIDATE_ARCHIVES_DDL = """
CREATE TABLE IF NOT EXISTS candidate_archives (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  mission_id INTEGER NOT NULL,
  name TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  artifact_hash TEXT NOT NULL,
  archive_path TEXT,
  pair TEXT,
  metrics_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  logic_hash TEXT,
  family_key TEXT,
  outcome_class TEXT NOT NULL DEFAULT 'not_submitted'
    CHECK (outcome_class IN (""" + ",".join(
        f"'{v}'" for v in _CANDIDATE_ARCHIVES_OUTCOMES) + """)),
  quality_flags TEXT NOT NULL DEFAULT '[]',
  relation TEXT NOT NULL DEFAULT '[]',
  UNIQUE(mission_id, artifact_hash)
);
"""

_SCHEMA = (_OHLCV_CACHE_DDL + _OHLCV_HISTORY_DDL + _HISTORY_CONFLICTS_DDL
           + _HISTORY_SYNC_DDL) + """
CREATE TABLE IF NOT EXISTS data_migrations (
  name TEXT PRIMARY KEY, applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS missions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  loop TEXT NOT NULL,            -- trade | improve | ask | reflection
  runner TEXT NOT NULL, model TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'running',
  trigger TEXT,                  -- cron | signal:<plugin> (Phase 2)。loop='trade' 以外は NULL
  output_json TEXT, transcript_json TEXT,
  started_at TEXT NOT NULL, finished_at TEXT
);
""" + _TRADE_INTENTS_DDL.format(name="trade_intents", ine="IF NOT EXISTS ") + """
CREATE TABLE IF NOT EXISTS orders (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  intent_id INTEGER REFERENCES trade_intents(id),
  approval_id INTEGER REFERENCES approval_requests(id),
  client_order_id TEXT UNIQUE,
  pair TEXT NOT NULL, direction TEXT NOT NULL,
  entry_type TEXT NOT NULL, horizon TEXT NOT NULL,
  status TEXT NOT NULL,
  quantity REAL, filled_quantity REAL DEFAULT 0,
  remaining_quantity REAL, avg_fill_price REAL,
  requested_price REAL, close_price REAL,
  stop_loss REAL, take_profit REAL,
  fees_swap REAL DEFAULT 0, realized_pnl REAL, close_reason TEXT,
  broker_order_id TEXT, broker_position_id TEXT, broker_synced_at TEXT,
  expires_at TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  filled_at TEXT, closed_at TEXT,
  entry_quote_rate REAL,         -- 発注の検査に使った決済通貨→口座通貨のレート
  fill_quote_rate REAL           -- 約定 (filled_at) の判断に使った決済通貨→口座通貨のレート
);
CREATE TABLE IF NOT EXISTS order_protection (
  order_id INTEGER PRIMARY KEY REFERENCES orders(id),
  applied_through TEXT,
  fill_bar_time TEXT,
  filled_effective_at TEXT,
  missing_bars INTEGER NOT NULL DEFAULT 0 CHECK (missing_bars >= 0),
  missing_from TEXT,
  deadline_at TEXT,
  close_price_at TEXT,
  close_price REAL,
  close_reason TEXT,
  close_basis TEXT CHECK (close_basis IS NULL OR close_basis IN
    ('bar', 'deadline_bar', 'late_bar', 'live_quote')),
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS order_uncertainties (
  order_id INTEGER NOT NULL REFERENCES orders(id),
  source TEXT NOT NULL, bar_time TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('sl','tp','both','limit','deadline','unknown')),
  open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL,
  decided_price REAL, decided_at TEXT, detected_at TEXT NOT NULL,
  PRIMARY KEY (order_id, source, bar_time)
);
CREATE TABLE IF NOT EXISTS order_uncertainty_notices (
  order_id INTEGER PRIMARY KEY REFERENCES orders(id),
  created_at TEXT NOT NULL, event_id INTEGER
);
CREATE TABLE IF NOT EXISTS reflections (
  order_id INTEGER PRIMARY KEY REFERENCES orders(id),
  content TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reflection_attempts (
  order_id INTEGER PRIMARY KEY REFERENCES orders(id),
  attempts INTEGER NOT NULL DEFAULT 0,
  last_attempt_at TEXT NOT NULL,
  last_reason TEXT
);
CREATE TABLE IF NOT EXISTS alert_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS account_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL, balance REAL NOT NULL, equity REAL NOT NULL,
  hwm REAL NOT NULL, cashflow REAL NOT NULL DEFAULT 0,
  source TEXT NOT NULL DEFAULT 'paper'
);
CREATE TABLE IF NOT EXISTS kill_switch_hwm_rebases (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  applied_at TEXT NOT NULL,
  generation INTEGER NOT NULL,
  latched_at TEXT,
  source_snapshot_id INTEGER NOT NULL UNIQUE REFERENCES account_snapshots(id),
  rebase_snapshot_id INTEGER NOT NULL UNIQUE REFERENCES account_snapshots(id),
  accepted_audit_id INTEGER NOT NULL UNIQUE REFERENCES ops_requests(id),
  digest_version INTEGER NOT NULL,
  preview_token TEXT NOT NULL,
  hwm_before REAL NOT NULL,
  hwm_after REAL NOT NULL,
  equity REAL NOT NULL,
  balance REAL NOT NULL,
  drawdown_pct REAL NOT NULL,
  threshold_pct REAL NOT NULL,
  cut REAL NOT NULL,
  cut_pct REAL NOT NULL,
  additional_headroom REAL NOT NULL
);
CREATE TRIGGER IF NOT EXISTS kill_switch_hwm_rebases_no_update
BEFORE UPDATE ON kill_switch_hwm_rebases BEGIN
  SELECT RAISE(ABORT, 'kill_switch_hwm_rebases is append-only');
END;
CREATE TRIGGER IF NOT EXISTS kill_switch_hwm_rebases_no_delete
BEFORE DELETE ON kill_switch_hwm_rebases BEGIN
  SELECT RAISE(ABORT, 'kill_switch_hwm_rebases is append-only');
END;
CREATE TABLE IF NOT EXISTS paper_dd_trips (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  tripped_at TEXT NOT NULL,
  source_snapshot_id INTEGER NOT NULL UNIQUE REFERENCES account_snapshots(id),
  cut_snapshot_id INTEGER NOT NULL UNIQUE REFERENCES account_snapshots(id),
  hwm_before REAL NOT NULL,
  hwm_after REAL NOT NULL,
  equity REAL NOT NULL,
  balance REAL NOT NULL,
  drawdown_pct REAL NOT NULL,
  threshold_pct REAL NOT NULL,
  cut REAL NOT NULL,
  cut_pct REAL NOT NULL
);
CREATE TRIGGER IF NOT EXISTS paper_dd_trips_no_update
BEFORE UPDATE ON paper_dd_trips BEGIN
  SELECT RAISE(ABORT, 'paper_dd_trips is append-only');
END;
CREATE TRIGGER IF NOT EXISTS paper_dd_trips_no_delete
BEFORE DELETE ON paper_dd_trips BEGIN
  SELECT RAISE(ABORT, 'paper_dd_trips is append-only');
END;
-- Task 12 Fix Round 1 (ユーザー裁定): snapshots.latest() の
-- `ORDER BY ts DESC, id DESC LIMIT 1` が無索引で全表スキャンになり、tick
-- 毎に呼ばれる実運用・バックテスト双方で行数に対し劣化する (O(n^2) 実測 —
-- cProfile で latest() が実行時間の 92%)。ASC インデックスで十分 (SQLite
-- は逆方向スキャン対応のため DESC 指定は不要)。
CREATE INDEX IF NOT EXISTS ix_account_snapshots_ts_id
  ON account_snapshots(ts, id);
CREATE TABLE IF NOT EXISTS improvement_backlog (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  idea TEXT NOT NULL,
  source TEXT NOT NULL,          -- user | agent | research
  status TEXT NOT NULL DEFAULT 'open',  -- open | selected | done | rejected
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
""" + _IMPROVEMENT_RUNS_V2_DDL + """
CREATE TABLE IF NOT EXISTS econ_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL, country TEXT NOT NULL, name TEXT NOT NULL,
  importance INTEGER NOT NULL DEFAULT 0,
  actual TEXT, forecast TEXT, previous TEXT,
  superseded_by INTEGER REFERENCES econ_events(id),
  UNIQUE (ts, country, name)
);
CREATE TABLE IF NOT EXISTS approval_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,            -- plugin (news_source 経路は 2026-09-07 廃止、tech_plugin/live_trade は将来枠)
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  -- pending | approved | rejected | expired | invalidated
  reason TEXT, decided_by TEXT, decided_at TEXT,
  message_id TEXT, expires_at TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS news_sources (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL UNIQUE,
  fetcher TEXT NOT NULL,         -- feed | web
  url TEXT NOT NULL UNIQUE,
  enabled INTEGER NOT NULL DEFAULT 0,
  added_by TEXT NOT NULL,        -- user | agent | request
  status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL
);
-- 取り込んだ記事の見出しと短い要約。検証の道具だけが読み、取引判断・振り返り・改善には渡さない
CREATE TABLE IF NOT EXISTS news_records (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  article_key TEXT NOT NULL,     -- RAG の ID の SHA-256 (URL は残さない)
  source_name TEXT NOT NULL,
  title TEXT NOT NULL,
  summary TEXT NOT NULL,
  title_key TEXT NOT NULL,       -- 切る前の見出しの SHA-256
  published_at TEXT,
  known_since TEXT NOT NULL,     -- この記事を知った時刻
  first_seen_at TEXT NOT NULL,   -- この見出しを初めて記録した時刻
  UNIQUE (article_key, title_key)
);
CREATE INDEX IF NOT EXISTS ix_news_records_first_seen ON news_records(first_seen_at);
-- 相場の見取り図の 1 時間足。見取り図だけが読み、取引判断・改善・発注・評価には渡さない
CREATE TABLE IF NOT EXISTS market_map_bars (
  symbol TEXT NOT NULL,          -- bridge の raw 名
  ts TEXT NOT NULL,              -- 足の始まり (UTC)
  open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL,
  volume REAL NOT NULL, spread REAL,
  received_at TEXT NOT NULL,
  PRIMARY KEY (symbol, ts)
);
-- 銘柄ごとの取得の進み。backfill_to / forward_from は取り終えた所、*_empty はその次の窓への
-- 足が足りなかった応答の回数
CREATE TABLE IF NOT EXISTS market_map_progress (
  symbol TEXT PRIMARY KEY,
  oldest_ts TEXT, newest_ts TEXT,
  backfill_done INTEGER NOT NULL DEFAULT 0,
  mismatch_count INTEGER NOT NULL DEFAULT 0,
  backfill_to TEXT,
  backfill_empty INTEGER NOT NULL DEFAULT 0,
  forward_from TEXT,
  forward_empty INTEGER NOT NULL DEFAULT 0
);
-- 相場の見取り図。作った時に見えていた値を 1 行ずつ足し、後から直さない
CREATE TABLE IF NOT EXISTS market_maps (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at TEXT NOT NULL,
  rules_version INTEGER NOT NULL,
  last_bar_at TEXT NOT NULL,         -- 使った最後の足の終わり (UTC)
  currencies_json TEXT NOT NULL,     -- 期間ごとの入った通貨
  result_json TEXT NOT NULL,
  quotes_json TEXT NOT NULL          -- 銘柄ごとの買値・売値・気配の時刻・受け取った時刻
);
CREATE INDEX IF NOT EXISTS ix_market_maps_last_bar ON market_maps(last_bar_at);
CREATE TABLE IF NOT EXISTS backtest_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  plugin_ref TEXT NOT NULL, content_hash TEXT NOT NULL, kind TEXT NOT NULL,
  pair TEXT NOT NULL, timeframe TEXT NOT NULL, source TEXT NOT NULL,
  base_interval TEXT NOT NULL DEFAULT '1m', params_json TEXT NOT NULL DEFAULT '{}',
  period_start TEXT NOT NULL, period_end TEXT NOT NULL,
  scope TEXT NOT NULL
    CHECK(scope IN ('in_sample','holdout_gate','human_custom')),
  issued_by TEXT NOT NULL CHECK(issued_by IN ('harness','human_cli')),
  metrics_json TEXT NOT NULL, settings_hash TEXT NOT NULL,
  core_commit TEXT NOT NULL, initial_balance REAL NOT NULL,
  created_at TEXT NOT NULL,
  mission_id INTEGER,
  variant TEXT NOT NULL DEFAULT 'candidate'
    CHECK(variant IN ('candidate','baseline','no_strategy')),
  ref_plugin_ref TEXT, ref_content_hash TEXT,
  mission_outcome TEXT,
  snapshot_id INTEGER, inputs_json TEXT,
  proposals_state TEXT, proposals_count INTEGER, design_json TEXT
);
CREATE TABLE IF NOT EXISTS strategy_proposals (
  run_id INTEGER PRIMARY KEY, proposals BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS analysis_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  params_json TEXT NOT NULL, trial_count INTEGER NOT NULL,
  source TEXT NOT NULL, created_at TEXT NOT NULL
);
""" + _CANDIDATE_ARCHIVES_DDL + """
""" + _SIGNALS_V3_DDL.format(name="signals", ine="IF NOT EXISTS ") + _PLUGIN_DEPLOY_OPS_DDL + _PLUGIN_DEPLOY_OPS_OPEN_UNIQUE_DDL + _PLUGIN_DEPLOY_OP_SIGNALS_DDL + _PLUGIN_DEPLOY_OP_HISTORY_FORCED_DDL + _ECON_SIGNAL_TABLES_DDL + """
-- プラン 9 束 C (codex 指摘の裏取り): prune_cache (store/ohlcv.py) の
-- `WHERE bar_time < ?` は PK (symbol, interval, bar_time, source) の先頭列に
-- 当たらず、autoindex のカバリングスキャンになる。定常状態では cutoff を
-- 跨ぐ行が毎分 4 行程度しかなく LIMIT に到達しないため、毎 tick (60s、
-- core_lock 保持下) 索引全体を走り切る。実測 (対象ゼロ、commit 込み、warm
-- 中央値): 20 万行 8.8ms / 100 万行 35.9ms → 索引後はいずれも 0.0055ms。
-- 書き込み側の劣化は実運用経路 (per-tick 4 bars upsert) で 30→33µs のノイズ。
CREATE INDEX IF NOT EXISTS ix_ohlcv_cache_bar_time
  ON ohlcv_cache(bar_time);
CREATE TABLE IF NOT EXISTS datafeed_outage_state (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  state TEXT NOT NULL,
  epoch INTEGER NOT NULL DEFAULT 0,
  confirmed INTEGER NOT NULL DEFAULT 0,
  entered_degraded_at TEXT,
  restricted_since TEXT,
  restricted_deadline_at TEXT,
  ready_streak INTEGER NOT NULL DEFAULT 0,
  pending_human_confirmation INTEGER NOT NULL DEFAULT 0,
  resume_requested_at TEXT,
  resume_acknowledge INTEGER NOT NULL DEFAULT 0,
  recovered_notified_epoch INTEGER,
  updated_at TEXT NOT NULL,
  resume_last_result TEXT,
  resume_last_result_at TEXT,
  resume_last_request_at TEXT,
  auto_healthy INTEGER,
  auto_healthy_at TEXT,
  manual_healthy INTEGER,
  manual_healthy_at TEXT,
  migration_confirmation_pending INTEGER NOT NULL DEFAULT 0,
  ready_since TEXT
);
-- 停止・再開待ち・要求の終端結果・復帰の発生記録。event 化の対応は event_id に持つ。
-- request_key は終端結果の三種類では消費した要求の時刻、それ以外は空文字
CREATE TABLE IF NOT EXISTS datafeed_outage_notices (
  epoch INTEGER NOT NULL,
  notice_state TEXT NOT NULL CHECK (notice_state IN
    ('stopped', 'awaiting_resume', 'resume_accepted', 'resume_rejected',
     'resume_already_ready', 'resumed')),
  request_key TEXT NOT NULL DEFAULT '',
  occurred_at TEXT NOT NULL,
  event_id INTEGER,
  PRIMARY KEY (epoch, notice_state, request_key)
);
-- gap_start の NULL は「その key はまだ足を見ていない」。source は記録時の保存先 (旧行は NULL)
CREATE TABLE IF NOT EXISTS datafeed_outage_gap (
  pair TEXT NOT NULL,
  interval TEXT NOT NULL,
  epoch INTEGER NOT NULL,
  gap_start TEXT,
  replay_through TEXT,
  source TEXT,
  PRIMARY KEY (pair, interval, epoch)
);
-- key/source ごとの facts。行が無い (保存の開始前) と列が NULL (まだ見ていない・停滞なし) は別
CREATE TABLE IF NOT EXISTS datafeed_outage_key_facts (
  pair TEXT NOT NULL,
  interval TEXT NOT NULL,
  source TEXT NOT NULL,
  observed_through TEXT,
  stall_start TEXT,
  last_attempt_ok INTEGER CHECK (last_attempt_ok IS NULL OR last_attempt_ok IN (0, 1)),
  updated_at TEXT NOT NULL,
  PRIMARY KEY (pair, interval, source)
);
-- 通常取得で見つけた、取得前水位以前で cache に無かった足。cache と同じ transaction で入り、検査の後に消す
CREATE TABLE IF NOT EXISTS datafeed_late_bars (
  pair TEXT NOT NULL,
  interval TEXT NOT NULL,
  source TEXT NOT NULL,
  bar_time TEXT NOT NULL,
  open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL,
  close REAL NOT NULL, volume REAL NOT NULL DEFAULT 0,
  detected_at TEXT NOT NULL,
  spread REAL,
  PRIMARY KEY (pair, interval, source, bar_time)
);
-- 接触・不明の確認待ちの参照 (注文・足時刻・種別)。価格・金額は持たない
CREATE TABLE IF NOT EXISTS datafeed_outage_contacts (
  epoch INTEGER NOT NULL,
  order_id INTEGER NOT NULL,
  bar_time TEXT NOT NULL,
  pair TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('sl', 'tp', 'both', 'limit', 'unknown')),
  detected_at TEXT NOT NULL,
  PRIMARY KEY (epoch, order_id, bar_time)
);
CREATE TABLE IF NOT EXISTS cron_cursor (
  pair TEXT NOT NULL,
  interval TEXT NOT NULL,
  bar_time TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (pair, interval)
);
CREATE TABLE IF NOT EXISTS mission_decision_bars (
  mission_id INTEGER NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
  pair TEXT NOT NULL,
  interval TEXT NOT NULL,
  bar_time TEXT NOT NULL,
  PRIMARY KEY (mission_id, pair, interval)
);
""" + _IMPROVE_WAVES_DDL + _IMPROVE_WAVE_SLOTS_DDL + _PLUGIN_SWITCH_JOURNAL_DDL + _PLUGIN_SWITCH_JOURNAL_OPEN_UNIQUE_DDL

_OPS_SCHEMA = """
CREATE TABLE IF NOT EXISTS ops_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id TEXT NOT NULL UNIQUE,
  endpoint TEXT NOT NULL,
  authenticated_principal TEXT NOT NULL,
  asserted_actor TEXT,
  peer_pid INTEGER,
  peer_exe TEXT,
  idempotency_key TEXT,
  body_sha256 TEXT NOT NULL,
  target_ref TEXT,
  phase TEXT NOT NULL CHECK(phase IN ('accepted','succeeded','failed','outcome_unknown')),
  result_code TEXT,
  job_id TEXT,
  response_json TEXT,
  created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS ops_requests_no_update
BEFORE UPDATE ON ops_requests BEGIN SELECT RAISE(ABORT, 'ops_requests is append-only'); END;
CREATE TRIGGER IF NOT EXISTS ops_requests_no_delete
BEFORE DELETE ON ops_requests BEGIN SELECT RAISE(ABORT, 'ops_requests is append-only'); END;
CREATE TABLE IF NOT EXISTS ops_idempotency (
  authenticated_principal TEXT NOT NULL,
  endpoint TEXT NOT NULL,
  idempotency_key TEXT NOT NULL,
  body_sha256 TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('accepted','succeeded','failed','outcome_unknown')),
  accepted_request_id TEXT NOT NULL,
  response_json TEXT,
  expires_at TEXT NOT NULL,
  PRIMARY KEY(authenticated_principal, endpoint, idempotency_key)
);
CREATE TABLE IF NOT EXISTS ops_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  code TEXT NOT NULL,
  ref TEXT NOT NULL,
  fields_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ops_events_code_ref ON ops_events(code, ref);
CREATE TABLE IF NOT EXISTS ops_policies (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id TEXT NOT NULL UNIQUE,
  directive TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS improve_run_notices (
  mission_id INTEGER PRIMARY KEY REFERENCES missions(id),
  trigger TEXT NOT NULL,
  result_code TEXT NOT NULL,
  reason_code TEXT,
  tool_calls INTEGER,
  observation_text TEXT,
  approval_id INTEGER,
  created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS improve_run_notices_no_update
BEFORE UPDATE ON improve_run_notices BEGIN SELECT RAISE(ABORT, 'improve_run_notices is append-only'); END;
CREATE TRIGGER IF NOT EXISTS improve_run_notices_no_delete
BEFORE DELETE ON improve_run_notices BEGIN SELECT RAISE(ABORT, 'improve_run_notices is append-only'); END;

CREATE TABLE IF NOT EXISTS improve_run_summaries (
  mission_id INTEGER PRIMARY KEY REFERENCES missions(id),
  summary_version INTEGER NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('ok','empty','build_failed')),
  summary_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS improve_run_summaries_no_update
BEFORE UPDATE ON improve_run_summaries BEGIN SELECT RAISE(ABORT, 'improve_run_summaries is append-only'); END;
CREATE TRIGGER IF NOT EXISTS improve_run_summaries_no_delete
BEFORE DELETE ON improve_run_summaries BEGIN SELECT RAISE(ABORT, 'improve_run_summaries is append-only'); END;
"""

# 週次の確定。1 週 1 行の記録と、その週の戦略別の集計・指標の棚卸しの 3 表で、同じ
# transaction で書き、後から変えない (UPDATE / DELETE は trigger が拒む)。
_WEEKLY_REVIEW_DDL = """
CREATE TABLE IF NOT EXISTS review_weeks (
  week TEXT PRIMARY KEY,
  window_end TEXT NOT NULL,
  finalized_at TEXT NOT NULL,
  evaluated_at TEXT,
  rule_version INTEGER NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('completed','aborted')),
  evaluation TEXT NOT NULL CHECK(evaluation IN ('normal','degraded','unevaluated')),
  degraded_json TEXT NOT NULL,
  inventory_state TEXT NOT NULL CHECK(inventory_state IN ('normal','indeterminate','none')),
  inventory_reason TEXT,
  stopped_json TEXT NOT NULL,
  abort_reason TEXT,
  snapshot_id INTEGER,
  inputs_json TEXT,
  overlap_json TEXT,
  CHECK((status='completed' AND evaluation IN ('normal','degraded')
         AND evaluated_at IS NOT NULL AND abort_reason IS NULL
         AND inventory_state IN ('normal','indeterminate'))
        OR (status='aborted' AND evaluation='unevaluated' AND evaluated_at IS NULL
            AND abort_reason IS NOT NULL AND inventory_state='none'))
);
CREATE TABLE IF NOT EXISTS strategy_review_weekly (
  week TEXT NOT NULL REFERENCES review_weeks(week),
  name TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  generation_source INTEGER NOT NULL,
  generation_op_id INTEGER NOT NULL,
  generation_started_at TEXT,
  state TEXT NOT NULL CHECK(state IN ('ok','undetermined','failed')),
  state_reason TEXT,
  first_decided_at TEXT,
  n INTEGER NOT NULL DEFAULT 0,
  wins INTEGER NOT NULL DEFAULT 0,
  losses INTEGER NOT NULL DEFAULT 0,
  flats INTEGER NOT NULL DEFAULT 0,
  r_profit REAL NOT NULL DEFAULT 0,
  r_loss REAL NOT NULL DEFAULT 0,
  series_json TEXT NOT NULL DEFAULT '{}',
  holes_json TEXT NOT NULL DEFAULT '{}',
  decisions_json TEXT NOT NULL DEFAULT '{}',
  concentration_json TEXT NOT NULL DEFAULT '{}',
  short_term_json TEXT NOT NULL DEFAULT '{}',
  approval_json TEXT,
  excess_value REAL,
  excess_low REAL,
  excess_high REAL,
  excess_count INTEGER,
  excess_reason TEXT,
  sign TEXT NOT NULL CHECK(sign IN
    ('indeterminate','insufficient','stop_candidate','near_zero','above_floor')),
  reasons_json TEXT NOT NULL DEFAULT '[]',
  PRIMARY KEY(week, name, content_hash, generation_source, generation_op_id)
);
CREATE TABLE IF NOT EXISTS plugin_inventory_weekly (
  week TEXT NOT NULL REFERENCES review_weeks(week),
  name TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('unused','indeterminate')),
  origin TEXT NOT NULL,
  conditions_json TEXT NOT NULL,
  proposable INTEGER NOT NULL CHECK(proposable IN (0,1)),
  not_proposable TEXT,
  is_new INTEGER NOT NULL DEFAULT 0 CHECK(is_new IN (0,1)),
  PRIMARY KEY(week, name)
);
CREATE TRIGGER IF NOT EXISTS review_weeks_no_update
BEFORE UPDATE ON review_weeks BEGIN SELECT RAISE(ABORT, 'review_weeks is append-only'); END;
CREATE TRIGGER IF NOT EXISTS review_weeks_no_delete
BEFORE DELETE ON review_weeks BEGIN SELECT RAISE(ABORT, 'review_weeks is append-only'); END;
CREATE TRIGGER IF NOT EXISTS strategy_review_weekly_no_update
BEFORE UPDATE ON strategy_review_weekly BEGIN
  SELECT RAISE(ABORT, 'strategy_review_weekly is append-only'); END;
CREATE TRIGGER IF NOT EXISTS strategy_review_weekly_no_delete
BEFORE DELETE ON strategy_review_weekly BEGIN
  SELECT RAISE(ABORT, 'strategy_review_weekly is append-only'); END;
CREATE TRIGGER IF NOT EXISTS plugin_inventory_weekly_no_update
BEFORE UPDATE ON plugin_inventory_weekly BEGIN
  SELECT RAISE(ABORT, 'plugin_inventory_weekly is append-only'); END;
CREATE TRIGGER IF NOT EXISTS plugin_inventory_weekly_no_delete
BEFORE DELETE ON plugin_inventory_weekly BEGIN
  SELECT RAISE(ABORT, 'plugin_inventory_weekly is append-only'); END;
"""

_IMPROVE_DIRECTIVE_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS improve_directives (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  state TEXT NOT NULL CHECK(state IN ('active','ended')),
  end_reason TEXT CHECK(end_reason IN ('used_up','deadline','consecutive_failures',
                                       'resource_exhausted','cancelled','idle_runs')),
  objective TEXT NOT NULL,
  created_at TEXT NOT NULL,
  deadline_at TEXT NOT NULL,
  ended_at TEXT,
  max_runs INTEGER CHECK(max_runs BETWEEN 1 AND 1000),  -- NULL は期限まで
  backend TEXT,
  model TEXT,
  check_failures INTEGER NOT NULL DEFAULT 0,
  check_failure TEXT,
  idle_limit INTEGER CHECK(idle_limit BETWEEN 1 AND 1000)  -- NULL は空振りで止めない
);
"""

_IMPROVE_DIRECTIVE_INDEXES = (
    """CREATE UNIQUE INDEX IF NOT EXISTS ix_improve_directives_active
  ON improve_directives(state) WHERE state='active'""",
)

_IMPROVE_DIRECTIVE_DDL = (
    _IMPROVE_DIRECTIVE_TABLE_DDL
    + "".join(f"{statement};\n" for statement in _IMPROVE_DIRECTIVE_INDEXES)
    + """
CREATE TABLE IF NOT EXISTS improve_directive_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  directive_id INTEGER NOT NULL REFERENCES improve_directives(id),
  no INTEGER NOT NULL,
  state TEXT NOT NULL
    CHECK(state IN ('reserved','running','completed','failed','interrupted')),
  mission_id INTEGER REFERENCES missions(id),
  started_at TEXT NOT NULL,
  finished_at TEXT,
  failure TEXT,
  idle INTEGER,  -- 空回りだったか。NULL は分からない
  UNIQUE(directive_id, no)
);
""")

_SUPERVISE_REQUEST_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS supervise_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL CHECK(kind IN ('strategy_stop','policy_add','policy_remove','policy_replace',
                                    'news_source_set','news_source_add',
                                    'settings_apply')),
  origin TEXT NOT NULL CHECK(origin IN ('supervisor','weekly')),
  state TEXT NOT NULL CHECK(state IN ('waiting','running','done','failed','rejected',
                                      'withdrawn','expired','invalidated','unknown')),
  target_key TEXT NOT NULL,
  target_json TEXT NOT NULL,
  snapshot_json TEXT NOT NULL,     -- 作成の時点の対象の状態 (決定のときに照合する)
  body TEXT,                       -- 方針の本文、追加するニュース源の URL、設定の候補の全文
  reason_text TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  decided_at TEXT, decided_by TEXT,
  decided_via TEXT CHECK(decided_via IN ('mcp','discord')),
  finished_at TEXT,
  outcome TEXT,
  week TEXT, name TEXT, content_hash TEXT, generation TEXT,
  stage TEXT CHECK(stage IN ('draining','handed_off')),  -- 設定の反映の段
  detail_json TEXT                 -- 結果の補足 (画面に出してよいものだけ)
);
"""

_SUPERVISE_REQUEST_INDEXES = (
    """CREATE UNIQUE INDEX IF NOT EXISTS ix_supervise_requests_waiting
  ON supervise_requests(target_key) WHERE state='waiting'""",
    """CREATE UNIQUE INDEX IF NOT EXISTS ix_supervise_requests_weekly
  ON supervise_requests(week, name, content_hash, generation) WHERE origin='weekly'""",
)

_SUPERVISE_REQUEST_DDL = (
    _SUPERVISE_REQUEST_TABLE_DDL
    + "".join(f"{statement};\n" for statement in _SUPERVISE_REQUEST_INDEXES)
    + """
CREATE TABLE IF NOT EXISTS supervise_tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  bucket TEXT NOT NULL,
  at TEXT NOT NULL,
  job_id TEXT,              -- 非同期の確認の job の番号
  outcome TEXT,             -- その終わりの語 (created か断った理由)
  request_id INTEGER        -- 作った依頼の番号
);
""")

TABLE_NAMES = frozenset({
    "order_protection",
    "order_uncertainties", "order_uncertainty_notices",
    "ohlcv_cache", "ohlcv_history", "history_conflicts", "history_sync_runs",
    "history_sync_series", "history_sync_series_state", "history_sync_gaps",
    "history_sync_resume", "history_sync_daily", "history_revisions", "data_migrations", "missions", "trade_intents", "orders",
    "reflections", "account_snapshots", "improvement_backlog",
    "improvement_runs", "econ_events", "approval_requests", "news_sources",
    "news_records", "market_map_bars", "market_map_progress", "market_maps",
    "backtest_runs", "analysis_runs", "signals", "reflection_attempts",
    "alert_state", "improve_waves", "improve_wave_slots", "plugin_switch_journal",
    "candidate_archives", "datafeed_outage_state", "datafeed_outage_gap",
    "datafeed_outage_notices", "datafeed_outage_key_facts", "datafeed_late_bars",
    "datafeed_outage_contacts",
    "cron_cursor", "mission_decision_bars",
    "ops_requests", "ops_idempotency", "ops_events", "ops_policies",
    "plugin_deploy_ops", "plugin_deploy_op_signals", "plugin_deploy_op_history_forced",
    "improve_run_notices",
    "improve_run_summaries", "signal_decisions", "signal_shadow", "signal_score_revisions",
    "ohlcv_slice_sets", "ohlcv_slices", "ohlcv_slice_generations", "econ_reaction_keys", "econ_reaction_values",
    "kill_switch_hwm_rebases", "paper_dd_trips",
    "review_weeks", "strategy_review_weekly", "plugin_inventory_weekly",
    "improve_directives", "improve_directive_runs",
    "supervise_requests", "supervise_tasks",
    "history_chunks", "history_snapshots", "history_snapshot_chunks",
    "strategy_proposals",
})


HWM_REBASE_SOURCE = "manual_ks_rebase"
AUTO_DD_CUT_SOURCE = "auto_dd_cut"
SNAPSHOT_SOURCES = ("paper", HWM_REBASE_SOURCE, AUTO_DD_CUT_SOURCE)


def read_hwm_rebase_ledger(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """HWM 付け替え台帳の読取り専用の写し (source snapshot の時刻つき)。"""
    return conn.execute(
        "SELECT l.id,l.applied_at,l.generation,l.latched_at,l.rebase_snapshot_id,"
        "l.source_snapshot_id,s.ts AS source_ts FROM kill_switch_hwm_rebases l "
        "LEFT JOIN account_snapshots s ON s.id=l.source_snapshot_id ORDER BY l.id").fetchall()


#: 累積 cut 率 (自動の作動と手動の付け直しの各回率の合計) の警告倍率 (今の閾値に対する)。
#: 警告のみで、止めない・拒否しない。
CUMULATIVE_CUT_WARNING_MULTIPLE = 3


def read_cut_totals(conn: sqlite3.Connection) -> dict:
    """HWM の cut の累積を 2 つの台帳から別々に読む (自動 = 作動の台帳、手動 = 付け直しの台帳)。

    ``auto`` / ``manual`` は回数・幅の合計・各回率の合計 (有限な行だけ)。``invalid`` は幅か率が
    有限な数でない行の数で、1 件でもあれば集計は信用できない (SQL の SUM は +inf と -inf を
    NULL にして 0 に化けさせるので、行ごとに読む)。``last_trip`` は直近の作動 (無ければ None)。"""
    def finite(value: object) -> bool:
        return type(value) in (int, float) and math.isfinite(value)

    def totals(table: str) -> dict:
        rows = conn.execute(f"SELECT cut, cut_pct FROM {table}").fetchall()
        good = [r for r in rows if finite(r[0]) and finite(r[1])]
        return {"count": len(rows), "cut": sum(r[0] for r in good),
                "cut_pct": sum(r[1] for r in good), "invalid": len(rows) - len(good)}
    last = conn.execute(
        "SELECT id, tripped_at, cut, cut_pct FROM paper_dd_trips "
        "ORDER BY id DESC LIMIT 1").fetchone()
    return {"auto": totals("paper_dd_trips"), "manual": totals("kill_switch_hwm_rebases"),
            "last_trip": None if last is None else {
                "id": last[0], "tripped_at": last[1],
                "cut": last[2] if finite(last[2]) else None,
                "cut_pct": last[3] if finite(last[3]) else None}}


def cumulative_cut_warning(cut_pct_sum: float, threshold_pct: float) -> bool:
    """累積率が今の閾値の 3 倍を厳密に超えたか (ちょうど 3 倍は警告なし)。
    非有限は、判断できないので警告の側に倒す。"""
    try:
        limit = CUMULATIVE_CUT_WARNING_MULTIPLE * float(threshold_pct)
        total = float(cut_pct_sum)
    except (TypeError, ValueError):
        return True
    if not (math.isfinite(limit) and math.isfinite(total)):
        return True
    return total > limit


def rollback_or_block(conn: sqlite3.Connection) -> None:
    """失敗した transaction を戻す。戻せなければ、後続の処理が途中の書込みを確定させない
    よう接続に commit を拒否させる。例外は出さない (呼び出し元は元の例外を返す)。"""
    try:
        conn.rollback()
    except Exception:  # noqa: BLE001 — 残りは下で封じる
        pass
    if conn.in_transaction:
        block = getattr(conn, "block_commit", None)
        if block is not None:
            block("transaction_residual")


class GuardedConnection(sqlite3.Connection):
    """commit を一時的に拒否できる接続。

    未確定の書込みが残った接続 (rollback に失敗した transaction) を、後続の
    どの処理も確定させないために使う。拒否中は SQLite の authorizer で
    ``COMMIT`` / ``END`` と ``RELEASE`` を prepare の層で拒否する (cursor 経由・
    コメント付き・``isolation_level`` / ``autocommit`` の変更に伴う暗黙の確定も
    止まる)。``commit()``・``with conn:``・``execute``・``executescript`` は
    加えて ``sqlite3.OperationalError`` で拒否する。rollback と ROLLBACK TO は
    guard 自体は拒否しない。``set_authorizer`` で利用者が入れた authorizer は
    拒否中も合成して働き、その制約は rollback の SQL にも適用される。拒否が
    立っていないときの挙動は素の接続と同じ。
    """

    _commit_block_reason: str | None = None
    _user_authorizer = None

    def _commit_guard_authorizer(self, action, arg1, arg2, database, trigger):
        if ((action == sqlite3.SQLITE_TRANSACTION and arg1 == "COMMIT")
                or (action == sqlite3.SQLITE_SAVEPOINT and arg1 == "RELEASE")):
            return sqlite3.SQLITE_DENY
        user = self._user_authorizer
        if user is None:
            return sqlite3.SQLITE_OK
        return user(action, arg1, arg2, database, trigger)

    def _install_authorizer(self) -> None:
        if self._commit_block_reason is not None:
            super().set_authorizer(self._commit_guard_authorizer)
        else:
            super().set_authorizer(self._user_authorizer)

    def set_authorizer(self, authorizer_callback) -> None:
        self._user_authorizer = authorizer_callback
        self._install_authorizer()

    def block_commit(self, reason: str) -> None:
        self._commit_block_reason = reason
        self._install_authorizer()

    def unblock_commit(self) -> None:
        self._commit_block_reason = None
        self._install_authorizer()

    @property
    def commit_blocked(self) -> bool:
        return self._commit_block_reason is not None

    def _refuse_if_blocked(self) -> None:
        if self._commit_block_reason is not None:
            raise sqlite3.OperationalError(
                f"commit refused: {self._commit_block_reason}")

    # 属性の変更は暗黙の確定を試みたうえで値だけ変わるため、拒否中は変えさせない。
    @property
    def isolation_level(self):
        return sqlite3.Connection.isolation_level.__get__(self)

    @isolation_level.setter
    def isolation_level(self, value) -> None:
        self._refuse_if_blocked()
        sqlite3.Connection.isolation_level.__set__(self, value)

    if hasattr(sqlite3.Connection, "autocommit"):
        @property
        def autocommit(self):
            return sqlite3.Connection.autocommit.__get__(self)

        @autocommit.setter
        def autocommit(self, value) -> None:
            self._refuse_if_blocked()
            sqlite3.Connection.autocommit.__set__(self, value)

    def commit(self) -> None:
        self._refuse_if_blocked()
        super().commit()

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self._refuse_if_blocked()
        return super().__exit__(exc_type, exc, tb)

    def execute(self, sql, *args, **kwargs):
        if self._commit_block_reason is None:
            return super().execute(sql, *args, **kwargs)
        if isinstance(sql, str) and sql.lstrip().upper().startswith(
                ("COMMIT", "END")):
            self._refuse_if_blocked()
        return super().execute(sql, *args, **kwargs)

    def executescript(self, sql_script):
        self._refuse_if_blocked()
        return super().executescript(sql_script)


def connect(db_path: Path, *, check_same_thread: bool = False,
            factory: type[sqlite3.Connection] = GuardedConnection
            ) -> sqlite3.Connection:
    # プラン 8 B 束: signals.py の claim_oldest/requeue/reclaim_expired は
    # RETURNING 句に依存する (SQLite 3.35.0 = 2021-03-12 以降)。古い
    # SQLite では RETURNING が構文エラーになり、失敗の意味が分かりにくい
    # (「claim できない」ではなく「SQL 構文エラー」として現れる) ため、
    # 接続確立時点で明示的に fail fast する。
    if sqlite3.sqlite_version_info < (3, 35, 0):
        raise RuntimeError(
            f"SQLite {sqlite3.sqlite_version} is too old (>= 3.35 required "
            "for signals.py RETURNING clauses)")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=check_same_thread,
                           factory=factory)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def connect_observer_readonly(db_path: Path, *, force_ro: bool = False) -> sqlite3.Connection:
    """観測専用 (`afx status` / `afx plugin list`) の読み取り接続。

    既定では `-wal` と `-shm` のどちらも無い (lstat で確認) DB を `immutable=1` で開く。
    sidecar を作らず、主 DB file も書かない。どちらか一方でもあれば daemon の
    WAL が残っているので `mode=ro` で開く (sidecar だけが変わりうる)。
    `force_ro=True` は、他の process が書込み中かもしれない DB (`afx status` の
    locked 経路) 向けで、sidecar の有無にかかわらず `mode=ro` だけで開き `immutable` を
    付けない (immutable は変更されない前提の宣言で、書込み中の DB では誤読になる)。
    開けなければ例外で、rw への fallback はしない。
    `db_path` が無ければ `FileNotFoundError`。DB の作成・journal_mode の変更・
    migration は行わない。busy は接続 1 回あたり最大 1 秒待つ。
    """
    if sqlite3.sqlite_version_info < (3, 35, 0):
        raise RuntimeError(
            f"SQLite {sqlite3.sqlite_version} is too old (>= 3.35 required)")
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"connect_observer_readonly requires an existing DB: {path}")
    resolved = path.resolve()
    has_sidecar = False
    for suffix in ("-wal", "-shm"):
        try:
            os.lstat(f"{resolved}{suffix}")
        except FileNotFoundError:
            continue
        has_sidecar = True
    mode = "mode=ro" if (force_ro or has_sidecar) else "mode=ro&immutable=1"
    uri = f"file:{quote(str(resolved), safe='/')}?{mode}"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False,
                           isolation_level=None, timeout=1.0)
    conn.row_factory = sqlite3.Row
    return conn


def connect_existing_rw(db_path: Path) -> sqlite3.Connection:
    """Open an existing database for mutation without ever creating it.

    This is intentionally separate from :func:`connect`: command-line news
    operations must not initialise a root as a side effect of an attempted
    edit.  The URI mode is the authority; the preliminary file check merely
    gives callers a stable error for the common missing-file case.
    """
    if sqlite3.sqlite_version_info < (3, 35, 0):
        raise RuntimeError(
            f"SQLite {sqlite3.sqlite_version} is too old (>= 3.35 required)")
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError("connect_existing_rw requires an existing DB")
    uri = f"file:{quote(str(path.resolve()), safe='/')}?mode=rw"
    try:
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    except sqlite3.OperationalError as exc:
        if "unable to open" in str(exc).lower():
            raise FileNotFoundError("connect_existing_rw requires an existing DB") from None
        raise
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
    except BaseException:
        conn.close()
        raise
    return conn


def connect_readonly(db_path: Path) -> sqlite3.Connection:
    """読み取り専用で SQLite に接続する (mission worker 子プロセス専用 —
    設計書 §3.4 codex I-7)。

    書き込み系 PRAGMA (journal_mode 等) は発行しない — 既に WAL で稼働中の
    親プロセスの DB を読むだけであり、モード変更は不要かつ RO 接続では
    そもそも失敗する。`-wal`/`-shm` ファイルは親プロセスが作成済み (稼働中
    サービスが前提) なので読み取り可能。

    `db_path` が存在しない場合は `FileNotFoundError` — RO 接続は「既に
    `init_db` 済みの DB」を前提とし、この関数自身はスキーマを作らない
    (子プロセスがスキーマを作る権限を持つべきではない)。
    """
    if sqlite3.sqlite_version_info < (3, 35, 0):
        raise RuntimeError(
            f"SQLite {sqlite3.sqlite_version} is too old (>= 3.35 required)")
    if not db_path.exists():
        raise FileNotFoundError(
            f"connect_readonly requires an already-initialized DB: {db_path}")
    # URI の path 部分を percent-encode して `?` / `#` を含むファイル名に対応する。
    # safe="/" は絶対パスの `/` を encode しない設定。
    encoded_path = quote(str(db_path), safe="/")
    uri = f"file:{encoded_path}?mode=ro"
    # isolation_level=None: autocommit mode — 読み取り専用なので buffering の
    # 必要がなく、即座にエラーを検出する (execute() で直ちに SQLite へ到達)。
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False,
                          isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, column: str,
                   ddl: str) -> None:
    """存在しない列を追加する (SQLite は ADD COLUMN IF NOT EXISTS を持たない)。

    init_db は CREATE TABLE IF NOT EXISTS なので、既存 DB のテーブル定義は
    更新されない。列追加は PRAGMA で検査して ALTER する必要がある。
    """
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column in cols:
        return
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")
    except sqlite3.OperationalError:
        # 検査の後で、同時に開いた別の process が足していれば済んでいる
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            raise


def _migrate_backtest_runs_outcome(conn: sqlite3.Connection) -> None:
    """旧 backtest_runs に Mission の終端結果列を冪等に追加する。"""
    _ensure_column(
        conn, "backtest_runs", "mission_outcome", "mission_outcome TEXT")


FLOAT_TOL = 1e-9
_FLOAT_TOL = FLOAT_TOL


def _values_match(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) < _FLOAT_TOL


# /code-review 2 周目 CR6 是正 (2026-09-12): `_values_match` の公開名。
# `ohlcv._close_enough` と `backtest_runs.find_matching_approved_metrics`
# の質検査比較は従来これと同じロジックをそれぞれ独立に複製していた
# (3 本目の複製は `backtest_runs._metric_value_matches` — 関数ローカルの
# `from agentic_fx.store.db import FLOAT_TOL` を呼び出しごとに再 import
# しており、`_values_match` が閉じ込めている frozen `_FLOAT_TOL` と異なり
# `db.FLOAT_TOL` の monkeypatch に追従してしまう意味論のズレがあった)。
# `_values_match` 自身の名前・frozen 挙動 (`tests/store/test_ohlcv.py:
# 112-117` が `db.FLOAT_TOL` を monkeypatch しても `_values_match` の
# 判定境界が変わらないことを pin している) は変えず、公開名の別名として
# 追加するだけにとどめる。
values_match = _values_match


def _backup_before_migration(conn: sqlite3.Connection, suffix: str, *,
                             from_new_connection: bool = False) -> None:
    """移行が必要と判定された時だけ、移行前スナップショットを取る。
    `suffix` は移行の種類ごとに別ファイルにするための識別子
    (Task 16: v1→v2 移行と v2→split 移行を別バックアップにする)。
    `from_new_connection` は、呼び出し側が書き込み tx を持っている間に
    取るとき用で、別接続から (tx 前の確定済みの状態を) 読んで写す。"""
    main = next((r for r in conn.execute("PRAGMA database_list")
                if r["name"] == "main"), None)
    db_file = main["file"] if main is not None else ""
    if not db_file:
        return
    src_path = Path(db_file)
    bak_path = src_path.with_name(src_path.name + suffix)
    if bak_path.exists():
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        bak_path = src_path.with_name(src_path.name + suffix + "." + timestamp)
    bak_conn = sqlite3.connect(bak_path)
    source = sqlite3.connect(src_path) if from_new_connection else conn
    try:
        source.backup(bak_conn)
    finally:
        bak_conn.close()
        if from_new_connection:
            source.close()
    _log.warning("ohlcv 移行前のバックアップを作成しました: %s", bak_path)


def _migrate_ohlcv_v2(conn: sqlite3.Connection) -> None:
    """ohlcv を v1 (PK: symbol,interval,bar_time) から v2 (source/spread 列・
    PK に source を含む) へ table rebuild する。

    SQLite は既存テーブルの PK を ALTER できないため rebuild が必要。
    `_ensure_column` (単純な列追加) とは別関数にしてある。

    トランザクション内で完結させる (BEGIN IMMEDIATE → RENAME → CREATE →
    INSERT..SELECT → DROP → COMMIT、例外時 ROLLBACK)。

    **F2 (fix round 1, codex Critical): 並行 migration の再検証**。
    呼び出し側 (init_db) の判定と、ここで実際に `BEGIN IMMEDIATE` の
    書き込みロックを取るまでの間に、別接続が先に移行を完了させている
    ことがある (2 プロセス/2 接続が同時に起動した場合等)。ロック取得後に
    もう一度「`source` 列あり かつ `ohlcv_v1` 無し (= 完全に移行済み)」を
    再検査し、真なら何もせず抜ける。再検査せずに再構築すると
    `INSERT..SELECT` が `source='yfinance'` に決め打ちしているため、既に
    複数 source が入っている v2 テーブルを壊す (dukascopy 等の一括
    インポート行が yfinance 名義に化ける)。

    途中失敗時の再開性:
    - RENAME 前に失敗 → ROLLBACK で v1 のまま。次回起動時は `source` 列なし
      と判定して最初からやり直す。
    - RENAME 後 (`ohlcv_v1` 存在) かつ v2 の `ohlcv` も存在する状態で失敗
      (DROP 前) → 次回起動時は `ohlcv` が既に v2 (source 列あり) なので
      「移行不要」に見えてしまう。それを防ぐため、呼び出し側 (init_db) は
      `source` 列の有無だけでなく `ohlcv_v1` の残存も見て、残っていれば
      INSERT..SELECT からやり直す (このテーブルは INSERT OR IGNORE で
      冪等)。

    **F3 (fix round 1, codex Critical): 再開の安全化**。上記の再開時、
    `INSERT OR IGNORE` は同一キーの行を無条件に無視する。無視された行が
    「本当に同じ値」なのか「v2 側に別の値が既に入っている (破損 / 想定外の
    書き込み)」なのかを区別せずに `ohlcv_v1` を DROP すると、後者を黙って
    捨てることになる。DROP の前に `ohlcv_v1` と `ohlcv` の同一キー行を
    JOIN して値を比較し、1 件でも不一致があれば `ohlcv_v1` を DROP せず
    例外を送出して停止する (バックアップからの復元と手動調査を促す)。
    `ohlcv_v1` が v1 形式 (source 列なし) なら合成 source は 'yfinance'
    固定、`ohlcv_v1` 自体が v2 形式で残っていた場合 (想定外だが F2 適用前の
    バイナリが作った残骸の可能性) は列をそのまま引き継いで比較する。

    実 DB 適用時のバックアップは `_backup_before_migration` (F8) が自動で
    取る (このバックアップは「移行前スナップショット」— F3 の例外時の
    手動復元先)。
    """
    _backup_before_migration(conn, ".bak-ohlcv-v2")
    conn.execute("BEGIN IMMEDIATE")
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(ohlcv)")}
        v1_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='ohlcv_v1'").fetchone() is not None
        if "source" in cols and not v1_exists:
            # F2: ロック取得までの間に別接続が移行を完了させていた。
            conn.commit()
            return
        if not v1_exists:
            conn.execute("ALTER TABLE ohlcv RENAME TO ohlcv_v1")
        conn.execute(_OHLCV_V2_DDL)

        v1_cols = {r["name"] for r in
                  conn.execute("PRAGMA table_info(ohlcv_v1)")}
        if "source" in v1_cols:
            # 想定外の残骸 (v2 形式のまま ohlcv_v1 になっている) — 列を
            # そのまま引き継ぐ
            conn.execute(
                "INSERT OR IGNORE INTO ohlcv (symbol, interval, bar_time, "
                "open, high, low, close, volume, source, spread) "
                "SELECT symbol, interval, bar_time, open, high, low, close, "
                "volume, source, spread FROM ohlcv_v1")
            join_source = "v2.source = v1.source"
            select_src = ("v1.source AS src_name, v1.spread AS spread1, "
                         "v2.spread AS spread2")
        else:
            conn.execute(
                "INSERT OR IGNORE INTO ohlcv (symbol, interval, bar_time, "
                "open, high, low, close, volume, source, spread) "
                "SELECT symbol, interval, bar_time, open, high, low, close, "
                "volume, 'yfinance', NULL FROM ohlcv_v1")
            join_source = "v2.source = 'yfinance'"
            select_src = ("'yfinance' AS src_name, NULL AS spread1, "
                         "v2.spread AS spread2")

        # F3: 同一キー行の値一致を検証する (INSERT OR IGNORE で無視された
        # 行が「同じ値だから無視された」のか「破損データと衝突して無視
        # された」のかを区別する)。fresh migration (ohlcv_v1 が今回の
        # RENAME で作られた場合) では ohlcv は直前まで空なので、JOIN は
        # 常に「自分がいま入れた行」同士の比較になり無条件に一致する。
        rows = conn.execute(
            f"SELECT v1.symbol, v1.interval, v1.bar_time, {select_src}, "
            "v1.open AS open1, v2.open AS open2, "
            "v1.high AS high1, v2.high AS high2, "
            "v1.low AS low1, v2.low AS low2, "
            "v1.close AS close1, v2.close AS close2, "
            "v1.volume AS volume1, v2.volume AS volume2 "
            "FROM ohlcv_v1 v1 JOIN ohlcv v2 "
            "ON v2.symbol = v1.symbol AND v2.interval = v1.interval "
            f"AND v2.bar_time = v1.bar_time AND {join_source}"
        ).fetchall()
        for r in rows:
            ok = (_values_match(r["open1"], r["open2"])
                  and _values_match(r["high1"], r["high2"])
                  and _values_match(r["low1"], r["low2"])
                  and _values_match(r["close1"], r["close2"])
                  and _values_match(r["volume1"], r["volume2"])
                  and _values_match(r["spread1"], r["spread2"]))
            if not ok:
                raise RuntimeError(
                    "ohlcv migration: ohlcv_v1 と ohlcv (v2) で値が一致しない"
                    f"行があります ({r['symbol']}/{r['interval']}/"
                    f"{r['bar_time']}/{r['src_name']})。ohlcv_v1 は温存しま"
                    "した。data/agentic.db.bak-ohlcv-v2 (または手動バック"
                    "アップ) からの復元と手動調査が必要です。")

        conn.execute("DROP TABLE ohlcv_v1")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _migrate_ohlcv_split(conn: sqlite3.Connection) -> None:
    """v2 単一テーブル `ohlcv` (source 列あり) を `ohlcv_cache`/
    `ohlcv_history` へ分割する (プラン 9 Task 16。設計書 §12「キャッシュと
    履歴をテーブルで分ける」)。

    source が LIVE_SOURCES ならキャッシュへ、それ以外 (IMPORT_SOURCES を
    含む) は履歴へ — **未知 source は履歴側へ隔離する** (fail-safe。履歴
    側は削除しないため、判断を誤っても失われない。設計書 §12 移行方針)。

    `_migrate_ohlcv_v2` と同型の再開安全パターン: BEGIN IMMEDIATE →
    存在検査 (無ければ既に完了 済み — 何もせず抜ける) → INSERT OR IGNORE →
    値一致検証 (F3 相当 — 無視された行が「同じ値だから」か「破損/想定外
    書き込みと衝突したから」かを区別する) → DROP → COMMIT。失敗時 ROLLBACK。

    `LIVE_SOURCES` は store/ohlcv.py にある (関数内 import — db.py と
    ohlcv.py の間に将来循環 import が生じても壊れないようにする防御的
    パターン。config.py の INTERVAL_MIN 関数内 import と同じ流儀)。
    """
    from agentic_fx.store.ohlcv import LIVE_SOURCES

    _backup_before_migration(conn, ".bak-ohlcv-split")
    conn.execute("BEGIN IMMEDIATE")
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='ohlcv'").fetchone() is not None
        if not exists:
            conn.commit()
            return
        # 移行先を自己完結で用意する。`init_db` は `_SCHEMA` を先に流すので
        # 通常は既にあるが、集合演算版は**両方のテーブルへ 1 文ずつ**流す
        # (旧実装は「その行に必要な側」しか触らなかった) ため、片側しか
        # 無い DB でも壊れないようにする。DDL は IF NOT EXISTS で冪等。
        # **`executescript` は使わない** — 実行前に暗黙の COMMIT を打つため、
        # 上で取った BEGIN IMMEDIATE の書き込みロックが落ちて、二重移行を
        # 防ぐ排他が無効になる。各定数は単一文なので `execute` で足りる。
        conn.execute(_OHLCV_CACHE_DDL)
        conn.execute(_OHLCV_HISTORY_DDL)

        # `_migrate_ohlcv_v2` と同じく**集合演算**で移す。旧実装は全行を
        # Python へ materialize し、1 行あたり 2 文 (INSERT + 検証 SELECT)
        # を発行していた。2 年分の 1m を 1 通貨ペアぶん持つ実 DB は ~75 万行
        # あり、BEGIN IMMEDIATE の書き込みロックを保持したまま 150 万文を
        # 流すことになる。移行はユーザーごとに 1 回きり・無人で走り、対象は
        # 最も大きくなりやすい DB なので、行数に依存しない形にする。
        live = sorted(LIVE_SOURCES)
        marks = ",".join("?" * len(live))
        conn.execute(
            "INSERT OR IGNORE INTO ohlcv_cache (symbol, interval, bar_time, "
            "open, high, low, close, volume, source) "
            "SELECT symbol, interval, bar_time, open, high, low, close, "
            f"volume, source FROM ohlcv WHERE source IN ({marks})", live)
        conn.execute(
            "INSERT OR IGNORE INTO ohlcv_history (symbol, interval, bar_time, "
            "open, high, low, close, volume, source, spread) "
            "SELECT symbol, interval, bar_time, open, high, low, close, "
            f"volume, source, spread FROM ohlcv WHERE source NOT IN ({marks})",
            live)

        # 値一致検証も JOIN で行い、**不一致の行だけ**を取り出す (通常は
        # 0 行なので行数に依存しない)。比較規則は `_values_match` と同じ —
        # 非 NULL 同士は絶対差が許容誤差未満なら一致、NULL 同士は一致、
        # 片側だけ NULL は不一致。
        num = " OR ".join(f"abs(o.{c} - t.{c}) >= {_FLOAT_TOL}"
                          for c in ("open", "high", "low", "close", "volume"))
        # 履歴側は spread も比較する。ohlcv_cache に spread 列は無いので
        # キャッシュ側は OHLCV 5 列のみ。5 列だけを見ると、spread だけ
        # 食い違う行が「一致」と判定されて旧 ohlcv が DROP され、旧 spread
        # が無警告で失われる (spread はバックテストのコスト計算に効く)。
        spread_mismatch = (
            "((o.spread IS NULL) <> (t.spread IS NULL) "
            "OR (o.spread IS NOT NULL AND t.spread IS NOT NULL "
            f"AND abs(o.spread - t.spread) >= {_FLOAT_TOL}))")
        bad = None
        for target, where, extra in (
                ("ohlcv_cache", f"o.source IN ({marks})", ""),
                ("ohlcv_history", f"o.source NOT IN ({marks})",
                 f" OR {spread_mismatch}")):
            bad = conn.execute(
                "SELECT o.symbol, o.interval, o.bar_time, o.source "
                f"FROM ohlcv o JOIN {target} t "
                "ON t.symbol = o.symbol AND t.interval = o.interval "
                "AND t.bar_time = o.bar_time AND t.source = o.source "
                f"WHERE {where} AND ({num}{extra}) LIMIT 1", live).fetchone()
            if bad is not None:
                break
        if bad is not None:
            raise RuntimeError(
                "ohlcv split migration: ohlcv と ohlcv_cache/ohlcv_history で"
                f"値が一致しない行があります ({bad['symbol']}/"
                f"{bad['interval']}/{bad['bar_time']}/{bad['source']})。ohlcv は"
                "温存しました。data/agentic.db.bak-ohlcv-split (または手動"
                "バックアップ) からの復元と手動調査が必要です。")

        conn.execute("DROP TABLE ohlcv")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _ohlcv_legacy_exists(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='ohlcv'").fetchone() is not None


def _migrate_signals_fk(conn: sqlite3.Connection) -> None:
    """signals.claimed_by_mission_id に missions(id) への FK を追加する
    table rebuild (設計書 §12 裁定 2026-08-11 / D5、プラン9 Task 13)。

    SQLite は既存テーブルへの ADD CONSTRAINT を持たないため rebuild が要る。
    移行前に残りうる宙吊り行 (参照先 missions 行が既に無い
    claimed_by_mission_id) を status ごとに修復してからコピーする —
    修復無しでコピーすると FK 違反になる。

    status ごとの修復規則 (D5):
    - claimed かつ宙吊り (claimed_by_mission_id が missions に実在しない
      **か、そもそも NULL** — 旧スキーマでは「claimed なのに owner が
      NULL」の行が残りうる。レビュー 1 周目 F1 で修正: 旧条件は
      `claimed_by_mission_id IS NOT NULL` を要求しており、owner が NULL
      のこの行を素通りさせていた。素通りすると `recover_interrupted` は
      owner で引くため拾えず lease 満了までは不可視になり、claimed_at
      も NULL の行は `reclaim_expired` (`datetime(claimed_at)` で選ぶ)
      でも回収されず永久滞留する): status='pending' +
      claimed_by_mission_id=NULL + claimed_at=NULL (lease 回収と同じ扱いに
      戻す)
    - consumed/abandoned かつ宙吊り: claimed_by_mission_id=NULL のみ
      (**終端状態を蘇らせない** — status も claimed_at も変えない)
    - pending: 元々 claimed_by_mission_id は NULL のため対象外

    **PRAGMA foreign_keys は BEGIN の外側でトグルする**。SQLite は
    トランザクション開始後の `PRAGMA foreign_keys` 変更を無視する (実測
    確認済み — BEGIN 後に発行した OFF は次の PRAGMA 読み出しでも ON の
    ままになる)。OFF にした後は成功・失敗を問わず finally で必ず ON に
    戻す — 戻し忘れると以降のプロセス全体で FK 保護が無効になる。

    修復後は `PRAGMA foreign_key_check(signals)` が空であることを検査して
    からコミットする (D5 逐語)。空でなければ repair ロジックの不備であり、
    黙って進めず例外にする。

    **移行前バックアップ (着手前検証・指揮者裁定で追加)**: `db.py` の他 2 つの
    table rebuild (`_migrate_ohlcv_v2` / `_migrate_ohlcv_split`) と規約を統一し、
    冪等ガードを通過した (= 実際に rebuild が走る) 場合にのみ
    `_backup_before_migration(conn, ".bak-signals-fk")` でスナップショットを取る。
    ガードで抜ける通常起動では呼ばれないため、毎起動のコストにはならない。
    suffix は移行の種類ごとに別ファイルにする規約 (`.bak-ohlcv-v2` /
    `.bak-ohlcv-split` と衝突させない)。

    **FK 再構築の警告:** `signals` は `plugin_deploy_op_signals` /
    `signal_decisions` / `signal_shadow` から参照される。`init_db` はこれらを
    `_SCHEMA` で先に作るので、通常の RENAME は子表の `REFERENCES signals` を
    `"signals_v1"` へ書き換え、DROP 後に宙吊りにする。RENAME の間だけ
    `legacy_alter_table=ON` にして子表の参照名を書き換えさせない (コピー後の
    新 `signals` を指したまま残る)。新しい rebuild は RENAME 先行を使わず
    「新名 CREATE → コピー → 旧表 DROP → 新表を本来名へ RENAME」の順序を使う
    (`_migrate_trade_intents_observability` / `_migrate_signals_v3`)。
    """
    fk_present = any(
        fk["table"] == "missions" and fk["from"] == "claimed_by_mission_id"
        for fk in conn.execute("PRAGMA foreign_key_list(signals)"))
    v1_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='signals_v1'").fetchone() is not None
    if fk_present and not v1_exists:
        return  # 既に移行済み

    _backup_before_migration(conn, ".bak-signals-fk")
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # F2 型の再検査: ロック取得までの間に別接続が移行を完了させて
            # いないか確認する。
            fk_present2 = any(
                fk["table"] == "missions"
                and fk["from"] == "claimed_by_mission_id"
                for fk in conn.execute("PRAGMA foreign_key_list(signals)"))
            v1_exists2 = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='signals_v1'").fetchone() is not None
            if fk_present2 and not v1_exists2:
                conn.commit()
                return

            if not v1_exists2:
                prior_legacy = conn.execute(
                    "PRAGMA legacy_alter_table").fetchone()[0]
                conn.execute("PRAGMA legacy_alter_table=ON")
                try:
                    conn.execute("ALTER TABLE signals RENAME TO signals_v1")
                finally:
                    conn.execute(
                        f"PRAGMA legacy_alter_table={1 if prior_legacy else 0}")
            conn.execute(_SIGNALS_V2_DDL)

            conn.execute(
                "INSERT OR IGNORE INTO signals "
                "(id, plugin, content_hash, pair, timeframe, bar_ts, kind, "
                "payload_json, status, claimed_by_mission_id, claimed_at, "
                "requeue_count, created_at) "
                "SELECT id, plugin, content_hash, pair, timeframe, bar_ts, "
                "kind, payload_json, "
                "CASE WHEN status='claimed' AND "
                "(claimed_by_mission_id IS NULL OR claimed_by_mission_id "
                "NOT IN (SELECT id FROM missions)) THEN 'pending' "
                "ELSE status END, "
                "CASE WHEN claimed_by_mission_id IS NOT NULL "
                "AND claimed_by_mission_id NOT IN (SELECT id FROM missions) "
                "THEN NULL ELSE claimed_by_mission_id END, "
                "CASE WHEN status='claimed' AND "
                "(claimed_by_mission_id IS NULL OR claimed_by_mission_id "
                "NOT IN (SELECT id FROM missions)) THEN NULL "
                "ELSE claimed_at END, "
                "requeue_count, created_at FROM signals_v1")

            copied = conn.execute(
                "SELECT COUNT(*) c FROM signals").fetchone()["c"]
            original = conn.execute(
                "SELECT COUNT(*) c FROM signals_v1").fetchone()["c"]
            if copied != original:
                raise RuntimeError(
                    "signals migration: 行数が一致しません "
                    f"(signals_v1={original}, signals={copied})。"
                    "OR IGNORE が想定外の重複と衝突した可能性があります。")

            violations = conn.execute(
                "PRAGMA foreign_key_check(signals)").fetchall()
            if violations:
                raise RuntimeError(
                    "signals migration: 修復後も FK 違反が残っています "
                    f"({len(violations)} 行): "
                    f"{[dict(v) for v in violations]}")

            conn.execute("DROP TABLE signals_v1")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _migrate_improvement_runs_v2(conn: sqlite3.Connection) -> None:
    """improvement_runs から pr_url 列を落とし、result に
    CHECK (approval|report) を追加する table rebuild (設計書 §12 / D7、
    プラン9 Task 19)。

    旧 PR 経路の廃止 (設計書改訂17) により result='pr' / pr_url は死んだ
    概念になった。**移行前に result='pr' OR pr_url IS NOT NULL の行が
    1 件でもあれば中断してエラーにする** — 現スキーマは result に CHECK が
    無いため `result='pr', pr_url=NULL` が合法であり、pr_url だけを見る
    ガードはこの行を見逃して不正値を新契約に持ち込む (codex I6)。

    **ガードは RENAME より前に置く (着手前検証 B3)**。migration 全体が
    rollback に包まれているため、ガードを RENAME の後に置いても事後状態
    (`pr_url` 列の有無) からは違いを観測できない — 実測で確認済み。順序は
    `test_improvement_runs_guard_runs_before_any_table_rebuild` が実行 SQL を
    直接観測して守る。

    **移行前バックアップ・FK トグル・行数一致ガード (着手前検証 B4)**:
    `db.py` の他 3 つの table rebuild (`_migrate_ohlcv_v2` = `.bak-ohlcv-v2` /
    `_migrate_ohlcv_split` = `.bak-ohlcv-split` / `_migrate_signals_fk` =
    `.bak-signals-fk`) と規約を統一する。
    - backup: 冪等ガードを通過した (= 実際に rebuild が走る) 場合のみ取る。
    - FK トグル: `improvement_runs.backlog_id` は `improvement_backlog(id)` を
      **参照する側** (子) なので、`INSERT..SELECT` で FK が再検証される。
      参照切れの `backlog_id` が 1 行でもあると素の IntegrityError で落ちる
      (実測確認済み) ため OFF にしてコピーし、成功・失敗を問わず `finally` で
      必ず ON へ戻す。**PRAGMA は BEGIN の外側でトグルする** (SQLite は
      トランザクション開始後の変更を無視する — Task 13 で実測済み)。
      なお Step 5 の「参照元が無いので RENAME 先行が成立する」は親側の話で
      正しく、ここで扱うのは子側という別の論点である。
    - 行数一致ガード: コピーは `INSERT OR IGNORE` なので id 衝突時に黙って
      捨てる。変異ノート #7 の理念 (「黙って捨てない」) を実効的に満たすため、
      コピー後に v1 との行数一致を検査する。

    **中断痕跡 (`improvement_runs_v1` 残存) は明示的に中断する (着手前検証
    M1)**: 残存表の行は新スキーマへコピーされていない可能性がある。黙って
    早期 return すると取り残した行を見捨てる経路になる (変異ノート #7 の
    理念に反する) ため、表名を名指しして raise する。
    `_migrate_signals_fk` が同じ状態から**自動再開する**のとは意図的に
    非対称: signals 側は「宙吊り行の修復」という決定論的なコピー規則を
    持つため v1 の行を機械的に持ち直せるが、こちらは v1 に旧 PR 経路の
    不正値 (`result='pr'` / `pr_url`) が混じっている可能性があり、それを
    黙って通すか捨てるかは人が判断すべき事項 (束 D 2 周目 /code-review で
    非対称の説明が無い点を指摘され追記)。
    """
    cols = {r["name"] for r in
           conn.execute("PRAGMA table_info(improvement_runs)")}
    v1_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='improvement_runs_v1'").fetchone() is not None
    if v1_exists:
        raise RuntimeError(
            "improvement_runs migration: 前回の移行が中断した痕跡 "
            "improvement_runs_v1 が残っています。この表の行は新スキーマへ"
            "コピーされていない可能性があり、黙って進めると失われます。"
            "手動で内容を確認し、退避または削除してから再実行してください。")
    if "pr_url" not in cols:
        return  # 既に移行済み

    _backup_before_migration(conn, ".bak-improvement-runs-v2")
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # F2 型の再検査: ロック取得までの間に別接続が移行を完了させて
            # いないか確認する。
            cols2 = {r["name"] for r in
                    conn.execute("PRAGMA table_info(improvement_runs)")}
            if "pr_url" not in cols2:
                conn.commit()
                return  # 別接続が先に移行済み

            # 移行対象データの検査は RENAME より前 — 中断時に旧テーブルへ
            # 一切触れない (黙って捨てず、対象行の id を名指しして中断する)。
            bad_rows = conn.execute(
                "SELECT id FROM improvement_runs "
                "WHERE result='pr' OR pr_url IS NOT NULL").fetchall()
            if bad_rows:
                ids = ", ".join(str(r["id"]) for r in bad_rows)
                raise RuntimeError(
                    "improvement_runs migration: 旧 PR 経路の行が残っています "
                    f"(result='pr' または pr_url が非NULL、id={ids})。新スキーマ"
                    "はこの値域を持てません。手動で調査・退避してから再実行して"
                    "ください。")

            conn.execute(
                "ALTER TABLE improvement_runs RENAME TO improvement_runs_v1")
            conn.execute(_IMPROVEMENT_RUNS_V2_DDL)
            conn.execute(
                "INSERT OR IGNORE INTO improvement_runs "
                "(id, backlog_id, result, approval_id, report_path, "
                "started_at, finished_at) "
                "SELECT id, backlog_id, result, approval_id, report_path, "
                "started_at, finished_at FROM improvement_runs_v1")

            copied = conn.execute(
                "SELECT COUNT(*) c FROM improvement_runs").fetchone()["c"]
            original = conn.execute(
                "SELECT COUNT(*) c FROM improvement_runs_v1").fetchone()["c"]
            if copied != original:
                raise RuntimeError(
                    "improvement_runs migration: 行数が一致しません "
                    f"(improvement_runs_v1={original}, "
                    f"improvement_runs={copied})。OR IGNORE が想定外の重複と"
                    "衝突した可能性があります。")

            conn.execute("DROP TABLE improvement_runs_v1")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _migrate_improvement_runs_mission_id_fk(conn: sqlite3.Connection) -> None:
    """裁定 D1 (2026-08-24): `improvement_runs.mission_id` に
    `missions(id)` への FK を追加する。

    2 経路: (a) `mission_id` 列がまだ無い DB (新規インストール含む) は
    `ALTER TABLE ADD COLUMN ... REFERENCES` で足りる (SQLite は新規列への
    REFERENCES 付与を許す — `tmp/review-bundleC/probe/probe_i1_fk.py` で
    実測確認済み)。(b) 列は既にあるが FK が無い DB (本裁定より前に
    `_ensure_column` で無 FK 追加された DB) は table rebuild が要る
    (`_migrate_signals_fk`/`_migrate_improvement_runs_v2` と同じ規約:
    FK トグルは BEGIN の外側・backup・行数一致ガード・
    `PRAGMA foreign_key_check`)。

    **中断 (abort) を選ぶ理由 — `_migrate_signals_fk` の「修復して続行」
    とは非対称。** signals の宙吊り行は `claimed`→`abandoned` 等、単一の
    決定論的な状態遷移規則で機械的に修復できる (どう直すべきかが自明)。
    一方 mission_id が宙吊りの `improvement_runs`/`improve_wave_slots` 行は
    「どの mission に紐付いていたか」という履歴情報そのものが失われている
    状態であり、機械的に選べる正しい修復先が無い (NULL に落とすと所属
    mission の追跡ができなくなり、D1 が塞ごうとした「所有者不明の行を
    静かに許す」問題を form を変えて再導入する)。判断が要る事項は人に
    委ねる方針 (`_migrate_improvement_runs_v2` と同じ理念) を踏襲し、
    中断してエラーメッセージで対象行を名指しする。
    `probe_i1_fk.py` は D1 適用前の環境で実際に宙吊り mission_id が
    作成できることを実測済みなので、この中断経路は実際のアップグレード
    パスで到達し得る (仮想的なコーナーケースではない)。
    """
    fk_present = any(
        fk["table"] == "missions" and fk["from"] == "mission_id"
        for fk in conn.execute("PRAGMA foreign_key_list(improvement_runs)"))
    if fk_present:
        return
    cols = {r["name"] for r in
           conn.execute("PRAGMA table_info(improvement_runs)")}
    if "mission_id" not in cols:
        conn.execute(
            "ALTER TABLE improvement_runs ADD COLUMN "
            "mission_id INTEGER REFERENCES missions(id)")
        return

    v1_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='improvement_runs_v1'").fetchone() is not None
    if v1_exists:
        raise RuntimeError(
            "improvement_runs migration (mission_id FK, D1): 前回の移行が"
            "中断した痕跡 improvement_runs_v1 が残っています。手動で内容を"
            "確認し、退避または削除してから再実行してください。")

    _backup_before_migration(conn, ".bak-improvement-runs-mission-fk")
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            fk_present2 = any(
                fk["table"] == "missions" and fk["from"] == "mission_id"
                for fk in conn.execute(
                    "PRAGMA foreign_key_list(improvement_runs)"))
            if fk_present2:
                conn.commit()
                return

            bad_rows = conn.execute(
                "SELECT id FROM improvement_runs WHERE mission_id IS NOT NULL "
                "AND mission_id NOT IN (SELECT id FROM missions)").fetchall()
            if bad_rows:
                ids = ", ".join(str(r["id"]) for r in bad_rows)
                raise RuntimeError(
                    "improvement_runs migration (mission_id FK, D1): "
                    f"参照先の missions 行が無い mission_id を持つ行があります "
                    f"(id={ids})。手動で調査・退避してから再実行してください。")

            conn.execute(
                "ALTER TABLE improvement_runs RENAME TO improvement_runs_v1")
            conn.execute(_IMPROVEMENT_RUNS_MISSION_ID_FK_DDL)
            # report_state (Task 8) は本 rebuild より前に追加され得る列 —
            # v1 に実在する場合のみコピーし、値を保持する (上の DDL コメント
            # 参照。無ければ DEFAULT 'none' に委ねる)。
            v1_cols = {r["name"] for r in
                      conn.execute("PRAGMA table_info(improvement_runs_v1)")}
            copy_cols = ["id", "backlog_id", "result", "approval_id",
                        "report_path", "mission_id", "started_at",
                        "finished_at"]
            if "report_state" in v1_cols:
                copy_cols.append("report_state")
            cols_sql = ", ".join(copy_cols)
            conn.execute(
                f"INSERT OR IGNORE INTO improvement_runs ({cols_sql}) "
                f"SELECT {cols_sql} FROM improvement_runs_v1")

            copied = conn.execute(
                "SELECT COUNT(*) c FROM improvement_runs").fetchone()["c"]
            original = conn.execute(
                "SELECT COUNT(*) c FROM improvement_runs_v1").fetchone()["c"]
            if copied != original:
                raise RuntimeError(
                    "improvement_runs migration (mission_id FK, D1): "
                    f"行数が一致しません (improvement_runs_v1={original}, "
                    f"improvement_runs={copied})。OR IGNORE が想定外の重複と"
                    "衝突した可能性があります。")

            violations = conn.execute(
                "PRAGMA foreign_key_check(improvement_runs)").fetchall()
            if violations:
                raise RuntimeError(
                    "improvement_runs migration (mission_id FK, D1): "
                    f"修復後も FK 違反が残っています ({len(violations)} 行): "
                    f"{[dict(v) for v in violations]}")

            conn.execute("DROP TABLE improvement_runs_v1")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _migrate_improve_wave_slots_mission_id_fk(conn: sqlite3.Connection) -> None:
    """裁定 D1 (2026-08-24): `improve_wave_slots.mission_id` に
    `missions(id)` への FK を追加する (`_migrate_improvement_runs_mission_id_fk`
    と同じ規約)。この表は `_SCHEMA` の直書き DDL でのみ作られる (`_ensure_column`
    経路が無い) ため、既存 DB は「列はあるが FK が無い」状態のみが起こり得る
    — rebuild 1 経路のみで足りる。"""
    fk_present = any(
        fk["table"] == "missions" and fk["from"] == "mission_id"
        for fk in conn.execute("PRAGMA foreign_key_list(improve_wave_slots)"))
    if fk_present:
        return

    v1_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='improve_wave_slots_v1'").fetchone() is not None
    if v1_exists:
        raise RuntimeError(
            "improve_wave_slots migration (mission_id FK, D1): 前回の移行が"
            "中断した痕跡 improve_wave_slots_v1 が残っています。手動で内容を"
            "確認し、退避または削除してから再実行してください。")

    _backup_before_migration(conn, ".bak-improve-wave-slots-mission-fk")
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            fk_present2 = any(
                fk["table"] == "missions" and fk["from"] == "mission_id"
                for fk in conn.execute(
                    "PRAGMA foreign_key_list(improve_wave_slots)"))
            if fk_present2:
                conn.commit()
                return

            bad_rows = conn.execute(
                "SELECT wave_period_key, k FROM improve_wave_slots "
                "WHERE mission_id IS NOT NULL "
                "AND mission_id NOT IN (SELECT id FROM missions)").fetchall()
            if bad_rows:
                ids = ", ".join(f"({r['wave_period_key']},{r['k']})"
                                for r in bad_rows)
                raise RuntimeError(
                    "improve_wave_slots migration (mission_id FK, D1): "
                    f"参照先の missions 行が無い mission_id を持つ slot があり"
                    f"ます ({ids})。手動で調査・退避してから再実行してください。")

            conn.execute(
                "ALTER TABLE improve_wave_slots RENAME TO improve_wave_slots_v1")
            conn.execute(_IMPROVE_WAVE_SLOTS_DDL)
            conn.execute(
                "INSERT OR IGNORE INTO improve_wave_slots "
                "(wave_period_key, k, status, mission_id, spawn_attempts, "
                "created_at, updated_at) "
                "SELECT wave_period_key, k, status, mission_id, "
                "spawn_attempts, created_at, updated_at "
                "FROM improve_wave_slots_v1")

            copied = conn.execute(
                "SELECT COUNT(*) c FROM improve_wave_slots").fetchone()["c"]
            original = conn.execute(
                "SELECT COUNT(*) c FROM improve_wave_slots_v1").fetchone()["c"]
            if copied != original:
                raise RuntimeError(
                    "improve_wave_slots migration (mission_id FK, D1): "
                    f"行数が一致しません (improve_wave_slots_v1={original}, "
                    f"improve_wave_slots={copied})。OR IGNORE が想定外の"
                    "重複と衝突した可能性があります。")

            violations = conn.execute(
                "PRAGMA foreign_key_check(improve_wave_slots)").fetchall()
            if violations:
                raise RuntimeError(
                    "improve_wave_slots migration (mission_id FK, D1): "
                    f"修復後も FK 違反が残っています ({len(violations)} 行): "
                    f"{[dict(v) for v in violations]}")

            conn.execute("DROP TABLE improve_wave_slots_v1")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _migrate_trade_intents_observability(conn: sqlite3.Connection) -> None:
    """trade_intents に action / reject_category 列と CHECK を足す table
    rebuild (設計書 D3、プラン9 Task 17)。

    **`trade_intents` は `orders.intent_id` から参照される側**なので RENAME
    先行は禁止 — SQLite は RENAME 時に `orders` の DDL 中の参照名まで書き換える
    (実測: `REFERENCES "trade_intents_v1"(id)` になる)。順序は
    「新名で CREATE → コピー → 旧表 DROP → 新表を本来名へ RENAME」。

    **`PRAGMA foreign_keys=OFF` が必須である (着手前検証 2026-08-15 — 実測)**。
    `orders` に子行が 1 件でもあると FK=ON 下の `DROP TABLE trade_intents` は
    `IntegrityError: FOREIGN KEY constraint failed` で落ちる。トグルは
    `BEGIN` の**外側**に置く (SQLite はトランザクション開始後の変更を無視する
    — `_migrate_signals_fk` と同じ規約)。成功・失敗を問わず finally で ON へ
    戻す。

    束 D 規約に合わせ、冪等ガードを通過した (= 実際に rebuild が走る) 場合に
    のみ `_backup_before_migration` でスナップショットを取り、行数一致ガードと
    `PRAGMA foreign_key_check` (**DB 全体** — trade_intents は参照される側
    なので自身の FK だけ見ても `orders.intent_id` の宙吊りを検出できない) を
    かけてからコミットする。

    **冪等ガードは 2 段**である (外側 early-return + BEGIN 内の再検査)。
    2 回目の rebuild は `INSERT ... SELECT ... NULL AS action` なので、
    ガードが効かないと**既に書かれた action / reject_category を全消去する**
    (`test_repeated_init_db_does_not_wipe_action_and_category` が守る)。

    **(レビュー 1 周目 F5)** 「rebuild が必要か」と「`trade_intents_new`
    残骸が残っているか」は別の判定である。旧実装は 2 つを 1 つの bool へ
    束ねていたため、**列は既に揃っているのに残骸だけが残っている**状態
    (rebuild 済みの別接続がロールバック等で `trade_intents_new` を消し
    忘れた場合) でも rebuild 分岐へ入ってしまい、`INSERT ... SELECT ...
    NULL AS action` が**揃っている `action`/`reject_category` を NULL 化
    する** (`test_leftover_new_table_does_not_trigger_destructive_rebuild`
    が守る)。列が揃っている場合は残骸の `DROP TABLE` だけを行い、rebuild
    へは進まない。外側・内側の 2 段ガードは同じ `_needs_rebuild()` /
    `_has_leftover_new_table()` の組を使う。

    CHECK の許可カテゴリ追加も既存 DB に反映するため、列だけでなく
    `sqlite_master.sql` の表定義本文が `_TRADE_INTENTS_DDL` と一致することも
    冪等ガードで確認する (`_table_definition_matches`)。
    """
    def _needs_rebuild() -> bool:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(trade_intents)")}
        return (not ({"action", "reject_category"} <= cols)
                or not _table_definition_matches(
                    conn, "trade_intents", _TRADE_INTENTS_DDL))

    def _has_leftover_new_table() -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='trade_intents_new'").fetchone() is not None

    if not _needs_rebuild() and not _has_leftover_new_table():
        return

    if not _needs_rebuild():
        # 列は揃っているが `trade_intents_new` が残骸として残っている
        # (レビュー 1 周目 F5) — rebuild はせず、残骸だけ DROP する。
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not _needs_rebuild() and _has_leftover_new_table():
                conn.execute("DROP TABLE trade_intents_new")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        return

    _backup_before_migration(conn, ".bak-trade-intents-observability")
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # ロック取得までの間に別接続が移行を完了させていないか再検査。
            if not _needs_rebuild():
                conn.commit()
                return
            if _has_leftover_new_table():
                conn.execute("DROP TABLE trade_intents_new")
            old_count = conn.execute(
                "SELECT COUNT(*) c FROM trade_intents").fetchone()["c"]
            old_cols = {
                r["name"] for r in conn.execute(
                    "PRAGMA table_info(trade_intents)")}
            # executescript は暗黙 commit し得るため migration transaction 内では使わない。
            conn.execute(_TRADE_INTENTS_DDL.format(
                name="trade_intents_new", ine=""))
            action_expr = "action" if "action" in old_cols else "NULL"
            category_expr = ("reject_category"
                             if "reject_category" in old_cols else "NULL")
            conn.execute(
                "INSERT INTO trade_intents_new "
                "(id,mission_id,payload_json,action,gate_result,reject_reason,"
                "reject_category,created_at) "
                f"SELECT id,mission_id,payload_json,{action_expr},gate_result,"
                f"reject_reason,{category_expr},created_at FROM trade_intents")
            new_count = conn.execute(
                "SELECT COUNT(*) c FROM trade_intents_new").fetchone()["c"]
            if new_count != old_count:
                raise RuntimeError(
                    "trade_intents migration: 行数が一致しません "
                    f"(旧={old_count}, 新={new_count})")
            conn.execute("DROP TABLE trade_intents")
            conn.execute("ALTER TABLE trade_intents_new RENAME TO trade_intents")
            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError(
                    "trade_intents migration: 移行後に FK 違反が残っています "
                    f"({len(violations)} 行): {[dict(v) for v in violations]}")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _strip_sql_comments(sql: str) -> str:
    """文字列リテラルの外にある `-- ...` と `/* ... */` を落とす。"""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in ("'", '"'):
            j = i + 1
            while j < n:
                if sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch:
                        j += 2
                        continue
                    break
                j += 1
            out.append(sql[i:j + 1])
            i = j + 1
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _canonical_sql_tokens(text: str) -> str:
    """CHECK 式の正規形。文字列リテラル (引用符つき) は 1 文字も変えず、
    リテラル外は空白を落としてキーワードの大小を畳む。語と語の間にだけ
    区切りの空白を残す。"""
    parts: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in ("'", '"'):
            j = i + 1
            while j < n:
                if text[j] == ch:
                    if j + 1 < n and text[j + 1] == ch:
                        j += 2
                        continue
                    break
                j += 1
            parts.append(text[i:j + 1])
            i = j + 1
        elif ch.isspace():
            i += 1
        elif ch.isalnum() or ch == "_":
            j = i
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            word = text[i:j].upper()
            if parts and (parts[-1][-1].isalnum() or parts[-1][-1] == "_"):
                parts.append(" ")
            parts.append(word)
            i = j
        else:
            parts.append(ch)
            i += 1
    return "".join(parts)


def _normalized_check_clauses(sql: str) -> list[str]:
    """DDL 本文の `CHECK(...)` 式を、コメントと空白を落とし、キーワードの
    大小を畳んで並べ替えた list で返す。列レベルと表レベルは区別せず集合
    として比べる。文字列リテラルの中は括弧も空白も大小もそのまま扱う。"""
    text = _strip_sql_comments(sql)
    clauses: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in ("'", '"'):
            j = i + 1
            while j < n:
                if text[j] == ch:
                    if j + 1 < n and text[j + 1] == ch:
                        j += 2
                        continue
                    break
                j += 1
            i = j + 1
            continue
        prev_ok = i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")
        if prev_ok and text[i:i + 5].upper() == "CHECK":
            k = i + 5
            while k < n and text[k].isspace():
                k += 1
            if k < n and text[k] == "(":
                depth, j, quote = 0, k, None
                while j < n:
                    c = text[j]
                    if quote:
                        if c == quote:
                            quote = None
                    elif c in ("'", '"'):
                        quote = c
                    elif c == "(":
                        depth += 1
                    elif c == ")":
                        depth -= 1
                        if depth == 0:
                            break
                    j += 1
                clauses.append(_canonical_sql_tokens(text[k:j + 1]))
                i = j + 1
                continue
        i += 1
    return sorted(clauses)


def _table_structure(conn: sqlite3.Connection, table: str) -> tuple | None:
    """表の構造 (列・FK・index・CHECK 式) を比較用の tuple にする。
    DDL 内のコメントや空白は含まない。表が無ければ None。"""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
        (table,)).fetchone()
    if row is None or row[0] is None:
        return None
    columns = tuple(
        (r[1], (r[2] or "").upper(), r[3], r[4], r[5])
        for r in conn.execute(f"PRAGMA table_info('{table}')"))
    fks = tuple(sorted(
        (r[2], r[3], r[4] or "", r[5], r[6], r[7])
        for r in conn.execute(f"PRAGMA foreign_key_list('{table}')")))
    indexes = []
    for idx in conn.execute(f"PRAGMA index_list('{table}')"):
        if not idx[2]:
            continue
        cols = tuple(c[2] for c in conn.execute(
            f"PRAGMA index_info('{idx[1]}')"))
        indexes.append((idx[2], idx[3], idx[4], cols))
    return (columns, fks, tuple(sorted(indexes)),
            tuple(_normalized_check_clauses(row[0])))


def _table_definition_matches(conn: sqlite3.Connection, table: str,
                              ddl_template: str) -> bool:
    """`table` の構造が `ddl_template` (`{ine}{name}` 型) の構造と一致するか。

    比べるのは列 (名前・型・NOT NULL・default・PK)、FK、UNIQUE な
    index、CHECK 式 (コメントと空白を除く)。DDL 文字列そのものは比べない
    ので、コメントや空白だけの変更では不一致にならない。列・CHECK・FK の
    どれかの意味が違えば不一致になる。"""
    actual = _table_structure(conn, table)
    if actual is None:
        return False
    scratch = sqlite3.connect(":memory:")
    try:
        scratch.execute(ddl_template.format(name=table, ine=""))
        expected = _table_structure(scratch, table)
    finally:
        scratch.close()
    return actual == expected


# signals を参照する子表。v3 rebuild の移行後 FK 検査はこの 3 本だけを
# 失敗の対象にし、他の表の既存違反は数えて警告に留める。
_SIGNALS_CHILD_TABLES = (
    "plugin_deploy_op_signals", "signal_decisions", "signal_shadow")


def _migrate_signals_v3(conn: sqlite3.Connection) -> None:
    """signals を v3 (`contract_version` / `abandon_reason` / `abandoned_at` と
    その CHECK) へ table rebuild する。

    `signals` は参照される側なので `_migrate_trade_intents_observability` と
    同じ順序を使う: FK を transaction の外で OFF → `BEGIN IMMEDIATE` →
    再検査 → `signals_new` を作る → 全行コピー → 行数照合 → 旧表 DROP →
    `signals_new` を `signals` へ RENAME → 子表 3 本の FK 検査 (他表の違反は警告のみ) → commit、
    finally で FK を ON に戻す。子表の `REFERENCES signals` は名前で解決
    されるので、RENAME 後は新表を指す。

    コピーでは既存の abandoned に `abandon_reason='legacy_unknown'`・
    `abandoned_at=NULL`、それ以外に両方 NULL、`contract_version` に NULL を
    入れる。旧表が既にこれらの列を持つ (CHECK 本文だけが違う) 場合は値を
    引き継ぎ、abandoned で理由が NULL の行だけを `legacy_unknown` にする。
    AUTOINCREMENT の採番済み最大値 (`sqlite_sequence`) も引き継ぐ。

    冪等ガードは列ではなく表定義本文の一致 (`_table_definition_matches`) で
    見る。一致していれば rebuild しない (2 回目の初期化は行を変えない)。
    `signals_new` の残骸だけが残っていればそれを DROP する。
    """
    def _needs_rebuild() -> bool:
        return not _table_definition_matches(conn, "signals", _SIGNALS_V3_DDL)

    def _has_leftover_new_table() -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='signals_new'").fetchone() is not None

    if not _needs_rebuild() and not _has_leftover_new_table():
        return

    conn.commit()
    if not _needs_rebuild():
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not _needs_rebuild() and _has_leftover_new_table():
                conn.execute("DROP TABLE signals_new")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        return

    _backup_before_migration(conn, ".bak-signals-v3")
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not _needs_rebuild():
                conn.commit()
                return
            if _has_leftover_new_table():
                conn.execute("DROP TABLE signals_new")
            old_cols = {r["name"] for r in conn.execute(
                "PRAGMA table_info(signals)")}
            old_count = conn.execute(
                "SELECT COUNT(*) FROM signals").fetchone()[0]
            seq_row = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name='signals'"
            ).fetchone()
            conn.execute(_SIGNALS_V3_DDL.format(name="signals_new", ine=""))
            contract_expr = ("contract_version"
                             if "contract_version" in old_cols else "NULL")
            reason_expr = (
                "CASE WHEN status='abandoned' THEN "
                + ("COALESCE(abandon_reason,'legacy_unknown')"
                   if "abandon_reason" in old_cols else "'legacy_unknown'")
                + " END")
            at_expr = ("CASE WHEN status='abandoned' THEN abandoned_at END"
                       if "abandoned_at" in old_cols else "NULL")
            columns = ",".join(_SIGNALS_V2_COLUMNS)
            conn.execute(
                f"INSERT INTO signals_new ({columns},contract_version,"
                f"abandon_reason,abandoned_at) SELECT {columns},"
                f"{contract_expr},{reason_expr},{at_expr} FROM signals")
            new_count = conn.execute(
                "SELECT COUNT(*) FROM signals_new").fetchone()[0]
            if new_count != old_count:
                raise RuntimeError(
                    "signals v3 migration: 行数が一致しません "
                    f"(旧={old_count}, 新={new_count})")
            conn.execute("DROP TABLE signals")
            conn.execute("ALTER TABLE signals_new RENAME TO signals")
            if seq_row is not None:
                updated = conn.execute(
                    "UPDATE sqlite_sequence SET seq=max(seq, ?) "
                    "WHERE name='signals'", (seq_row[0],)).rowcount
                if updated == 0:
                    conn.execute(
                        "INSERT INTO sqlite_sequence (name, seq) "
                        "VALUES ('signals', ?)", (seq_row[0],))
            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            mine = [tuple(v) for v in violations
                    if v[0] in _SIGNALS_CHILD_TABLES]
            if mine:
                raise RuntimeError(
                    "signals v3 migration: 移行後に FK 違反が残っています "
                    f"({len(mine)} 行): {mine}")
            if len(violations) > len(mine):
                _log.warning(
                    "signals v3 migration: signals と無関係の表に既存の FK "
                    "違反が %d 行あります (移行は続行): %s",
                    len(violations) - len(mine),
                    sorted({v[0] for v in violations
                            if v[0] not in _SIGNALS_CHILD_TABLES}))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _apply_data_migration_once(
        conn: sqlite3.Connection, name: str,
        migrate: Callable[[sqlite3.Connection], None]) -> bool:
    """`data_migrations` に `name` が無いときだけ `migrate` を 1 回適用して
    `name` を記録する。適用したら True、記録済みなら何もせず False。

    `migrate` は commit しない。`BEGIN IMMEDIATE` の中で記録の有無を確かめて
    から適用と記録を同じ transaction で commit するので、並行する起動が
    二重に適用することはなく、失敗すれば記録も残らない (次回やり直す)。"""
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("SELECT 1 FROM data_migrations WHERE name=?",
                        (name,)).fetchone() is not None:
            conn.commit()
            return False
        migrate(conn)
        conn.execute(
            "INSERT INTO data_migrations(name, applied_at) VALUES (?, ?)",
            (name, datetime.now(timezone.utc).isoformat()))
        conn.commit()
        return True
    except BaseException:
        conn.rollback()
        raise


def _signal_data_migrations() -> tuple[
        tuple[str, Callable[[sqlite3.Connection], None]], ...]:
    """v3 schema を前提に、rebuild の直後に順に適用する signals の data
    migration の `(name, 関数)`。各関数は commit せず、
    `_apply_data_migration_once` が name を記録して 2 回目を no-op にする。
    store 側の関数は循環 import を避けるためここで import する。"""
    from agentic_fx.store.signals import normalize_legacy_strategy_payloads
    return (("normalize_strategy_payloads_v1", normalize_legacy_strategy_payloads),)


def _migrate_signals(conn: sqlite3.Connection) -> None:
    """signals の schema と data を順に現行へ移す: FK 追加前の旧表を v2 へ
    (`_migrate_signals_fk`) → v3 rebuild (`_migrate_signals_v3`) → v3 を前提
    にした data migration (`_signal_data_migrations`)。"""
    _migrate_signals_fk(conn)
    _migrate_signals_v3(conn)
    for name, migrate in _signal_data_migrations():
        _apply_data_migration_once(conn, name, migrate)


_LEGACY_PLUGIN_APPROVAL_REQUIRED_KEYS = (
    "candidate_origin", "candidate_path", "artifact_hash")


def _migrate_legacy_plugin_approval_payloads(conn: sqlite3.Connection) -> None:
    """§5.5: プラン10 導入前に作られた `kind='plugin'` の pending approval で
    `candidate_origin`/`candidate_path`/`artifact_hash` のいずれかを欠く行を
    `invalidated(legacy_payload_requires_resubmit)` に確定させる。

    **pending を自動で terminal 化する唯一の箇所** (§5.5 逐語)。以後の
    起動では対象行が status='pending' でなくなっているため冪等 (no-op)。
    終端済み行・3 フィールド完備の pending 行・kind != 'plugin' の行には
    触れない。live からの候補推測はしない (payload をそのまま invalidate
    するのみ)。

    **codex I4 是正 (2026-08-24)**: 設計書 §5.5 逐語どおり、単一 API
    `approvals.apply_decision(status='invalidated', reason=
    'legacy_payload_requires_resubmit')` を経由する — 直打ち UPDATE を
    やめる。これにより payload に `backlog_id` を含む legacy 行は
    `apply_approval_outcome` を通じて backlog も同一 tx で `observation`/
    `last_result='invalidated'` に収束する (legacy_id 無し payload は
    `apply_decision` 内の no-op 経路のまま — 今日時点では空振りだが、単一
    API 規律を守ることで将来 backlog_id 付き legacy payload が現れても
    正しく遷移する)。activity/通知の追加は `init_db` が activity・通知
    seam を受け取らないため設計裁定待ち (D の対象外、別途起票)。
    """
    from agentic_fx.store import approvals as approvals_mod

    rows = conn.execute(
        "SELECT id, payload_json FROM approval_requests "
        "WHERE kind='plugin' AND status='pending'").fetchall()
    now_dt = datetime.now(timezone.utc)
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            payload = {}
        # L43: `k in payload` は存在のみを見るため、空文字のような偽値を
        # 新形式と誤認してしまう — 真値判定 (`payload.get(k)`) に直す。
        if all(payload.get(k) for k in _LEGACY_PLUGIN_APPROVAL_REQUIRED_KEYS):
            continue  # 新形式 (3 フィールド完備) — 対象外
        approvals_mod.apply_decision(
            conn, row["id"], "invalidated", decided_by="system:migration",
            now=now_dt, reason="legacy_payload_requires_resubmit",
            commit=False)
        # R10 (裁定): 対象行ごとに WARNING を出す
        _log.warning(
            "plugin approval id=%s invalidated by legacy-payload migration "
            "(missing %s)", row["id"],
            [k for k in _LEGACY_PLUGIN_APPROVAL_REQUIRED_KEYS
             if not payload.get(k)])


def init_db(conn: sqlite3.Connection, *, root: Path | None = None) -> None:
    """スキーマを作り、旧形式なら移行する。

    `root` は旧候補台帳の archive (`<root>/plugins/_archive/...`) から
    `logic_hash` / `family_key` を再計算するために使う。省略時は再計算せず
    NULL のままにする (次に root つきで呼ばれたときに埋める)。"""
    conn.executescript(_SCHEMA)
    conn.executescript(_OPS_SCHEMA)
    conn.executescript(_WEEKLY_REVIEW_DDL)
    conn.executescript(_IMPROVE_DIRECTIVE_DDL)
    conn.executescript(_SUPERVISE_REQUEST_DDL)
    conn.executescript(history_snapshot.DDL)
    if _ohlcv_legacy_exists(conn):
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(ohlcv)")}
        v1_leftover = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='ohlcv_v1'").fetchone() is not None
        if "source" not in cols or v1_leftover:
            _migrate_ohlcv_v2(conn)     # v1 → v2 (既存、無変更)
        _migrate_ohlcv_split(conn)      # v2 → ohlcv_cache/ohlcv_history (新設)
    _migrate_ohlcv_cache_purge_pre_closed_v1(conn)
    _ensure_column(conn, "ohlcv_cache", "spread", "spread REAL")
    _ensure_column(conn, "datafeed_late_bars", "spread", "spread REAL")
    _ensure_column(conn, "missions", "trigger", "trigger TEXT")
    _ensure_column(conn, "orders", "entry_quote_rate", "entry_quote_rate REAL")
    _ensure_column(conn, "orders", "fill_quote_rate", "fill_quote_rate REAL")
    _ensure_column(conn, "history_conflicts", "bridge_verified_run_id",
                   "bridge_verified_run_id TEXT")
    _ensure_column(conn, "econ_events", "superseded_by",
                   "superseded_by INTEGER REFERENCES econ_events(id)")
    _migrate_signals(conn)
    _migrate_improvement_runs_v2(conn)  # Task 19 (追加するのはこの 1 行だけ)
    _migrate_trade_intents_observability(conn)   # Task 17
    # --- プラン 10 Task 8 ここから ---
    _ensure_column(conn, "improvement_backlog", "attempts",
                   "attempts INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "improvement_backlog", "last_result", "last_result TEXT")
    _migrate_improvement_runs_mission_id_fk(conn)   # 裁定 D1 (2026-08-24)
    _ensure_column(conn, "backtest_runs", "mission_id", "mission_id INTEGER")
    _ensure_column(conn, "backtest_runs", "base_interval",
                   "base_interval TEXT NOT NULL DEFAULT '1m'")
    _ensure_column(conn, "backtest_runs", "params_json",
                   "params_json TEXT NOT NULL DEFAULT '{}'")
    for name, kind in (("excess_value", "REAL"), ("excess_low", "REAL"),
                       ("excess_high", "REAL"), ("excess_count", "INTEGER"),
                       ("excess_reason", "TEXT")):
        _ensure_column(conn, "strategy_review_weekly", name, f"{name} {kind}")
    _ensure_column(conn, "analysis_runs", "mission_id", "mission_id INTEGER")
    conn.execute(_IMPROVEMENT_RUNS_MISSION_ID_UNIQUE_DDL)
    _migrate_improve_wave_slots_mission_id_fk(conn)  # 裁定 D1 (2026-08-24)
    _ensure_column(
        conn, "improvement_runs", "report_state",
        "report_state TEXT NOT NULL DEFAULT 'none' "
        "CHECK(report_state IN ('none','prepared','published','failed'))")
    # `trigger` は improvement_runs を作り直す 2 つの移行 (`_migrate_improvement_
    # runs_v2` と `_migrate_improvement_runs_mission_id_fk`) の後に足す。
    # 作り直しの DDL はこの列を持たないので、先に足すと値が黙って消える。
    _ensure_column(conn, "improvement_runs", "trigger", "trigger TEXT")
    _ensure_column(
        conn, "backtest_runs", "variant",
        "variant TEXT NOT NULL DEFAULT 'candidate' "
        "CHECK(variant IN ('candidate','baseline','no_strategy'))")
    _ensure_column(conn, "backtest_runs", "ref_plugin_ref", "ref_plugin_ref TEXT")
    _ensure_column(conn, "backtest_runs", "ref_content_hash", "ref_content_hash TEXT")
    _migrate_backtest_runs_outcome(conn)
    for table in ("backtest_runs", "review_weeks"):
        _ensure_column(conn, table, "snapshot_id", "snapshot_id INTEGER")
        _ensure_column(conn, table, "inputs_json", "inputs_json TEXT")
    _ensure_column(conn, "backtest_runs", "proposals_state", "proposals_state TEXT")
    _ensure_column(conn, "backtest_runs", "proposals_count", "proposals_count INTEGER")
    _ensure_column(conn, "backtest_runs", "design_json", "design_json TEXT")
    _ensure_column(conn, "review_weeks", "overlap_json", "overlap_json TEXT")
    # 旧形式の candidate_archives は、承認の決定が台帳の列を更新する前
    # (`_migrate_legacy_plugin_approval_payloads` が `apply_decision` を呼ぶ)
    # に新形式へ移す。
    _migrate_candidate_archives(conn, root=root)
    _migrate_legacy_plugin_approval_payloads(conn)   # §5.5 (8-C 節)
    # --- プラン 10 Task 8 ここまで ---
    # round2 #8 是正 (2026-08-29、verified-round2.md #8): 重複検出を Python
    # 側の正規化 (idea.strip().lower()、全 Unicode 空白/大小文字) に 1 箇所
    # 寄せる。SQL 側の `lower(trim(idea))` は SQLite 既定で ASCII 空白の
    # trim・ASCII のみの lower のため、`'improve X\n'`/`'IMPROVE Ä'` のような
    # idea は Python 側正規形と食い違い重複行が生まれていた (probe 実測)。
    _ensure_column(conn, "improvement_backlog", "idea_norm", "idea_norm TEXT")
    _backfill_improvement_backlog_idea_norm(conn)
    # [unprofitable-note-hygiene] 設計書 v2.0 §3: 専用列方式。起票時の
    # 系譜 (`origin_mission_id`) と終端時の結果 (`origin_outcome`) を
    # `last_result` (終端値・他の書き手多数) から分離する — additive な
    # 2 列のみ、既存の `_ensure_column` 移行慣行に従う。過去行は NULL の
    # まま (§2-8 遡及しない)。
    _ensure_column(
        conn, "improvement_backlog", "origin_mission_id",
        "origin_mission_id INTEGER")
    _ensure_column(
        conn, "improvement_backlog", "origin_outcome", "origin_outcome TEXT")
    _ensure_column(
        conn, "datafeed_outage_state", "recovered_notified_epoch",
        "recovered_notified_epoch INTEGER")
    _ensure_column(
        conn, "datafeed_outage_state", "restricted_since",
        "restricted_since TEXT")
    _ensure_column(
        conn, "datafeed_outage_state", "restricted_deadline_at",
        "restricted_deadline_at TEXT")
    for column in ("resume_last_result", "resume_last_result_at", "resume_last_request_at"):
        _ensure_column(conn, "datafeed_outage_state", column, f"{column} TEXT")
    # 新規 DB の DDL と同じ列順で足す (列順まで一致させる test がある)
    for column, kind in (("auto_healthy", "INTEGER"), ("auto_healthy_at", "TEXT"),
                         ("manual_healthy", "INTEGER"), ("manual_healthy_at", "TEXT")):
        _ensure_column(conn, "datafeed_outage_state", column, f"{column} {kind}")
    _ensure_column(conn, "datafeed_outage_state", "migration_confirmation_pending",
                   "migration_confirmation_pending INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "datafeed_outage_state", "ready_since", "ready_since TEXT")
    _rebuild_datafeed_outage_gap(conn)
    # 値を戻した変更も見分けるための、最後に変えた時刻
    _ensure_column(conn, "news_sources", "changed_at", "changed_at TEXT")
    # 依頼から始めた停止の操作に、依頼の番号を残す
    _ensure_column(conn, "plugin_deploy_ops", "request_id", "request_id INTEGER")
    for column, kind in (("job_id", "TEXT"), ("outcome", "TEXT"), ("request_id", "INTEGER")):
        _ensure_column(conn, "supervise_tasks", column, f"{column} {kind}")
    _rebuild_supervise_requests(conn)
    # 指示に選んだ backend とモデル (空は設定に従う)、回の前の確認に落ちた回数と最後の理由
    for column, kind in (("backend", "TEXT"), ("model", "TEXT"),
                         ("check_failures", "INTEGER NOT NULL DEFAULT 0"),
                         ("check_failure", "TEXT")):
        _ensure_column(conn, "improve_directives", column, f"{column} {kind}")
    _ensure_column(conn, "improve_directives", "idle_limit",
                   "idle_limit INTEGER CHECK(idle_limit BETWEEN 1 AND 1000)")
    _ensure_column(conn, "improve_directive_runs", "idle", "idle INTEGER")
    _rebuild_improve_directives(conn)
    for column, kind in (("insufficient_reason", "TEXT"), ("gap_bars", "INTEGER"),
                         ("gap_longest", "INTEGER")):
        _ensure_column(conn, "signal_shadow", column, f"{column} {kind}")
    _ensure_column(conn, "ohlcv_slices", "gap_reason", "gap_reason TEXT")
    # signal の保存が name lock の中で、name ごとの最後の配備操作を引く
    for table in ("plugin_switch_journal", "plugin_deploy_ops"):
        conn.execute(f"CREATE INDEX IF NOT EXISTS ix_{table}_name ON {table}(name, op_id)")
    _ensure_signal_scores_view(conn)
    conn.commit()


def _ensure_signal_scores_view(conn: sqlite3.Connection) -> None:
    """定義が今と違うときだけ作り直す (開くたびに schema を変えない)。"""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='view' "
                       "AND name='signal_scores'").fetchone()
    if row is not None and row[0] == _SIGNAL_SCORES_VIEW_DDL:
        return
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DROP VIEW IF EXISTS signal_scores")
        conn.execute(_SIGNAL_SCORES_VIEW_DDL)
    except BaseException:
        conn.rollback()
        raise


def _rebuild_supervise_requests(conn: sqlite3.Connection) -> None:
    """種類の制約が旧い `supervise_requests` を作り直す。行・番号・AUTOINCREMENT の続き・
    索引を保つ。1 つの transaction なので、途中で落ちれば元の表が残り、次回にやり直す。"""
    def outdated() -> bool:
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' "
                           "AND name='supervise_requests'").fetchone()
        return "'policy_replace'" not in row["sql"]

    if not outdated():
        return
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not outdated():
            conn.commit()
            return
        sequence = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='supervise_requests'").fetchone()
        conn.execute("DROP TABLE IF EXISTS supervise_requests_new")
        conn.execute(_SUPERVISE_REQUEST_TABLE_DDL.replace(
            "IF NOT EXISTS supervise_requests", "supervise_requests_new"))
        columns = ", ".join(
            row["name"] for row in conn.execute("PRAGMA table_info(supervise_requests)"))
        conn.execute(f"INSERT INTO supervise_requests_new ({columns}) "
                     f"SELECT {columns} FROM supervise_requests")
        conn.execute("DROP TABLE supervise_requests")
        conn.execute("ALTER TABLE supervise_requests_new RENAME TO supervise_requests")
        for statement in _SUPERVISE_REQUEST_INDEXES:
            conn.execute(statement)
        conn.execute("DELETE FROM sqlite_sequence WHERE name='supervise_requests'")
        if sequence is not None:
            conn.execute("INSERT INTO sqlite_sequence (name, seq) "
                         "VALUES ('supervise_requests', ?)", (sequence[0],))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _rebuild_improve_directives(conn: sqlite3.Connection) -> None:
    """回数が必須で 24 回までの `improve_directives` を作り直す。行・番号・AUTOINCREMENT の
    続き・索引を保つ。回の表がこの表を参照するので、外部キーの検査を止めて行う
    (PRAGMA は transaction の外でしか効かない)。1 つの transaction なので、途中で落ちれば
    元の表が残り、次回にやり直す。"""
    def outdated() -> bool:
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' "
                           "AND name='improve_directives'").fetchone()
        return "'idle_runs'" not in row["sql"]

    if not outdated():
        return
    conn.commit()
    foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not outdated():
                conn.commit()
                return
            sequence = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name='improve_directives'").fetchone()
            conn.execute("DROP TABLE IF EXISTS improve_directives_new")
            conn.execute(_IMPROVE_DIRECTIVE_TABLE_DDL.replace(
                "IF NOT EXISTS improve_directives", "improve_directives_new"))
            columns = ", ".join(
                row["name"] for row in conn.execute("PRAGMA table_info(improve_directives)"))
            conn.execute(f"INSERT INTO improve_directives_new ({columns}) "
                         f"SELECT {columns} FROM improve_directives")
            # 旧い表を先に改名すると、回の表の参照先が書き換わる
            conn.execute("DROP TABLE improve_directives")
            conn.execute("ALTER TABLE improve_directives_new RENAME TO improve_directives")
            for statement in _IMPROVE_DIRECTIVE_INDEXES:
                conn.execute(statement)
            conn.execute("DELETE FROM sqlite_sequence WHERE name='improve_directives'")
            if sequence is not None:
                conn.execute("INSERT INTO sqlite_sequence (name, seq) "
                             "VALUES ('improve_directives', ?)", (sequence[0],))
            if conn.execute("PRAGMA foreign_key_check(improve_directive_runs)").fetchall():
                raise sqlite3.IntegrityError("improve_directives rebuild broke a reference")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.execute(f"PRAGMA foreign_keys={int(foreign_keys)}")


def _rebuild_datafeed_outage_gap(conn: sqlite3.Connection) -> None:
    """旧い `datafeed_outage_gap` (gap_start が NOT NULL・source 列なし) を、gap_start に
    NULL を書ける形と source 列つきの形へ作り直す。行はそのまま写し、source は NULL。

    列の形で要否を決めるので何度呼んでも 2 回目は何もしない。作り直しは 1 つの
    transaction で、途中で落ちれば元の表が残り、次回に最初からやり直す。"""
    cols = {r["name"]: r for r in conn.execute("PRAGMA table_info(datafeed_outage_gap)")}
    if not cols or ("source" in cols and not cols["gap_start"]["notnull"]):
        return
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DROP TABLE IF EXISTS datafeed_outage_gap_new")
        conn.execute(
            "CREATE TABLE datafeed_outage_gap_new ("
            "pair TEXT NOT NULL, interval TEXT NOT NULL, epoch INTEGER NOT NULL, "
            "gap_start TEXT, replay_through TEXT, source TEXT, "
            "PRIMARY KEY (pair, interval, epoch))")
        source = "source" if "source" in cols else "NULL"
        conn.execute(
            "INSERT INTO datafeed_outage_gap_new "
            "(pair, interval, epoch, gap_start, replay_through, source) "
            f"SELECT pair, interval, epoch, gap_start, replay_through, {source} "
            "FROM datafeed_outage_gap")
        conn.execute("DROP TABLE datafeed_outage_gap")
        conn.execute("ALTER TABLE datafeed_outage_gap_new RENAME TO datafeed_outage_gap")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _candidate_archives_shape(conn: sqlite3.Connection) -> list[tuple]:
    return [(r["name"], r["type"].upper(), r["notnull"], r["dflt_value"], r["pk"])
            for r in conn.execute("PRAGMA table_info(candidate_archives)")]


def _outcome_check_values(conn: sqlite3.Connection) -> frozenset[str]:
    """表の DDL にある `outcome_class IN (...)` の許容値。CHECK が無ければ空。"""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' "
                       "AND name='candidate_archives'").fetchone()
    match = re.search(r"CHECK\s*\(\s*outcome_class\s+IN\s*\(([^)]*)\)",
                      row["sql"] if row is not None else "")
    if match is None:
        return frozenset()
    return frozenset(re.findall(r"'([^']*)'", match.group(1)))


def _candidate_archives_is_canonical(conn: sqlite3.Connection) -> bool:
    probe = sqlite3.connect(":memory:")
    try:
        probe.row_factory = sqlite3.Row
        probe.executescript(_CANDIDATE_ARCHIVES_DDL)
        canonical = _candidate_archives_shape(probe)
        canonical_check = _outcome_check_values(probe)
    finally:
        probe.close()
    return (_candidate_archives_shape(conn) == canonical
            and _outcome_check_values(conn) == canonical_check)


def _migrate_candidate_archives(conn: sqlite3.Connection, *,
                                root: Path | None) -> None:
    """候補台帳を現行の形 (4 列追加と `pair` の NULL 許可) にする。

    `PRAGMA table_info` か `outcome_class` の CHECK 句が正準と食い違うときだけ table rebuild
    (新表 CREATE → コピー → 旧表 DROP → RENAME) を行い、同じ tx で
    `not_submitted` のままの行の `outcome_class` を承認との照合で埋める。
    既存列の値と、既に値のある行は変えない。
    `logic_hash` / `family_key` は rebuild と別に、NULL の行へ archive の
    現物から埋める (root がある起動のたびに残りだけ試す)。"""
    if not _candidate_archives_is_canonical(conn):
        _rebuild_candidate_archives(conn)
    if root is not None:
        _backfill_candidate_archive_identity(conn, root=root)


def _rebuild_candidate_archives(conn: sqlite3.Connection) -> None:
    """書き込みロックを取ってから形を再確認し、既に正準なら何もしない
    (並行する起動が先に移行を終えていることがある)。backup もロックの
    中で取り、実際に rebuild する 1 回だけにする。"""
    from agentic_fx.store import candidate_archives as archives_mod

    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _candidate_archives_is_canonical(conn):
            conn.commit()
            return
        _backup_before_migration(
            conn, ".bak-candidate-archives", from_new_connection=True)
        old_columns = {r["name"] for r in conn.execute(
            "PRAGMA table_info(candidate_archives)")}
        carried = [c for c in _CANDIDATE_ARCHIVES_COLUMNS if c in old_columns]
        column_list = ",".join(carried)
        seq = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='candidate_archives'"
        ).fetchone()
        conn.execute("DROP TABLE IF EXISTS candidate_archives_new")
        conn.execute(_CANDIDATE_ARCHIVES_DDL.replace(
            "candidate_archives (", "candidate_archives_new (", 1))
        conn.execute(
            f"INSERT INTO candidate_archives_new ({column_list}) "
            f"SELECT {column_list} FROM candidate_archives")
        conn.execute("DROP TABLE candidate_archives")
        conn.execute(
            "ALTER TABLE candidate_archives_new RENAME TO candidate_archives")
        if seq is not None:
            conn.execute(
                "UPDATE sqlite_sequence SET seq=? WHERE name='candidate_archives'",
                (seq["seq"],))
        archives_mod.backfill_outcome_from_approvals(conn)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _backfill_candidate_archive_identity(conn: sqlite3.Connection, *,
                                         root: Path) -> None:
    from agentic_fx.plugin.logic_identity import (
        LOGIC_HASH_PREFIX, identity_of_dir)

    rows = conn.execute(
        "SELECT id, name, archive_path, logic_hash FROM candidate_archives "
        "WHERE archive_path IS NOT NULL AND ("
        "(logic_hash IS NULL AND family_key IS NULL) "
        "OR (logic_hash IS NOT NULL AND substr(logic_hash, 1, ?) != ?))",
        (len(LOGIC_HASH_PREFIX), LOGIC_HASH_PREFIX)).fetchall()
    resolved_root = root.resolve()
    for row in rows:
        relative = Path(row["archive_path"])
        if relative.is_absolute() or ".." in relative.parts:
            continue
        target = root / relative
        if target.is_symlink() or not target.is_dir():
            continue
        try:
            target.resolve().relative_to(resolved_root)
        except ValueError:
            continue
        logic, family = identity_of_dir(target, name=row["name"])
        if logic is None:
            if family is None or row["logic_hash"] is not None:
                continue
        conn.execute(
            "UPDATE candidate_archives SET logic_hash=?, family_key=? "
            "WHERE id=?", (logic, family, row["id"]))
    conn.commit()


def _migrate_ohlcv_cache_purge_pre_closed_v1(conn: sqlite3.Connection) -> None:
    """古いキャッシュを一度だけ捨て、確定足だけの系列へ切り替える。"""
    name = "ohlcv_cache_purge_pre_closed_v1"
    with conn:
        applied = conn.execute(
            "SELECT 1 FROM data_migrations WHERE name=?", (name,)).fetchone()
        if applied is not None:
            return
        deleted = conn.execute("DELETE FROM ohlcv_cache").rowcount
        conn.execute(
            "INSERT INTO data_migrations(name, applied_at) VALUES (?, ?)",
            (name, datetime.now(timezone.utc).isoformat()))
    # 新規 DB では消す行が無い。0 件の記録は既存の「init_db は log を出さない」
    # 前提のテストを壊すだけなので、実際に消したときだけ残す
    if deleted:
        _log.info("purged %d pre-closed ohlcv_cache rows", deleted)


def _backfill_improvement_backlog_idea_norm(conn: sqlite3.Connection) -> None:
    """既存行 (`idea_norm IS NULL`) だけを Python の `str.strip().lower()`
    で埋める。SQL の `create_function` は readonly 接続を含む全接続へ
    登録する必要があり脆いため採らない (verified-round2.md #8 「より小さい
    代替」の議論どおり、正規化は Python 側 1 箇所に閉じる)。"""
    rows = conn.execute(
        "SELECT id, idea FROM improvement_backlog "
        "WHERE idea_norm IS NULL").fetchall()
    for row in rows:
        conn.execute(
            "UPDATE improvement_backlog SET idea_norm=? WHERE id=?",
            (row["idea"].strip().lower(), row["id"]))
