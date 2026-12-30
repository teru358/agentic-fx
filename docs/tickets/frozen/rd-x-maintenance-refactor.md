---
id: rd-x-maintenance-refactor
title: 保守リファクタ (重複実装・ハードコードの整理)
status: 凍結
priority: 低
kind: 保守
opened: 2026-12-05
closed: null
related: []
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [rd-x-maintenance-refactor] 保守リファクタ (重複実装・ハードコードの整理)

**状態**: 凍結 / **優先**: 低 / **種別**: 保守

## 現象

目的: 純リファクタ。正本の契約に影響しない重複・散在・ハードコードの整理。

含む差分 ID と要点 (出典: 差分表):
- 正本の差分表 (B1〜B13) には無い実務上の束。個別の内容は下の吸収元を参照

前提の束: なし

危険: 個別の吸収元の注記に従う

正本の節: §12.1 の契約に影響なし (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

吸収したチケット (8 件、各 id と現象の要点):
- backend-descriptor (backend 別の if 分岐が 5 ファイルに散在): (Minor): backend 別 if-ladder ×5 (service/factory/worker_runner/mission_work…
- credentials-file-copied-unused: (低、CR10) `ClaudeRunner.__init__(credentials_file_copied)` が未使用
- db-rebuild-helper (DB の table rebuild migration が 7 本重複している): (Minor): store/db.py の table rebuild migration 7 本を parameterised helper に …
- indicator-result-wire-validation-unify (指標結果の検査が 2 箇所に重複している): 起票 2026-09-18 (iw 2 周目 CR8 見送り): `plugin/sandbox._validate_indicator_result…
- normalize-reason-duplicated: (低、CR5) `cli_runner._normalize_reason` が local_runner.py:39-56 の逐語複製、`_MAX_…
- opencode-as-mb-hardcode: (低、CR8) mission_worker.py:703 の `max(as_mb, 262144)` を settings 化 (テスト pin …
- plugin-lock-wait-notice-on-wait-argument (plugin lock の待機通知を on_wait 引数に置き換える): deploy CLI の「他の操作の完了を待っています」通知は switch.set_plugin_lock_wait_notice の proces…
- rpc-call-helper (RPC の framing が 2 箇所で重複実装されている): (Minor): mission_worker の `_RagRpcProxy._call` / `_make_rpc_client.call` の …

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: 整理だけで、動作は変わらない
- 2026-12-30: 再開の条件 — 重複した実装が原因の不具合が出たとき、または該当する所を大きく変えるとき

## 経緯

- 2026-12-05: 起票。
- 2026-12-24: 優先: 低、題名: 凍結: 保守リファクタ (重複実装・ハードコードの整理) — 凍結 (設計 2026-12-23-harness-operations-design.md): 動作は変わらない
- 2026-12-30: 凍結 (前の状態: 設計待ち)
