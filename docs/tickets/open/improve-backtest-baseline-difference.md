---
id: improve-backtest-baseline-difference
title: 改善の backtest に、条件なしで建てた場合との差を返す
status: 実装中
priority: 高
kind: 機能
opened: 2026-12-31
closed: null
related: [improve-direction-metrics, strategy-overlap-and-buy-hold-comparison]
---
# [improve-backtest-baseline-difference] 改善の backtest に、条件なしで建てた場合との差を返す

**状態**: 実装中 / **優先**: 高 / **種別**: 機能

## 現象

改善 agent は「同じ向きに条件を選ばず建てた場合より良いこと」を求められ、提出後の関門でも検査されるが、途中の backtest の結果にその比較が無い。片側の戦略では、期間の値動きの偏りだけで床に届いた版を見分けられない

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-31: 起票。
- 2026-12-31: 状態: 実装中 — 設計 C1 を了承。実装に着手
