---
id: stop-consumes-retry-counts
title: daemon の停止で打ち切った判断と振り返りが再試行の回数を使う
status: 実装中
priority: 低
kind: 不具合
opened: 2026-12-25
closed: null
related: []
---
# [stop-consumes-retry-counts] daemon の停止で打ち切った判断と振り返りが再試行の回数を使う

**状態**: 実装中 / **優先**: 低 / **種別**: 不具合

## 現象

停止で打ち切った signal の判断は requeue の回数を 1 回使い、上限に達していれば abandoned になる。停止で打ち切った振り返りは失敗と記録し、試行を 1 回使う。どちらも利用者や LLM の失敗ではない。

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-25: 起票。
- 2026-12-26: 状態: 実装中 — 設計 2026-12-26-stop-counts-and-env-read-design.md 3 節。利用者が了承
