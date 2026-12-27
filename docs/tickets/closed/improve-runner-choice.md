---
id: improve-runner-choice
title: 改善の実行ごとに backend とモデルを選べるようにする (codex・claude・opencode)
status: 是正済
priority: 中
kind: 機能
opened: 2026-11-08
closed: 2026-12-27
related: [web-plugin-improve-hub, improve-run-summary-for-humans, harness-operations]
---
# [improve-runner-choice] 改善の実行ごとに backend / model の候補を選べるようにする

**状態**: 是正済 / **優先**: 中 / **種別**: 機能

## 現象

改善の backend / model は settings.runner.improve で固定で、実行ごとに選ぶ口が無い。設計は docs/superpowers/specs/2026-12-27-improve-runner-choice-design.md

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-27: 改善の監理の指示に backend とモデルを固定し、回の前に選んだモデルで canary と自己試験を通してから、その回だけに使う (68c00ca9、2026-12-27 配備)。codex と claude は実 CLI で完走を確認。opencode は 1.x だけに対応し、2.x は opencode-v2-under-isolation で扱う

## 経緯

- 2026-11-08: 起票。
- 2026-12-24: 関連: [web-plugin-improve-hub, improve-run-summary-for-humans, harness-operations] — 設計 2026-12-23-harness-operations-design.md の段 1・2 で扱う: 指示の中で backend / model を選ぶ口として入れる
- 2026-12-26: 題名: 改善の実行ごとに backend とモデルを選べるようにする (codex・claude・opencode) — 利用者の決定: codex の中のモデルだけでなく、claude と opencode への切替も含める。順 7 (設定の反映) の後に行う
- 2026-12-27: 優先: 中 — 選べるモデルの確認を条件に加える (2026-12-27、利用者の指摘)。今は起動時に CLI の版と認証しか見ず、モデル名は実行して初めて失敗する。codex は CLI の一覧、claude は一覧を出す命令が無いので 1 回の疎通、opencode と local は llama-swap の一覧 (opencode の設定 file は afx が毎回自分で作るので、opencode に登録済みのモデルは関係しない) で確かめる。opencode の無料の外部モデルは対象にしない。CLI の版が変わったら確かめ直す
- 2026-12-27: 状態: 裁定待ち — 設計 2026-12-27-improve-runner-choice-design.md の版 3。改善の監理の指示に backend とモデルを固定する。sol のレビュー 2 周 (0/5/0、0/2/0) を全件採用。利用者の了承待ち
- 2026-12-27: 状態: 実装中 — 2026-12-27 利用者が版 3 を了承。選択は指示に固定、取引判断がローカルの間の opencode は閉場中だけ
- 2026-12-27: 是正内容 — 改善の監理の指示に backend とモデルを固定し、回の前に選んだモデルで canary と自己試験を通してから、その回だけに使う (68c00ca9、2026-12-27 配備)。codex と claude は実 CLI で完走を確認。opencode は 1.x だけに対応し、2.x は opencode-v2-under-isolation で扱う
