---
id: ctl-status-shows-active-gate-floor
title: afx ctl status に稼働中の収益性フロア 3 値を出す
status: 見送り
priority: 低
opened: 2026-10-22
closed: 2026-12-05
related: []
---
# [ctl-status-shows-active-gate-floor] afx ctl status に稼働中の収益性フロア 3 値を出す

**状態**: 見送り / **優先**: 低 / **種別**: 機能

## 現象

docs/operations/improve-floor-revert.md 手順 4: daemon が起動時に読んだ improve.gate の min_pf / require_positive_avg_r / require_holdout_evaluable を daemon 内部から確認する面が無い (`afx ctl status` も起動 journal も出さない)。現状は再起動の成否と次の承認 payload の profitability_floor で代用している。status に 1 行足すだけでよい。

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-10-22: 起票。
- 2026-12-05: 見送り理由 — 正本で不要のため閉じる (§14 require_holdout_evaluable 廃止、床は §9.2 で保存・表示。手順書 improve-floor-revert も旧)
