---
id: removed-pair-stops-position-protection
title: 建玉のある通貨を pairs から外すと保護が進まない
status: 設計待ち
priority: 高
kind: 不具合
opened: 2026-12-27
closed: null
related: [rd-x-config-reload]
---
# [removed-pair-stops-position-protection] 建玉のある通貨を pairs から外すと保護が進まない

**状態**: 設計待ち / **優先**: 高 / **種別**: 不具合

## 現象

終わっていない注文がある通貨を settings の pairs から外して再起動すると、その通貨の 1 分足を取得しなくなり、SL/TP と期限の判定が進まない。build_registry が settings.pairs だけから取得の対象を作るため。code を読んで確認、再現は未実施

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-27: 起票。
