---
id: clock-ahead-judges-forming-bars
title: 時計が先へずれている間、形成中の足で SL / TP を判定する
status: 設計待ち
priority: 中
kind: 不具合
opened: 2026-12-24
closed: null
related: [position-filled-ahead-of-clock-unprotected]
---
# [clock-ahead-judges-forming-bars] 時計が先へずれている間、形成中の足で SL / TP を判定する

**状態**: 設計待ち / **優先**: 中 / **種別**: 不具合

## 現象

足の確定は今の時計で決めるので、時計が先へずれていると形成中の足を確定した足として読む (datafeed/closed_bars.py)。途中までの高値・安値で SL / TP を判定して水位を進め、その足の残りの値動きは判定されない。既にある建玉すべてに及ぶ。実測では、ずれが 45 秒で 60 回中 15 回、90 秒以上で毎回起きた。90 秒までは新規も止まらず、知らせも出ない。取得元の時刻と今の時計のずれを見つけて知らせることと、確定の根拠を時計だけにしないことを検討する

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-24: 起票。
