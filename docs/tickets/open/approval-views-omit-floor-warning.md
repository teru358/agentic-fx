---
id: approval-views-omit-floor-warning
title: 床を割った評価の警告が承認の画面に出ない
status: 設計待ち
priority: 高
kind: 不具合
opened: 2026-12-23
closed: null
related: []
---
# [approval-views-omit-floor-warning] 床を割った評価の警告が承認の画面に出ない

**状態**: 設計待ち / **優先**: 高 / **種別**: 不具合

## 現象

再評価や bless で holdout の PF が床を割ると payload に floor_warning と floor_detail が入るが、表示するのは commands.py の _approval_detail だけで、afx ctl approval show (ops/client.py)・web・Discord の承認カードには出ない。2026-12-23 の再評価で holdout PF 0.842 の戦略が警告なしで承認の依頼に出た。PF の数値自体は表示される。

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-23: 起票。
