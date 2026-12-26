---
id: improve-runner-choice
title: 改善の実行ごとに backend とモデルを選べるようにする (codex・claude・opencode)
status: 設計待ち
priority: 中
kind: 機能
opened: 2026-11-08
closed: null
related: [web-plugin-improve-hub, improve-run-summary-for-humans, harness-operations]
---
# [improve-runner-choice] 改善の実行ごとに backend / model の候補を選べるようにする

**状態**: 設計待ち / **優先**: 中 / **種別**: 機能

## 現象

改善の backend / model は settings.runner.improve で固定で、実行ごとに選ぶ口が無い。設計は web-plugin-improve-hub の段 C

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-11-08: 起票。
- 2026-12-24: 関連: [web-plugin-improve-hub, improve-run-summary-for-humans, harness-operations] — 設計 2026-12-23-harness-operations-design.md の段 1・2 で扱う: 指示の中で backend / model を選ぶ口として入れる
- 2026-12-26: 題名: 改善の実行ごとに backend とモデルを選べるようにする (codex・claude・opencode) — 利用者の決定: codex の中のモデルだけでなく、claude と opencode への切替も含める。順 7 (設定の反映) の後に行う
