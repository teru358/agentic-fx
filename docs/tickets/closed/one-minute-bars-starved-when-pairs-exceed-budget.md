---
id: one-minute-bars-starved-when-pairs-exceed-budget
title: 1 分足の取得の合計が予算を超えると、片方の通貨が取れなくなる
status: 是正済
priority: 中
kind: 不具合
opened: 2026-12-28
closed: 2026-12-28
related: [hard-reference-bars-starved-by-failing-pair, price-fetch-has-no-total-time-limit]
---
# [one-minute-bars-starved-when-pairs-exceed-budget] 1 分足の取得の合計が予算を超えると、片方の通貨が取れなくなる

**状態**: 是正済 / **優先**: 中 / **種別**: 不具合

## 現象

2 通貨以上で、1 分足の取得の合計が tick の予算 (既定 10 秒) を超える間、後に取る通貨の 1 分足は残り時間が足りずに失敗する。失敗した通貨は次から後ろに回るので、順番が入れ替わらず、遅さが続く限り一度も取れない。所要 9 秒と 2 秒の 2 通貨で、40 tick のあいだ片方が 0 回だった。新規は止まるが、その通貨の建玉は SL などの判定に使う足が届かない。取引通貨が 1 つなら起きない (決済だけの通貨が残っている間は 2 つになる)

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-28: 時間が足りないための打ち切りを故障に数えず、1 分足を待ち始めた順に取る。失敗が続く足には 5 分に 1 回、予算と同じ長さで試す。設計: 2026-12-28-one-minute-fetch-rotation-design.md (C5)

## 経緯

- 2026-12-28: 起票。
- 2026-12-28: 状態: 裁定待ち — 設計 C2 (2026-12-28-one-minute-fetch-rotation-design.md)。codex のレビュー 2 回。了承待ち
- 2026-12-28: 是正内容 — 時間が足りないための打ち切りを故障に数えず、1 分足を待ち始めた順に取る。失敗が続く足には 5 分に 1 回、予算と同じ長さで試す。設計: 2026-12-28-one-minute-fetch-rotation-design.md (C5)
