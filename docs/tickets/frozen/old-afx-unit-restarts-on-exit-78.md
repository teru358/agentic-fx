---
id: old-afx-unit-restarts-on-exit-78
title: 古い生成の afx unit は終了コード 78 でも再起動を繰り返す
status: 凍結
priority: 低
kind: 不具合
opened: 2026-12-07
closed: null
related: []
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [old-afx-unit-restarts-on-exit-78] 古い生成の afx unit は終了コード 78 でも再起動を繰り返す

**状態**: 凍結 / **優先**: 低 / **種別**: 不具合

## 現象

2026-10 以前に生成した afx の user unit は RestartPreventExitStatus に 78 を含まない。設定の版不一致などで daemon が 78 で終わっても systemd が再起動を繰り返す (Dunia で確認。本機の unit は 78 を含む)。unit の再生成か、移行時の案内が要る。

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: 初期設定。2026-10 以前に作った unit だけに起き、この機の unit は当たらない
- 2026-12-30: 再開の条件 — 古い unit が残る環境で再起動の繰り返しが起きたとき、または初期設定を作り直すとき

## 経緯

- 2026-12-07: 起票。
- 2026-12-24: 優先: 低、題名: 凍結: 古い生成の afx unit は終了コード 78 でも再起動を繰り返す — 凍結 (設計 2026-12-23-harness-operations-design.md): 初期設定。本番の unit が該当しないことだけ先に確かめる
- 2026-12-30: 凍結 (前の状態: 設計待ち)
