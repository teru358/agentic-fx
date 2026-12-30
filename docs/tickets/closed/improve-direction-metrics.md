---
id: improve-direction-metrics
title: 改善ループに買いと売りの別の成績を見せる
status: 是正済
priority: 中
kind: 機能
opened: 2026-12-30
closed: 2026-12-30
related: []
---
# [improve-direction-metrics] 改善ループに買いと売りの別の成績を見せる

**状態**: 是正済 / **優先**: 中 / **種別**: 機能

## 現象

run_backtest の返答は買いと売りの合計だけで、片方の向きが成績を下げていても改善 agent に分からない。片側だけの戦略を根拠を持って選べない。設計は docs/superpowers/specs/2026-12-30-direction-metrics-design.md

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-30: run_backtest の返答に in-sample の向き別の成績 (by_direction) を足した。holdout には渡す経路を作らず、DB と archive に保存しない。設計は 2026-12-30-direction-metrics-design.md

## 経緯

- 2026-12-30: 起票。
- 2026-12-30: 状態: 実装中 — 設計 D2 を利用者が了承
- 2026-12-30: 是正内容 — run_backtest の返答に in-sample の向き別の成績 (by_direction) を足した。holdout には渡す経路を作らず、DB と archive に保存しない。設計は 2026-12-30-direction-metrics-design.md
