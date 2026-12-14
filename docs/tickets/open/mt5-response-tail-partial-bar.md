---
id: mt5-response-tail-partial-bar
title: MT5 の応答の最後の足が途中の値のまま履歴に入る
status: 設計待ち
priority: 高
kind: 不具合
opened: 2026-12-14
closed: null
related: [rd-b10-history-auto-sync]
---
# [mt5-response-tail-partial-bar] MT5 の応答の最後の足が途中の値のまま履歴に入る

**状態**: 設計待ち / **優先**: 高 / **種別**: 不具合

## 現象

端末が手元の古い控えを先に返すと、応答が要求した終端より手前で終わり、その最後の足は控えが止まった時点の途中の値になっている。足の古さとは関係なく起きる (18 日前の足でも確認)。取り込みの共通処理 (import_mt5) が確定した足として保存するため、自動取得・手動の同期・取込のどれでも起きる。2026-12-14 に 5 分足 6 本、以前の食い違いの記録にも同じ形が 8 件

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-14: 起票。
- 2026-12-14: 状態: 設計待ち — 設計: docs/superpowers/specs/2026-12-14-mt5-response-tail-design.md
