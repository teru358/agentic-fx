---
id: rd-x-sandbox-false-reject
title: 改善 sandbox 検査の誤拒否
status: 設計待ち
priority: 中
kind: 保守
opened: 2026-12-05
closed: null
related: []
---
# [rd-x-sandbox-false-reject] 改善 sandbox 検査の誤拒否

**状態**: 設計待ち / **優先**: 中 / **種別**: 保守

## 現象

目的: df.open や to_datetime など、列・型変換の正当な使用を AST 検査が拒否して改善 mission が gate_failed になる問題。事前検査も含む。

含む差分 ID と要点 (出典: 差分表):
- 正本の差分表 (B1〜B13) には無い実務上の束。個別の内容は下の吸収元を参照

前提の束: なし

危険: 個別の吸収元の注記に従う

正本の節: §8.3 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

吸収したチケット (2 件、各 id と現象の要点):
- plugin-ast-open-attribute-false-positive (plugin AST 検査が df.open (OHLCV 列の属性参照) を reject する): improve mission 2656 (2026-10-31) が gate_failed: test_plugin.py: attribute …
- sandbox-to-datetime-and-staging-precheck (改善 sandbox: to_datetime 拒否と test_plugin.py の事前検査欠如): mission 2037 は backtest 3 回 ok の後、最終 gate で test_plugin.py の pd.to_datetime…

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-05: 起票。
