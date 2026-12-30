---
id: runner-trade-backend-error-wording-mismatch
title: runner.trade の backend の検証文言が受け付け方と食い違う
status: 凍結
priority: 低
opened: 2026-10-02
closed: null
related: []
kind: 不具合
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [runner-trade-backend-error-wording-mismatch] runner.trade の backend の検証文言が受け付け方と食い違う

**状態**: 凍結 / **優先**: 低 / **種別**: 不具合

## 現象

config.py:115 のパターンは 4 種を受けてから 2 種を拒否する。example のコメントは local | claude で現物と一致。文言だけの不一致。

## 原因

## 処置案・裁定

パターンを 2 種に絞るか、拒否の文面を揃える。

## 修正内容

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: 文言だけの食い違い
- 2026-12-30: 再開の条件 — その検証の文か、取引判断の backend の選択を変えるとき

## 経緯

- 2026-10-02: 起票。
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-12-24: 優先: 低、題名: 凍結: runner.trade の backend の検証文言が受け付け方と食い違う — 凍結 (設計 2026-12-23-harness-operations-design.md): 文言
- 2026-12-30: 凍結 (前の状態: 設計待ち)
