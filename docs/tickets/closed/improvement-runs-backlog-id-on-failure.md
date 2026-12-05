---
id: improvement-runs-backlog-id-on-failure
status: 見送り
priority: 低
opened: null
closed: 2026-12-05
related: [improve-mission-output-not-persisted]
backfilled: true
source_section: 未完了
kind: 不具合
---
# [improvement-runs-backlog-id-on-failure]

**状態**: 見送り / **優先**: 低 / **種別**: 不具合

## 現象・原因・処置案 (tickets.md からの移行、原文)

[improvement-runs-backlog-id-on-failure] (低、run7 観測 E) 失敗 mission では `improvement_runs.backlog_id` が NULL のままで選択 backlog を追えない

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-23: 優先: 中 — 2026-10-23 棚卸し: 実 DB で失敗 mission 26 件中 25 件が NULL。中へ
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-10-29: 優先: 低、関連: [improve-mission-output-not-persisted] — 2026-10-29 棚卸し: 本文は低。失敗 run の backlog_id NULL。履歴記録の欠落
- 2026-12-05: 見送り理由 — 束 rd-b5-improve-material-opening に統合して閉じる
