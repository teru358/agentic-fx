---
id: environment-read-failure-blamed-on-candidate
title: 候補の読取りに環境の都合で失敗すると候補の変更と扱う所が残る
status: 実装中
priority: 低
kind: 不具合
opened: 2026-12-26
closed: null
related: [cross-cutting-invariant-review]
---
# [environment-read-failure-blamed-on-candidate] 候補の読取りに環境の都合で失敗すると候補の変更と扱う所が残る

**状態**: 実装中 / **優先**: 低 / **種別**: 不具合

## 現象

file 数の枯渇やディスクの入出力エラーで候補の hash を読めないとき、改善ループの最後の照合・履歴監査・切替の再開の 3 箇所が、環境の失敗でなく候補の変更や不合格として扱う。結果は不合格か旧版への巻き戻しで、安全側に倒れる。

## 原因

`hashes_of` は、候補のせい (`CandidateReadError`) と環境のせい (元の `OSError`) を分けて返す。次の 3 箇所は `OSError` をまとめて受けている。

- `ImproveLoop._final_hashes`: 候補が試験で書き換わったと扱う
- `history_audit._copy_differs` と、写しを作った直後の照合: 評価中に変わった、または汎用の失敗と扱う
- `switch._reverify_switched_journal`: 候補から作り直せないと扱い、旧版へ戻す

## 処置案・裁定

環境の失敗は、候補の判定をせずに後で試し直せる形で返す。

## 修正内容

## 経緯

- 2026-12-26: 起票。
- 2026-12-26: 状態: 実装中 — 同じ設計の 4 節。3 か所のうち切替の再開は直さない。利用者が了承
