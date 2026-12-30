---
id: web-decision-close-vs-hold-r-compare
title: 判断による決済と SL/TP まで持った場合の R の比較を見せる
status: 凍結
priority: 低
kind: 機能
opened: 2026-11-19
closed: null
related: [web-ui-charts-equity-indicators]
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [web-decision-close-vs-hold-r-compare] 判断による決済と SL/TP まで持った場合の R の比較を見せる

**状態**: 凍結 / **優先**: 低 / **種別**: 機能

## 現象

判断 (LLM) で決済した取引について、そのまま SL/TP まで持った場合の R を OHLCV の再生で求めて比べたい (2026-11-17 の手作業の分析では判断決済が約 2.9R 良かった)。約定の規則の再利用、同じ足で SL と TP の両方に届いたときの扱い、価格の欠け、決済後どこまで追うか、を別に設計する。対象が少ないうちは結論を出しにくい。web-ui-charts-equity-indicators の設計 §6 の問い 1 で範囲外とした (2026-11-19)

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: web の見え方だけで、運用の判断は MCP でできる
- 2026-12-30: 再開の条件 — web を日常の確認に使い、足りないと利用者が言ったとき

## 経緯

- 2026-11-19: 起票。
- 2026-12-24: 優先: 低、題名: 凍結: 判断による決済と SL/TP まで持った場合の R の比較を見せる — 凍結 (設計 2026-12-23-harness-operations-design.md): web。必要なら比較の道具で返す
- 2026-12-30: 凍結 (前の状態: 設計待ち)
