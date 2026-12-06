---
id: improve-add-tokenizer-collapses-whitespace
status: 見送り
priority: 低
opened: 2026-09-21
closed: 2026-12-05
related: [ops-first-contact-fixes, ops-ui, improve-add-quotes]
backfilled: true
source_section: 完了ログ
kind: 不具合
---
# [improve-add-tokenizer-collapses-whitespace]

**状態**: 見送り / **優先**: 低 / **種別**: 不具合

## 現象・原因・処置案 (tickets.md からの移行、原文)

[improve-add-tokenizer-collapses-whitespace] (低、2026-09-21 設計レビュー r2): シェルの tokenizer (`line.strip().split()` → `" ".join`) が全角空白・連続空白を ASCII 空白 1 個に畳んでから backlog に保存する。[ops-first-contact-fixes] では範囲外 (表示は「登録された課題文」を見せる、と定義)。課題文を 1 行まるごと受ける入力経路は [ops-ui] で。

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-10-29: 関連: [ops-first-contact-fixes, ops-ui, improve-add-quotes] — 2026-10-29 棚卸し: 関連を束ねる先に張る
- 2026-12-05: 見送り理由 — 束 rd-b2-entry-settings-cleanup に統合して閉じる
- 2026-12-06: B2 から外した。対話 shell の cosmetic。shell は D07 で縮むので見送りのまま
