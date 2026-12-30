---
id: confirm-one-step-per-screen
title: 確認画面を 1 画面 1 操作にする
status: 是正済
priority: 中
kind: 機能
opened: 2026-12-30
closed: 2026-12-30
related: [harness-operations]
---
# [confirm-one-step-per-screen] 確認画面を 1 画面 1 操作にする

**状態**: 是正済 / **優先**: 中 / **種別**: 機能

## 現象

Claude Code の確認画面は 1 枚ごとに「項目を選ぶ」と「Accept で送る」の 2 操作が要る。設計は 2026-12-30-confirm-one-step-design.md。

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-30: 確かめた版の Claude Code (2.1.358) では、途中の画面と対象の依頼の最後の画面から選ぶ欄を外し、Accept だけで進むようにした。plugin と戦略の停止、週次の依頼は、最後に選ぶ形を残した。版は harness/check_confirm_screen.py で確かめて一覧に足す。設計は 2026-12-30-confirm-one-step-design.md

## 経緯

- 2026-12-30: 起票。
- 2026-12-30: 題名: 確認画面を 1 画面 1 操作にする — 方針の書き換えは policy-replace-request に分けた
- 2026-12-30: 状態: 実装中 — 設計 C1 を利用者が了承
- 2026-12-30: 是正内容 — 確かめた版の Claude Code (2.1.358) では、途中の画面と対象の依頼の最後の画面から選ぶ欄を外し、Accept だけで進むようにした。plugin と戦略の停止、週次の依頼は、最後に選ぶ形を残した。版は harness/check_confirm_screen.py で確かめて一覧に足す。設計は 2026-12-30-confirm-one-step-design.md
