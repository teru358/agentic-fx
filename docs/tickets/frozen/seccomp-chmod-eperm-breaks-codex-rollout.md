---
id: seccomp-chmod-eperm-breaks-codex-rollout
title: seccomp の chmod/fchmod EPERM で codex の rollout 書込みが失敗する
status: 凍結
priority: 低
opened: 2026-10-11
closed: null
related: [real-cli-selftest-should-exercise-tools-call]
kind: 不具合
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [seccomp-chmod-eperm-breaks-codex-rollout] seccomp の chmod/fchmod EPERM で codex の rollout 書込みが失敗する

**状態**: 凍結 / **優先**: 低 / **種別**: 不具合

## 現象

隔離下の codex 0.162.1 は起動時に PATH alias 作成と rollout (session jsonl) 書込みで Operation not permitted (os error 1) を出す (自己試験・実 mission とも)。seccomp improve-cli/1 の表で chmod / fchmod が EPERM のため (Rust std の set_permissions)。codex は WARNING を出して続行するので非致命だが、rollout は残らず、将来の版で fatal 化し得る。閉鎖案: 自分の rw 領域内の chmod / fchmod を許す (Landlock が領域を限るので危険は小さい) か、拒否を残すなら spec §12 の残余として明記。

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: codex の記録の書込みだけが失敗し、改善は続く
- 2026-12-30: 再開の条件 — codex が続行できなくなったとき、またはその記録が要るとき

## 経緯

- 2026-10-11: 起票。
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-12-24: 優先: 低、題名: 凍結: seccomp の chmod/fchmod EPERM で codex の rollout 書込みが失敗する — 凍結 (設計 2026-12-23-harness-operations-design.md): codex の記録の書込みだけ
- 2026-12-30: 凍結 (前の状態: 設計待ち)
