---
id: limit-stays-when-indicator-stops
title: 指標の停止に連動して止まった戦略の指値が残る
status: 実装中
priority: 中
kind: 不具合
opened: 2026-12-25
closed: null
related: []
---
# [limit-stays-when-indicator-stops] 指標の停止に連動して止まった戦略の指値が残る

**状態**: 実装中 / **優先**: 中 / **種別**: 不具合

## 現象

指標を --force で disable・retire すると、それを使う戦略は signal を作らなくなるが配備は残る。未約定の指値は取り消されず、期限までに価格が届けば約定する。配備の有無だけでなく、必要な指標が配備されているかも見て取り消すかを決める。

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-25: 起票。
- 2026-12-26: 状態: 実装中 — 設計は 2026-12-25-supervision-and-requests-design.md 3.3、利用者が了承 (2026-12-26)
- 2026-12-26: 状態: 実装中 — 実装済み、6-3 とまとめてレビューする
