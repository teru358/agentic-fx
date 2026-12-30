---
id: reference-late-bar-retry
title: 監視だけの銘柄の足が遅れて届くと、戦略がその回の判断を見送る
status: 設計待ち
priority: 低
kind: 不具合
opened: 2026-12-30
closed: null
related: []
---
# [reference-late-bar-retry] 監視だけの銘柄の足が遅れて届くと、戦略がその回の判断を見送る

**状態**: 設計待ち / **優先**: 低 / **種別**: 不具合

## 現象

watch_symbols の足は 1 足に 1 回しか取りに行かない (ingest._soft_miss)。確定の直後に届いていないと、次の取得は 1 足後になる。max_age が短い戦略はその回を見送り、既定の戦略は 1 本前の値で判断する。完成した履歴を使う backtest とは一致しない。外への要求の数を増やさない形で、判断の期限の内に取り直す

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-30: 起票。
