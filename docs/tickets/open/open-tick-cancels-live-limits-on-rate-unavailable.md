---
id: open-tick-cancels-live-limits-on-rate-unavailable
title: 開場の最初の tick で換算レートが取れないと、期限内の指値も取り消す
status: 設計待ち
priority: 中
kind: 不具合
opened: 2026-12-21
closed: null
related: [rd-b9-data-outage-protection-replay]
---
# [open-tick-cancels-live-limits-on-rate-unavailable] 開場の最初の tick で換算レートが取れないと、期限内の指値も取り消す

**状態**: 設計待ち / **優先**: 中 / **種別**: 不具合

## 現象

開場直後は bridge の時刻規則が未確認で気配が取れないことがある。そのとき予約の再検証が換算レートを取れず、当該ペアの pending_fill を期限を見ずに rate_unavailable で全部取り消す (scheduler の予約の再検証、test_scheduler に同じ挙動の test がある)。週末を跨いだ期限内の指値が週明けに消え得る。2026-12-21 は期限切れの 1 件だったので実害なし。

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-21: 起票。
