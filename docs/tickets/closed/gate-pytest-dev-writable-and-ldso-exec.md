---
id: gate-pytest-dev-writable-and-ldso-exec
title: gate の pytest は /dev 全体が書き込み可で ld.so 経由で任意の ELF を起動できる
status: 是正済
priority: 高
opened: 2026-10-03
closed: 2026-12-25
related: [gate-pytest-worker-dev-dir-rw, harness-operations]
kind: 不具合
---
# [gate-pytest-dev-writable-and-ldso-exec] gate の pytest は /dev 全体が書き込み可で ld.so 経由で任意の ELF を起動できる

**状態**: 是正済 / **優先**: 高 / **種別**: 不具合

## 現象

gate_pytest_worker の allowlist は /dev をディレクトリ単位で書き込み可にしており、ld.so (汎用ランチャ、memory landlock-execute-semantics) の実行も許している。候補 plugin のテストコードが任意の ELF を起動できる (2026-10-03、plugin worker Landlock の設計中に確認)。

## 原因

## 処置案・裁定

/dev は必要なファイル (null、urandom) だけに絞る。ld.so の exec を許さない (interpreter_files_for の結果から ld.so を除く、または実行を python 実体のみに)。plugin worker の allowlist と同じ自己検査を gate にも掛ける。

## 修正内容

- 2026-12-25: 設計 2026-12-24-isolation-secrets-resources-design.md 1 節。test の worker の書込みと実行を必要な file だけに絞り、環境の変化は候補のせいにしない。関係する test と全体の束が緑

## 経緯

- 2026-10-03: 起票。
- 2026-10-23: 関連: [gate-pytest-worker-dev-dir-rw] — 重複チケット gate-pytest-worker-dev-dir-rw を本件に統合 (2026-10-23 棚卸し)
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-12-24: 優先: 高、関連: [gate-pytest-worker-dev-dir-rw, harness-operations] — 設計 2026-12-23-harness-operations-design.md の仕分けで先に続ける: 隔離。生成コードの検査の穴
- 2026-12-25: 是正内容 — 設計 2026-12-24-isolation-secrets-resources-design.md 1 節。test の worker の書込みと実行を必要な file だけに絞り、環境の変化は候補のせいにしない。関係する test と全体の束が緑
