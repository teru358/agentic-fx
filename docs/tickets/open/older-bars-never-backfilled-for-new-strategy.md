---
id: older-bars-never-backfilled-for-new-strategy
title: 新しい戦略に要る過去の足を取りに行かず、貯まるまで動かない
status: 実装中
priority: 中
kind: 不具合
opened: 2026-12-28
closed: null
related: [deployed-strategy-never-evaluated-notice]
---
# [older-bars-never-backfilled-for-new-strategy] 新しい戦略に要る過去の足を取りに行かず、貯まるまで動かない

**状態**: 実装中 / **優先**: 中 / **種別**: 不具合

## 現象

足の取得は、保存済みの足が 1 本でもあれば、その最新の少し前から今までしか要求しない。今ある本数より多くの足を要る戦略を配備しても、過去の分は取りに行かず、日が経って貯まるまで一度も判定できない。例: hurst_four_hour_followthrough は 1 時間足が 800 本要るのに保存は 737 本で、2026-12-15 の配備から動いていない。取得元 (MT5) の能力の表では 1 時間足は約 10 年分ある

## 原因

datafeed/ingest.py の prepare が、開始時刻を「保存が空なら計画の日数、あれば最新の足の少し前」で決め、必要な本数と比べない

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-28: 起票。
- 2026-12-28: 状態: 裁定待ち — 設計 C3 を書いた。codex のレビュー 3 回を反映
- 2026-12-28: 状態: 実装中 — 利用者が案を了承 (2026-12-28)
