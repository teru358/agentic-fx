---
id: close-retry-failure-skips-protection
title: 決済の再試行の書込み失敗で、同じ tick の建玉の保護が飛ぶ
status: 是正済
priority: 高
kind: 不具合
opened: 2026-12-23
closed: 2026-12-24
related: [submitted-order-left-unprotected, harness-operations]
---
# [close-retry-failure-skips-protection] 決済の再試行の書込み失敗で、同じ tick の建玉の保護が飛ぶ

**状態**: 是正済 / **優先**: 高 / **種別**: 不具合

## 現象

決済の途中の注文 (CLOSING) の再試行で、broker の決済の後の仕様の取得か DB の書込みが失敗すると、例外が tick を抜け、同じ tick の他の建玉の SL/TP が判定されない (core/scheduler.py の _retry_close)。原因が続く間は毎 tick 同じになる。黙って進めないための既存の契約 (test_closing_retry_db_failure_is_not_swallowed) があるので、失敗を記録して見せたうえで保護を続ける形にするかを決める。以前からある。

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-24: 再試行の失敗を記録と通知に変え、他の建玉の保護を続ける。broker に送った後の失敗は送り直さず、結果不明として照合に渡す。関係する test はすべて成功

## 経緯

- 2026-12-23: 起票。
- 2026-12-24: 優先: 高、関連: [submitted-order-left-unprotected, harness-operations] — 設計 2026-12-23-harness-operations-design.md の仕分けで先に続ける: 資金保護。同じ tick の建玉の保護が飛ぶ
- 2026-12-24: 是正内容 — 再試行の失敗を記録と通知に変え、他の建玉の保護を続ける。broker に送った後の失敗は送り直さず、結果不明として照合に渡す。関係する test はすべて成功
