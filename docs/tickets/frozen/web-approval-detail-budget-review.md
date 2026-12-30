---
id: web-approval-detail-budget-review
title: 承認詳細で日本語の長い申告があると params の差分と申告が切られる
status: 凍結
priority: 低
kind: 不具合
opened: 2026-11-18
closed: null
related: [web-css-design, web-layout-tabs]
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [web-approval-detail-budget-review] 承認詳細で日本語の長い申告があると params の差分と申告が切られる

**状態**: 凍結 / **優先**: 低 / **種別**: 不具合

## 現象

承認詳細の diff 以外の予算 15 KiB (afx-ops/afx_ops/web/render.py:22-23、daemon 側 src/agentic_fx/ops/change_limits.py:36-37) は骨格 (STYLE を含む) を数える。日本語で最大長 (2,000 文字 × 2) の申告があると、CSS を変える前の今でも params の差分を全部省き、申告を 1,000 文字に切る (web-css-design の設計 C0.1 §2.5 の実測)。承認の判断材料が画面で欠ける。不足は約 8 KiB で、diff との振替 (2 KiB) では解けない。予算の配分か、申告の別表示 (別タブ・別ページ) を検討する。

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: web の見え方だけで、運用の判断は MCP でできる
- 2026-12-30: 再開の条件 — web を日常の確認に使い、足りないと利用者が言ったとき

## 経緯

- 2026-11-18: 起票。
- 2026-12-24: 優先: 低、題名: 凍結: 承認詳細で日本語の長い申告があると params の差分と申告が切られる — 凍結 (設計 2026-12-23-harness-operations-design.md): web
- 2026-12-30: 凍結 (前の状態: 設計待ち)
