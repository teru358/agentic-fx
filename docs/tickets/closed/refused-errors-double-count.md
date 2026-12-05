---
id: refused-errors-double-count
status: 見送り
priority: 中
opened: null
closed: 2026-12-05
related: [harness-failure-becomes-fact]
backfilled: true
source_section: 未完了
kind: 不具合
---
# [refused-errors-double-count]

**状態**: 見送り / **優先**: 中 / **種別**: 不具合

## 現象・原因・処置案 (tickets.md からの移行、原文)

[refused-errors-double-count] (中、run9 観測 C) 予算拒否は terminal streak と tool_error streak の両方に入り `refused=10 errors=10` と同一事象を二重表示。summary の意味を「refused = 予算拒否」「errors = 例外・引数不正・業務エラー (予算拒否を除く)」に分ける

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-10-29: 関連: [harness-failure-becomes-fact] — 2026-10-29 棚卸し: 関連を束ねる先に張る
- 2026-12-05: 見送り理由 — 束 rd-x-improve-tool-responses に統合して閉じる
