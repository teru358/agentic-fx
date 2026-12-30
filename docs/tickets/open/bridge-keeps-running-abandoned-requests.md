---
id: bridge-keeps-running-abandoned-requests
title: bridge が、切断された足の取得を最後まで続けて次を待たせる
status: 設計待ち
priority: 低
kind: 不具合
opened: 2026-12-28
closed: null
related: [one-minute-bars-starved-when-pairs-exceed-budget, price-fetch-has-no-total-time-limit]
---
# [bridge-keeps-running-abandoned-requests] bridge が、切断された足の取得を最後まで続けて次を待たせる

**状態**: 設計待ち / **優先**: 低 / **種別**: 不具合

## 現象

afx が時間切れで切断しても、bridge は MT5 への足の取得を最後まで続ける。MT5 への要求は 1 本ずつなので、その間は正常な通貨の要求も待たされて時間切れになり、再要求が積み上がる。模擬では、1 回 180 秒かかる通貨と 2 秒の通貨の 2 つで、60 tick のあいだ両方 0 回だった。本番で起きた記録は未確認

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-28: 起票。
- 2026-12-30: 状態: 設計待ち、優先: 低 — 本番の記録 (2026-12 の client 側 22,576 要求) では、MT5 の lock の占有は最長 108 ms、lock 待ちは最長 4.7 ms で、積み上がりは起きていない。条件つきで後に回す。着手の条件: 占有か待ちが 1 秒を超える、または時間切れが続く。最小の案は、lock を取った直後に切断済みの要求を捨てること (実行中の呼出しは止まらない)
