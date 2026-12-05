---
id: rd-b1-unreachable-path-removal
title: 到達しない経路の削除 (turn budget・mode/autopilot)
status: 是正済
priority: 高
kind: 保守
opened: 2026-12-05
closed: 2026-12-05
related: []
---
# [rd-b1-unreachable-path-removal] 到達しない経路の削除 (turn budget・mode/autopilot)

**状態**: 是正済 / **優先**: 高 / **種別**: 保守

## 現象

目的: 生産者のない経路を削除して後続変更の分岐とテスト負担を減らす。利用者には状態・失敗表示と保守対象が減る効果。

含む差分 ID と要点 (出典: 差分表):
- D06 (§12.2): 生産者のない turn_policy と専用 guard・summary 経路を削除。通常の最大ターン・期限・改善 tool 予算は維持 (規模 M、runners/turn_budget ほか約7 file)
- D08 (§13.2): 到達しない autopilot・mode・autopilot_restricted を状態・権限制御から除去。保存済み値の読取互換は別扱い (規模 M、約8 file)

前提の束: なし

危険: mode 分岐の撤去で閉場時の注文処理を変えないこと。規模 2M・約15 file。

正本の節: §12.2、§13.2 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

優先 (第1期): 束の定義と順序は差分整理の「一緒に入れる束」「推奨の順序」による。

吸収したチケット (0 件、各 id と現象の要点):
- なし

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-05: D06: 生産者のない turn_policy・turn budget の guard と summary 経路を削除 (通常の最大ターン・期限・改善 tool 予算は維持)。D08: AppState の mode/autopilot、閉場取消、ops の autopilot 制限、web の autopilot 表示を削除。state.json は旧版で読めるよう mode=learning・autopilot=false を固定値で書き続け、byte 一致 test で固定。レビュー 3 周 (codex → /code-review high → codex 閉鎖確認) で採用 12 件を閉鎖。判定は 5 束で、ブランチ起因の 4 件を是正済み。残る赤は main と同じ (news 文書 4 件・opencode 実 CLI 1 件)

## 経緯

- 2026-12-05: 起票。
- 2026-12-05: 是正内容 — D06: 生産者のない turn_policy・turn budget の guard と summary 経路を削除 (通常の最大ターン・期限・改善 tool 予算は維持)。D08: AppState の mode/autopilot、閉場取消、ops の autopilot 制限、web の autopilot 表示を削除。state.json は旧版で読めるよう mode=learning・autopilot=false を固定値で書き続け、byte 一致 test で固定。レビュー 3 周 (codex → /code-review high → codex 閉鎖確認) で採用 12 件を閉鎖。判定は 5 束で、ブランチ起因の 4 件を是正済み。残る赤は main と同じ (news 文書 4 件・opencode 実 CLI 1 件)
