---
id: codex-model-list-reaches-github
title: 隔離の外で起こす codex が github.com へ接続しようとする
status: 設計待ち
priority: 低
kind: 保守
opened: 2026-12-27
closed: null
related: [improve-runner-choice]
---
# [codex-model-list-reaches-github] 隔離の外で起こす codex が github.com へ接続しようとする

**状態**: 設計待ち / **優先**: 低 / **種別**: 保守

## 現象

使い捨ての daemon の受入で、egress の表に無い github.com:443 への要求を試験の proxy が記録した。codex を使う回にだけ出るので、モデル一覧の app-server か版の確認で起こす codex と推定。送る内容と、止めても一覧が取れるかは未確認

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-27: 起票。
