---
id: history-sync-settled-conflict-still-listed
title: 決着した足の食い違いが、同期の状態に残り続ける
status: 設計待ち
priority: 中
kind: 不具合
opened: 2026-12-24
closed: null
related: [history-sync-tail-short-session]
---
# [history-sync-settled-conflict-still-listed] 決着した足の食い違いが、同期の状態に残り続ける

**状態**: 設計待ち / **優先**: 中 / **種別**: 不具合

## 現象

status の「既にある足と違う」の行は自動取得が数えた本数を出すため、衝突を記録・決着した後も消えず、--day での取り直しを勧め続ける (2026-12-15 に 14 件を決着した後も残ることを確認)

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-24: 起票。
