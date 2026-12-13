---
id: bridge-time-rule-foreign-symbol-latch
title: 休止中の銘柄の古い tick で時刻規則のずれが latch する
status: 実装中
priority: 高
kind: 不具合
opened: 2026-12-13
closed: null
related: [rd-b10-history-auto-sync]
---
# [bridge-time-rule-foreign-symbol-latch] 休止中の銘柄の古い tick で時刻規則のずれが latch する

**状態**: 実装中 / **優先**: 高 / **種別**: 不具合

## 現象

bridge の時刻検査が要求された銘柄の tick も採るため、最後の tick が 1 時間の倍数だけ古い銘柄を要求し、同じ時に probe の tick が採れないと mismatch が latch し、全銘柄の quote と足が 503 になる

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-13: 起票。
- 2026-12-13: 状態: 実装中 — 設計は 2026-12-13-reference-history-auto-fetch-design.md の §3.1
