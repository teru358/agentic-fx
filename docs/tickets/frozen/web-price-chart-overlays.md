---
id: web-price-chart-overlays
title: 価格チャートに指標・シグナル・建玉を重ねて見せる
status: 凍結
priority: 低
kind: 機能
opened: 2026-11-19
closed: null
related: [web-ui-charts-equity-indicators]
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [web-price-chart-overlays] 価格チャートに指標・シグナル・建玉を重ねて見せる

**状態**: 凍結 / **優先**: 低 / **種別**: 機能

## 現象

価格チャートに標準指標・改善ループの指標・戦略シグナル・建玉を重ねて見たい (2026-10-11 利用者方針)。拡大・移動が要るので JS を入れる段になり、同梱ファイル + CSP の script-src、install に Node を要求しない配布の形を設計する。web-ui-charts-equity-indicators の設計 §6 の問い 1 で範囲外とした (2026-11-19)

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: web の見え方だけで、運用の判断は MCP でできる
- 2026-12-30: 再開の条件 — web を日常の確認に使い、足りないと利用者が言ったとき

## 経緯

- 2026-11-19: 起票。
- 2026-12-24: 優先: 低、題名: 凍結: 価格チャートに指標・シグナル・建玉を重ねて見せる — 凍結 (設計 2026-12-23-harness-operations-design.md): web
- 2026-12-30: 凍結 (前の状態: 設計待ち)
