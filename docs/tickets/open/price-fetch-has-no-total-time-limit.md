---
id: price-fetch-has-no-total-time-limit
title: 価格の取得 1 回の全体の時間に上限が無い
status: 設計待ち
priority: 低
kind: 不具合
opened: 2026-12-28
closed: null
related: [hard-reference-bars-starved-by-failing-pair, tick-quote-fetch-holds-core-lock]
---
# [price-fetch-has-no-total-time-limit] 価格の取得 1 回の全体の時間に上限が無い

**状態**: 設計待ち / **優先**: 低 / **種別**: 不具合

## 現象

価格の取得に渡す時間切れは、HTTP の受信 1 回ごとに数え直される。応答が細切れに遅れて届くと、1 回ごとの時間内なら失敗にならず、取得の予算 (既定 10 秒) を超えて待ち続ける。その間、足の保存と建玉の保護の処理が始まらない。通信層を模擬した確認では、時間切れ 5 秒の取得が 12 秒かかった。本番で起きた記録は無い。全部の足の取得に当てはまる

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-28: 起票。
