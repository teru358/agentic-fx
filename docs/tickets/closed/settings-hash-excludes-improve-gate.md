---
id: settings-hash-excludes-improve-gate
status: 見送り
priority: 低
opened: null
closed: 2026-12-05
related: [profitability-floor]
backfilled: true
source_section: 未完了
kind: 不具合
---
# [settings-hash-excludes-improve-gate]

**状態**: 見送り / **優先**: 低 / **種別**: 不具合

## 現象・原因・処置案 (tickets.md からの移行、原文)

[settings-hash-excludes-improve-gate] (低、同 調査) `settings_snapshot_hash` は `risk` + `backtest` のみ → `improve.gate` 閾値を緩めても `backtest_runs.settings_hash` は変わらない。[profitability-floor] T3 では適用閾値をレポート/activity に逐語で書いて回避。hash に足すと既存行の identity が変わるため別裁定

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-12-05: 見送り理由 — 正本で解決済みのため閉じる (§9.2 使用した閾値を保存する。既存行の identity は付録で扱う必要なし)
