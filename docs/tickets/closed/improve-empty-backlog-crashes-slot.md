---
id: improve-empty-backlog-crashes-slot
title: 課題が 1 件も無いと定期改善が内部の例外で落ちる
status: 是正済
priority: 中
kind: 不具合
opened: 2026-12-24
closed: 2026-12-25
related: [harness-operations]
---
# [improve-empty-backlog-crashes-slot] 課題が 1 件も無いと定期改善が内部の例外で落ちる

**状態**: 是正済 / **優先**: 中 / **種別**: 不具合

## 現象

改善の課題 (backlog) が 0 件の状態で定期改善の時刻が来ると、loops/improve_loop.py の _compute_partition_hint が empty partition の RuntimeError を投げ、slot の thread が improve_slot_thread_crashed で終わる。見本の設定で初期化して起動した直後に再現した (2026-12-24、隔離した写し)。取引と保護は続く。課題が無いときは何もせず、理由を記録して終える形にする。

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-25: 担当の課題が 0 件でも空の集合で回を始める。設計 2026-12-25-improve-handoff-design.md 3 節

## 経緯

- 2026-12-24: 起票。
- 2026-12-25: 是正内容 — 担当の課題が 0 件でも空の集合で回を始める。設計 2026-12-25-improve-handoff-design.md 3 節
