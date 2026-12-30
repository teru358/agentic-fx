---
id: codex-model-list-reaches-github
title: 隔離の外で起こす codex が github.com へ接続しようとする
status: 是正済
priority: 低
kind: 保守
opened: 2026-12-27
closed: 2026-12-30
related: [improve-runner-choice]
---
# [codex-model-list-reaches-github] 隔離の外で起こす codex が github.com へ接続しようとする

**状態**: 是正済 / **優先**: 低 / **種別**: 保守

## 現象

使い捨ての daemon の受入で、egress の表に無い github.com:443 への要求を試験の proxy が記録した。codex を使う回にだけ出るので、モデル一覧の app-server か版の確認で起こす codex と推定。送る内容と、止めても一覧が取れるかは未確認

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-30: モデル一覧の app-server を `-c features.plugins=false` で起こす。空の環境で github.com・api.github.com・chatgpt.com への接続の試みが 3 → 0 になり、ログイン済みの環境で一覧が前後で一致することを codex-cli 0.180.0 で確かめた

## 経緯

- 2026-12-27: 起票。
- 2026-12-30: 状態: 設計待ち、優先: 低 — 原因を実測で特定 (codex-cli 0.180.0、空の HOME、全要求を断る記録用 proxy)。`codex --version` は通信しない。モデル一覧の `codex app-server` は起動時に github.com・api.github.com・chatgpt.com へ接続を試みる。`-c features.plugins=false` を付けると 3 つとも無くなり、一覧の応答は同じ大きさで返った。`check_for_update_on_startup=false` では変わらない。直し方の案: `setup/checks.py` の一覧の起動にこの引数を足す。認証済みの環境で一覧の中身が変わらないことは未確認
- 2026-12-30: 是正内容 — モデル一覧の app-server を `-c features.plugins=false` で起こす。空の環境で github.com・api.github.com・chatgpt.com への接続の試みが 3 → 0 になり、ログイン済みの環境で一覧が前後で一致することを codex-cli 0.180.0 で確かめた
- 2026-12-30: 残る制約: codex は知らない機能名を渡すと起動を断る。plugins の機能を持たない版では一覧が取れず、初期設定ではモデル名の手入力になる。廃止した機能名は受け付ける (0.180.0 で確認)
