---
id: news-collection-holds-core-lock
title: ニュースと指標の収集が資金保護と同じ排他の中で待つ
status: 是正済
priority: 高
kind: 不具合
opened: 2026-12-26
closed: 2026-12-26
related: []
---
# [news-collection-holds-core-lock] ニュースと指標の収集が資金保護と同じ排他の中で待つ

**状態**: 是正済 / **優先**: 高 / **種別**: 不具合

## 現象

30 分ごとの収集は scheduler の tick の中で、core_lock を持ったまま源を 1 つずつ取得する (scheduler.py の on_news_cycle、service.py の tick)。1 源の待ちは data_hook_timeout_sec (既定 30 秒、転送や少しずつの応答では更に延びる) までなので、多くの源が遅いと次の資金保護の tick と同じ排他を使う操作が数分待つ。取得を排他と tick の外へ出し、保存だけを短く行う。経済指標の取得も同じ形。

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-26: ニュースと経済指標の取得を裏の thread と使い捨ての子 process に移した (1 源の総時間は 60 秒まで)。DB の写しに 1 件 3 秒の配信元 6 件をつないだ測定で、収集中の core_lock の待ちは 20.07 秒から 0.00 秒。2026-12-26 に配備し、最初のニュースの収集が以前と同じ件数で終わることを確かめた。価格の取得の待ちは tick-quote-fetch-holds-core-lock で扱う。

## 経緯

- 2026-12-26: 起票。
- 2026-12-26: 状態: 裁定待ち — 設計 C1 (specs/2026-12-26-fetch-outside-core-lock-design.md)。通信だけを裏へ出し、経済指標の保存は scheduler に残す。codex のレビュー 8 件を反映
- 2026-12-26: 状態: 実装中 — 利用者が設計 C2 を了承 (2026-12-26)
- 2026-12-26: 是正内容 — ニュースと経済指標の取得を裏の thread と使い捨ての子 process に移した (1 源の総時間は 60 秒まで)。DB の写しに 1 件 3 秒の配信元 6 件をつないだ測定で、収集中の core_lock の待ちは 20.07 秒から 0.00 秒。2026-12-26 に配備し、最初のニュースの収集が以前と同じ件数で終わることを確かめた。価格の取得の待ちは tick-quote-fetch-holds-core-lock で扱う。
