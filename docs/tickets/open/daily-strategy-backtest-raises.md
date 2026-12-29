---
id: daily-strategy-backtest-raises
title: 1d の戦略は backtest が例外になり評価できない
status: 設計待ち
priority: 低
kind: 不具合
opened: 2026-12-29
closed: null
related: []
---
# [daily-strategy-backtest-raises] 1d の戦略は backtest が例外になり評価できない

**状態**: 設計待ち / **優先**: 低 / **種別**: 不具合

## 現象

`plugin/strategy_gate.py` は 1d を 24h に読み替えて再生に渡すが、`backtest/runner.py` の `ceil_to_bucket` は 24h を受けず ValueError になる (`parse_timeframe` は逆に 1d を受けない)。1d の戦略は backtest・承認・上乗せの計算ができない。`tests/backtest/test_cli.py` と `tests/plugin/test_strategy_gate.py` は再生を差し替えているので通ってしまう。今は 1d の戦略は無い。直すときは、差し替えない再生を 1d で通す test を置く。

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-29: 起票。
