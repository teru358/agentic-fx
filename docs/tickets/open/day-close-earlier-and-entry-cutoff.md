---
id: day-close-earlier-and-entry-cutoff
title: 日次の精算の時刻を銘柄ごとの設定にし、既定を NY 16:45 にする
status: 実装中
priority: 中
kind: 機能
opened: 2026-12-29
closed: null
related: []
---
# [day-close-earlier-and-entry-cutoff] 日次の精算の時刻を銘柄ごとの設定にし、既定を NY 16:45 にする

**状態**: 実装中 / **優先**: 中 / **種別**: 機能

## 現象

精算の直前に建てた signal は成績が悪く、精算の時刻 (NY 16:55) は spread が広い。実測と規則は docs/superpowers/specs/2026-12-29-day-close-time-per-pair-design.md

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-29: 起票。
- 2026-12-29: 状態: 実装中 — 新規の制限は取り下げ (利用者の意見と測り直し)。精算の時刻だけを銘柄ごとの設定にする設計 C3 の実装を利用者が了承
- 2026-12-29: 優先: 中 — 上乗せの採点を取り込んで着手
- 2026-12-29: 状態: 実装中 — 実装とレビューの指摘の修正まで済み。上乗せと合わせた確認と配備が残る
