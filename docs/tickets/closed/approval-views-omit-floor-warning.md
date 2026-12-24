---
id: approval-views-omit-floor-warning
title: 床を割った評価の警告が承認の画面に出ない
status: 是正済
priority: 高
kind: 不具合
opened: 2026-12-23
closed: 2026-12-24
related: [harness-operations]
---
# [approval-views-omit-floor-warning] 床を割った評価の警告が承認の画面に出ない

**状態**: 是正済 / **優先**: 高 / **種別**: 不具合

## 現象

再評価や bless で holdout の PF が床を割ると payload に floor_warning と floor_detail が入るが、表示するのは commands.py の _approval_detail だけで、afx ctl approval show (ops/client.py)・web・Discord の承認カードには出ない。2026-12-23 の再評価で holdout PF 0.842 の戦略が警告なしで承認の依頼に出た。PF の数値自体は表示される。

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-24: 承認の詳細・ctl・web・Discord カードに床割れなどの警告を出す (ops/approval_warnings.py)。2026-12-24 に配備

## 経緯

- 2026-12-23: 起票。
- 2026-12-24: 優先: 高、関連: [harness-operations] — 設計 2026-12-23-harness-operations-design.md の段 1・2 で扱う: 承認の材料から警告が落ちる。ハーネスの推奨も同じ材料を読むので最初に直す
- 2026-12-24: 状態: 実装中 — 承認詳細に warnings を足し、ctl・web・承認カードに出す
- 2026-12-24: 是正内容 — 承認の詳細・ctl・web・Discord カードに床割れなどの警告を出す (ops/approval_warnings.py)。2026-12-24 に配備
