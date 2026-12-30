---
id: afx-status-next-step-duplicated-on-schema-mismatch
title: 設定の版が合わないとき afx status の次の操作が 2 か所に重なって出る
status: 凍結
priority: 低
kind: 不具合
opened: 2026-12-07
closed: null
related: []
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [afx-status-next-step-duplicated-on-schema-mismatch] 設定の版が合わないとき afx status の次の操作が 2 か所に重なって出る

**状態**: 凍結 / **優先**: 低 / **種別**: 不具合

## 現象

settings の schema_version が古い / 新しいとき、afx status が版の不一致の案内と、daemon に繋がらないときの一般的な次の操作の両方を出す。案内が重なり、どれを先にすべきか読み取りにくい。

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: CLI の使い勝手で、動作は正しい
- 2026-12-30: 再開の条件 — 利用者がこの操作で実際に困ったとき

## 経緯

- 2026-12-07: 起票。
- 2026-12-24: 優先: 低、題名: 凍結: 設定の版が合わないとき afx status の次の操作が 2 か所に重なって出る — 凍結 (設計 2026-12-23-harness-operations-design.md): CLI の使い勝手
- 2026-12-30: 凍結 (前の状態: 設計待ち)
