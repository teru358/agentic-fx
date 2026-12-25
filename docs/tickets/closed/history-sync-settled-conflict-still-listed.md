---
id: history-sync-settled-conflict-still-listed
title: 決着した足の食い違いが、同期の状態に残り続ける
status: 是正済
priority: 中
kind: 不具合
opened: 2026-12-24
closed: 2026-12-25
related: [history-sync-tail-short-session]
---
# [history-sync-settled-conflict-still-listed] 決着した足の食い違いが、同期の状態に残り続ける

**状態**: 是正済 / **優先**: 中 / **種別**: 不具合

## 現象

status の「既にある足と違う」の行は自動取得が数えた本数を出すため、衝突を記録・決着した後も消えず、--day での取り直しを勧め続ける (2026-12-15 に 14 件を決着した後も残ることを確認)

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-25: 設計 2026-12-25-long-run-small-fixes-design.md 3 節。決着した食い違いを status に出さない。関係する test と全体の束が緑

## 経緯

- 2026-12-24: 起票。
- 2026-12-25: 是正内容 — 設計 2026-12-25-long-run-small-fixes-design.md 3 節。決着した食い違いを status に出さない。関係する test と全体の束が緑
