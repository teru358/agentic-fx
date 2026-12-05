---
id: harness-failure-becomes-fact
status: 見送り
priority: 中
opened: null
closed: 2026-12-05
related: []
backfilled: true
source_section: 未完了
kind: 不具合
---
# [harness-failure-becomes-fact]

**状態**: 見送り / **優先**: 中 / **種別**: 不具合

## 現象・原因・処置案 (tickets.md からの移行、原文)

[harness-failure-becomes-fact] (中) harness 由来の失敗 (timeout 等) をモデルが「環境制約 fact」として note 化し続ける (#24/#28/#29) → 次回以降 backtest 回避に誘導。tool error 応答に「harness 側の障害、環境制約ではない」旨を返すか、fact 化の抑止を設計

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-12-05: 見送り理由 — 束 rd-x-improve-tool-responses に統合して閉じる
