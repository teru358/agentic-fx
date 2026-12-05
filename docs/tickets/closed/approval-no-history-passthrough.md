---
id: approval-no-history-passthrough
status: 見送り
priority: 低
opened: null
closed: 2026-12-05
related: []
backfilled: true
source_section: 未完了
kind: 不具合
---
# [approval-no-history-passthrough]

**状態**: 見送り / **優先**: 低 / **種別**: 不具合

## 現象・原因・処置案 (tickets.md からの移行、原文)

[approval-no-history-passthrough] (低) `plugin/approval.py` の `_validate_kind`/`_validate_strategy` (holdout.run_in_sample の第 3 消費者) は NoHistoryError を捕捉せず素通し (旧回廊 [D-5] と同系)。gate 判定に落とすかは D-5 と束で判断

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-12-05: 見送り理由 — 正本で不要のため閉じる (§9.1 holdout.run_in_sample 経路ごと廃止。残る NoHistoryError 素通しは全期間の床の検査で再確認)
