---
id: latest-in-sample-metrics-requires-row-factory
status: 是正済
priority: 低
opened: null
closed: 2026-11-22
related: []
backfilled: true
source_section: 未完了
kind: 不具合
---
# [latest-in-sample-metrics-requires-row-factory]

**状態**: 是正済 / **優先**: 低 / **種別**: 不具合

## 現象・原因・処置案 (tickets.md からの移行、原文)

[latest-in-sample-metrics-requires-row-factory] (低、同 観測 E) `latest_in_sample_metrics` は `row_factory=sqlite3.Row` を暗黙に要求し、無いと黙って None

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-25: 種別: 不具合 — 種別を付与

## 修正内容

- 2026-11-22: metrics_json を SELECT の列の位置で読み、row_factory の無い接続でも値を返す。approvals 経由の payload_json は dict を返すので変更なし。test_latest_in_sample_metrics_works_without_row_factory で固定。
