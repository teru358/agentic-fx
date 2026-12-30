---
id: missions-finished-at-is-logical
title: missions.finished_at が実際より早い時刻になる
status: 凍結
priority: 低
opened: null
closed: null
related: []
backfilled: true
source_section: 未完了
kind: 不具合
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [missions-finished-at-is-logical]

**状態**: 凍結 / **優先**: 低 / **種別**: 不具合

## 現象・原因・処置案 (tickets.md からの移行、原文)

[missions-finished-at-is-logical] (低、同 観測 D) `missions.finished_at` は終端メソッドに渡す `now` で、親ゲート 3 本 (≒70 秒) の前に束縛される → 所要時間が 22% 過小。「論理終端時刻」と明記するか壁時計を別記録するか裁定

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: 所要時間の表示が短く出るだけ
- 2026-12-30: 再開の条件 — 所要時間を判断や上限の計算に使うとき

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-12-24: 優先: 低 — 凍結 (設計 2026-12-23-harness-operations-design.md): 所要時間の表示が短く出る
- 2026-12-24: 題名: 凍結: missions.finished_at が実際より早い時刻になる — 一覧で見分けるため題名に印を付けた
- 2026-12-30: 凍結 (前の状態: 設計待ち)
