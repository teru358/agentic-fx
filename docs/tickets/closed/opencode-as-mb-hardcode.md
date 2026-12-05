---
id: opencode-as-mb-hardcode
status: 見送り
priority: 低
opened: null
closed: 2026-12-05
related: []
backfilled: true
source_section: 未完了
kind: 保守
---
# [opencode-as-mb-hardcode]

**状態**: 見送り / **優先**: 低 / **種別**: 保守

## 現象・原因・処置案 (tickets.md からの移行、原文)

[opencode-as-mb-hardcode] (低、CR8) mission_worker.py:703 の `max(as_mb, 262144)` を settings 化 (テスト pin 無し)

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-25: 種別: 保守 — 種別を付与
- 2026-12-05: 見送り理由 — 束 rd-x-maintenance-refactor に統合して閉じる
