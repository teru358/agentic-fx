---
id: bot-exits-on-transient-api-rejection
title: daemon API の一時的な非 200 で bot が終了し再起動されない
status: 設計待ち
priority: 中
kind: 不具合
opened: 2026-12-07
closed: null
related: []
---
# [bot-exits-on-transient-api-rejection] daemon API の一時的な非 200 で bot が終了し再起動されない

**状態**: 設計待ち / **優先**: 中 / **種別**: 不具合

## 現象

負荷時に daemon API が limit_rejected (非 200) を返すと、bot が events_invalid として終了コード 78 で終わる。unit は 78 で再起動を止めるため、bot は手で起こすまで止まったまま (2026-12-06 19:20、判定の負荷中に発生)。一時的な拒否は待って再試行し、78 は設定の誤りなど直らない原因に限るべき。

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-07: 起票。
