---
id: improve-add-fullwidth-placeholder
title: improve add で全角プレースホルダが警告されない
status: 是正済
priority: 低
opened: 2026-09-27
closed: 2026-11-22
related: [improve-add-quotes]
backfilled: true
source_section: 未完了
kind: 不具合
---
# [improve-add-fullwidth-placeholder]

**状態**: 是正済 / **優先**: 低 / **種別**: 不具合

## 現象・原因・処置案 (tickets.md からの移行、原文)

**[improve-add-fullwidth-placeholder] 起票 2026-09-27 (`/code-review high` ofc r2、低)**: `improve add` のプレースホルダ判定は ASCII `<…>`/`[…]` のみで全角 `＜案1＞`・`［TODO］` は警告されない。設計書 §3 で「広く意図する拡張は別 ticket」と明示済みの範囲外。日本語 UI では踏みやすいので拡張を検討

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-02: 状態: 実装待ち、優先: 低、題名: improve add で全角プレースホルダが警告されない — 仕分け (2026-10-02、現物で成立を確認): 日本語 UI では踏みやすい、判定の全角拡張を検討。 根拠: commands.py:244-247 のプレースホルダ判定は ASCII の <> と [] のみ。
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-10-29: 関連: [improve-add-quotes] — 2026-10-29 棚卸し: 関連を束ねる先に張る

## 修正内容

- 2026-11-22: idea_looks_unintended に全角の ＜…＞・［…］ を足した。test_unintended_detects_placeholders_and_short_text で固定。
