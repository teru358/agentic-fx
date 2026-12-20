---
id: replay-econ-band-ignores-bar-width
title: 5m・15m の再生で、回避帯にかかる足でも指値が約定する
status: 設計待ち
priority: 中
kind: 不具合
opened: 2026-12-16
closed: null
related: []
---
# [replay-econ-band-ignores-bar-width] 5m・15m の再生で、回避帯にかかる足でも指値が約定する

**状態**: 設計待ち / **優先**: 中 / **種別**: 不具合

## 現象

scheduler の _judge_band が足幅ではなく 1 分で区間を作る。15m の足 12:00〜12:15 に対し回避帯が 12:05 に始まると交差なしと判定し、指値が約定する。本番は 1 分足なので影響しない。直すと再生の結果が変わるため、再生の規則の版を上げるかを合わせて決める。以前からある問題。

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-16: 起票。
