---
id: settings-accept-infinite-limits
title: 設定の数の項目に無限大を書ける
status: 是正済
priority: 中
kind: 不具合
opened: 2026-12-27
closed: 2026-12-27
related: [rd-x-config-reload]
---
# [settings-accept-infinite-limits] 設定の数の項目に無限大を書ける

**状態**: 是正済 / **優先**: 中 / **種別**: 不具合

## 現象

risk の総リスク・レバレッジ・日次損失などの上限に .inf を書いても検査を通り、上限が効かなくなる。直接編集だけで起きる

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-27: 設定の土台の class (`_Strict`) で、無限大と非数を拒む。全部の数の項目に効く

## 経緯

- 2026-12-27: 起票。
- 2026-12-27: 是正内容 — 設定の土台の class (`_Strict`) で、無限大と非数を拒む。全部の数の項目に効く
