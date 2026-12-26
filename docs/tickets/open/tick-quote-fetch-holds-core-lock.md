---
id: tick-quote-fetch-holds-core-lock
title: 資金保護の処理が排他の中で価格の取得を待つ
status: 設計待ち
priority: 高
kind: 不具合
opened: 2026-12-26
closed: null
related: [news-collection-holds-core-lock]
---
# [tick-quote-fetch-holds-core-lock] 資金保護の処理が排他の中で価格の取得を待つ

**状態**: 設計待ち / **優先**: 高 / **種別**: 不具合

## 現象

tick は core_lock の中で、期限を過ぎた day の建玉の決済 (_close_at_quote_if_due)、決済価格の無い古い記録の再決済 (_retry_price)、口座通貨への換算 (cycle_rate) のときに価格源へ問い合わせうる。応答が遅いと、他の建玉の保護と承認などが待つ。必要な気配と換算を排他の外で先に取り、鮮度を確かめて使う形にする (指値の約定前の気配は既にその形)。

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-26: 起票。
