---
id: afx-init-reset-builtin
title: afx init --reset (内蔵のリセット) を追加する
status: 凍結
priority: 低
opened: 2026-10-12
closed: null
related: [first-run-setup]
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [afx-init-reset-builtin] afx init --reset (内蔵のリセット) を追加する

**状態**: 凍結 / **優先**: 低 / **種別**: 機能

## 現象

first-run spec v1.0 §4.5 はリセットを独立スクリプト scripts/first-run-reset.sh (venv / settings が壊れていても動く) に置いた。内蔵版は後回し。追加するなら所有判定 (instance_id、ops.toml の instance_root、unit の WorkingDirectory) の規則をスクリプトと 1 箇所に共通化し、二重確認と非端末の規律を同じにする。

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: 初期設定の改善で、動いている環境には影響しない
- 2026-12-30: 再開の条件 — 初期設定を作り直すとき (ロードマップ順 11)、または新しい環境の導入で実際に困ったとき

## 経緯

- 2026-10-12: 起票。
- 2026-12-24: 優先: 低、題名: 凍結: afx init --reset (内蔵のリセット) を追加する — 凍結 (設計 2026-12-23-harness-operations-design.md): 初期設定
- 2026-12-30: 凍結 (前の状態: 設計待ち)
