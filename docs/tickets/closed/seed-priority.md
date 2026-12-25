---
id: seed-priority
title: ユーザーの種まきより古い observation が選ばれ指示が無視された
status: 是正済
priority: 高
opened: null
closed: 2026-12-25
related: [harness-operations]
backfilled: true
source_section: 未完了
---
# [seed-priority]

**状態**: 是正済 / **優先**: 高 / **種別**: 機能

## 現象・原因・処置案 (tickets.md からの移行、原文)

[seed-priority] ユーザー種まき #26 (open) より過去 observation #18 が選ばれ #26 の指示 (5/20 固定) が無視された。規約上正当だが source=user の open を優先させるかは設計判断

## 修正内容

- 2026-12-25: 利用者の課題を担当の中で先に示す節を足し (20 件まで)、進まなかった理由を渡す。3 回失敗した課題は優先から外す。同 2 節

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-02: 状態: 裁定待ち、優先: 低、題名: ユーザーの種まきより古い observation が選ばれ指示が無視された — 仕分け (2026-10-02、現物で成立を確認): source=user の open を優先させるかの判断が要る。 根拠: store/backlog.py:26,60 は ORDER BY id で選び、source=user を優先する規則は見当たらない。
- 2026-12-24: 優先: 高、関連: [harness-operations] — 設計 2026-12-23-harness-operations-design.md の段 1・2 で扱う: 利用者の指示より古い課題が選ばれる。「初回の指示」が効く前提に反する
- 2026-12-25: 是正内容 — 利用者の課題を担当の中で先に示す節を足し (20 件まで)、進まなかった理由を渡す。3 回失敗した課題は優先から外す。同 2 節
