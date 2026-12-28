---
id: relock-duplicates-signal-on-same-bar
title: 戦略の再ロックの前後で、同じ足の signal が 2 行できる可能性
status: 設計待ち
priority: 低
kind: 不具合
opened: 2026-12-28
closed: null
related: [rd-x-plugin-deploy]
---
# [relock-duplicates-signal-on-same-bar] 戦略の再ロックの前後で、同じ足の signal が 2 行できる可能性

**状態**: 設計待ち / **優先**: 低 / **種別**: 不具合

## 現象

戦略の版が替わると、同じ通貨・同じ足でも版が違えば別の signal として保存できる。鮮度の窓の中で版が替わり、旧版と新版の両方が新規を出すと 2 行になる。code を読んだだけで再現は未実施。取引が 2 回起きるかは、claim と配備中の版の検査しだいで未確認

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-28: 起票。
