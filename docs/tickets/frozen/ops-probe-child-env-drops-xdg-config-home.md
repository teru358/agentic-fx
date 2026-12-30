---
id: ops-probe-child-env-drops-xdg-config-home
title: afx ops の probe 子 process に XDG_CONFIG_HOME が渡らない
status: 凍結
priority: 低
opened: 2026-10-24
closed: null
related: [web-lan-access-bind-allow-auth]
kind: 不具合
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [ops-probe-child-env-drops-xdg-config-home] afx ops の probe 子 process に XDG_CONFIG_HOME が渡らない

**状態**: 凍結 / **優先**: 低 / **種別**: 不具合

## 現象

ops_setup/probe.py の run_probe は子 process (afx-ops probe) の env を {"PATH": os.defpath} だけにする。afx-ops は XDG_CONFIG_HOME を読み、無ければ pwd の home を見るので、利用者が既定外の XDG_CONFIG_HOME を使っていると wizard の書込み先 (本体 feature_config は環境変数を読む) と probe の読み先がずれる。本番の systemd unit の env との整合も含めて要確認。web-lan T2 統合 test は probe を env 付きで直接呼んで回避 (2026-10-24)。main 既存の挙動

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: 初期設定。XDG_CONFIG_HOME を既定から変えた環境だけに起きる
- 2026-12-30: 再開の条件 — その環境で導入に失敗したとき、または初期設定を作り直すとき

## 経緯

- 2026-10-24: 起票。
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-12-24: 優先: 低、題名: 凍結: afx ops の probe 子 process に XDG_CONFIG_HOME が渡らない — 凍結 (設計 2026-12-23-harness-operations-design.md): 初期設定
- 2026-12-30: 凍結 (前の状態: 設計待ち)
