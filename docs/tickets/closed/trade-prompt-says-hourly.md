---
id: trade-prompt-says-hourly
status: 是正済
priority: 低
opened: 2026-09-28
closed: 2026-11-22
related: []
backfilled: true
source_section: 未完了
kind: 不具合
---
# [trade-prompt-says-hourly]

**状態**: 是正済 / **優先**: 低 / **種別**: 不具合

## 現象・原因・処置案 (tickets.md からの移行、原文)

**[trade-prompt-says-hourly] 起票 2026-09-28 (低)**: 取引判断 prompt の冒頭「1 時間毎に呼び出され」が固定文言のまま (判断足 15m では 15 分毎)。`decision_timeframe` から「N 分毎」を生成するか文言を「判断足の確定ごとに」に

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-25: 種別: 不具合 — 種別を付与

## 修正内容

- 2026-11-22: 解消済みを確認: trade_mission.md の冒頭は「判断足ごとに呼び出され」になっている (f8e50406、2026-11-05)。
