---
id: rd-x-decision-watermark
title: 判断水位駆動の signal producer
status: 凍結
priority: 低
kind: 保守
opened: 2026-12-05
closed: null
related: []
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [rd-x-decision-watermark] 判断水位駆動の signal producer

**状態**: 凍結 / **優先**: 低 / **種別**: 保守

## 現象

目的: 保存 cursor より新しい判断水位でだけ producer を起動し、期限切れ signal を復活させない。catch-up の規則を水位駆動で決める。

含む差分 ID と要点 (出典: 差分表):
- 正本の差分表 (B1〜B13) には無い実務上の束。個別の内容は下の吸収元を参照

前提の束: なし

危険: 個別の吸収元の注記に従う

正本の節: §5.1、§5.2 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

吸収したチケット (2 件、各 id と現象の要点):
- signal-producer-catchup-requires-latest-tail: 起票 2026-09-28 (中、要再現、astra 指摘): producer は過去 bucket を順に評価 (`signal_producer…
- signal-producer-evaluates-before-bar-arrives (signal_producer が 1h 足の確定前に評価して毎時 WARNING を出す): plugin sma_cross_10_30 (USDJPY, 1h) の評価が毎時 00 分すぎ (取引 mission の起動時) に走り、対象 …

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: signal の起動の作り替えで、範囲が広い
- 2026-12-30: 再開の条件 — 古い signal が生き返る、または取りこぼす例が本番で出たとき

## 経緯

- 2026-12-05: 起票。
- 2026-12-24: 優先: 低、題名: 凍結: 判断水位駆動の signal producer — 凍結 (設計 2026-12-23-harness-operations-design.md): signal の起動の作り替え
- 2026-12-30: 凍結 (前の状態: 設計待ち)
