---
id: bridge-expose-margin-mode
title: bridge の /account に margin_mode (netting / hedging) を出す
status: 凍結
priority: 低
opened: 2026-10-16
closed: null
related: [per-strategy-virtual-books]
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [bridge-expose-margin-mode] bridge の /account に margin_mode (netting / hedging) を出す

**状態**: 凍結 / **優先**: 低 / **種別**: 機能

## 現象

mt5_bridge の /account は currency / leverage / trade_mode を返すが MT5 の account_info().margin_mode (0 netting / 1 exchange / 2 hedging) を出さない。両建て可否 (per-strategy-virtual-books の前提条件 1) の判断に要る。1 項目の追加と afx 側の表示 (afx ctl status か afx check)。bridge は Wine 上の Windows Python で動く (mt5_bridge/、本機で再起動が要る)

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: live でだけ要る
- 2026-12-30: 再開の条件 — 実際の broker へ発注する設計を始めるとき

## 経緯

- 2026-10-16: 起票。
- 2026-12-24: 優先: 低、題名: 凍結: bridge の /account に margin_mode (netting / hedging) を出す — 凍結 (設計 2026-12-23-harness-operations-design.md): live 向け
- 2026-12-30: 凍結 (前の状態: 設計待ち)
