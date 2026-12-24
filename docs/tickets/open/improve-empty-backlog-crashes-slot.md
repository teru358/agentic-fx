---
id: improve-empty-backlog-crashes-slot
title: 課題が 1 件も無いと定期改善が内部の例外で落ちる
status: 設計待ち
priority: 中
kind: 不具合
opened: 2026-12-24
closed: null
related: [harness-operations]
---
# [improve-empty-backlog-crashes-slot] 課題が 1 件も無いと定期改善が内部の例外で落ちる

**状態**: 設計待ち / **優先**: 中 / **種別**: 不具合

## 現象

改善の課題 (backlog) が 0 件の状態で定期改善の時刻が来ると、loops/improve_loop.py の _compute_partition_hint が empty partition の RuntimeError を投げ、slot の thread が improve_slot_thread_crashed で終わる。見本の設定で初期化して起動した直後に再現した (2026-12-24、隔離した写し)。取引と保護は続く。課題が無いときは何もせず、理由を記録して終える形にする。

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-24: 起票。
