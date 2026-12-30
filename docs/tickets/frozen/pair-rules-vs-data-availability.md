---
id: pair-rules-vs-data-availability
title: データの無い通貨ペアを agent に見せてしまう余地がある
status: 凍結
priority: 低
opened: 2026-09-03
closed: null
related: [dukascopy-likely-blacklisted, executor-pair-membership-guard]
backfilled: true
source_section: 未完了
kind: 不具合
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [pair-rules-vs-data-availability]

**状態**: 凍結 / **優先**: 低 / **種別**: 不具合

## 現象・原因・処置案 (tickets.md からの移行、原文)

[pair-rules-vs-data-availability] **裁定 2026-09-03: MT5 bridge 前倒し** (ユーザー承認: ① MT5 import + UTC 検証 / ② `backtest.eval_source` 設定キー統合 / ③ holdout_months 3→1 を個人設定で一時変更、深い履歴が入ったら 3 に戻す)。①② は完了 (完了ログ参照)。旧状況: ohlcv_history 空 × Dukascopy 遮断 ([[dukascopy-likely-blacklisted]])。**残**: pair_rules とデータ実在の突合 (データの無い pair を agent に見せない)

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: 取引する通貨ペアを広げるときの話
- 2026-12-30: 再開の条件 — データの揃わない通貨ペアを取引対象に足すとき

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-02: 状態: 設計待ち、優先: 低、題名: データの無い通貨ペアを agent に見せてしまう余地がある — 仕分け (2026-10-02、現物で成立を確認): MT5 import と eval_source 統合は完了済み。pair_rules とデータ実在の突合のみ残る。 根拠: config.py:700 の検査は pairs と pair_rules の対応だけで、データ実在との突合は無い。
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-10-29: 関連: [dukascopy-likely-blacklisted, executor-pair-membership-guard] — 2026-10-29 棚卸し: 関連を束ねる先に張る
- 2026-12-24: 優先: 低、題名: 凍結: データの無い通貨ペアを agent に見せてしまう余地がある — 凍結 (設計 2026-12-23-harness-operations-design.md): 複数ペアに広げるとき
- 2026-12-30: 凍結 (前の状態: 設計待ち)
