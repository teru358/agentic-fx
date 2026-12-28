---
id: reference-daily-session-completeness
title: 非24時間銘柄の1d参照を取引セッションに沿って確定する
status: 是正済
priority: 中
kind: 不具合
opened: 2026-11-14
closed: 2026-12-28
related: [improve-eval-window-reference-availability]
---
# [reference-daily-session-completeness] 非24時間銘柄の1d参照を取引セッションに沿って確定する

**状態**: 是正済 / **優先**: 中 / **種別**: 不具合

## 現象

参照日足は UTC の 24 個の 1h 時刻がすべて揃うことを要求しており、非24時間銘柄の US500・JP225・USOIL では全期間、XAUUSD では調査時点の in-sample に実効 1d が無い。XAUUSD の全期間 32 日は 2026-09-21 以後に偏り、原因は未確認。商品・broker の取引セッション・休止時間・DST と確定時刻を調べ、live producer と backtest が同じ日足完全性・終端を使う契約を設計する。未来参照や休日の補間は入れず、非24時間・短縮取引・DST・セッションまたぎの fixture で検証する。評価区間の設計は使えない座標を外すだけでこの欠陥を直さない。日足規則を変えたら評価区間の規則版と U/S を測り直す。

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-28: 参照系列の 4 時間足・日足は、週末の閉場と (通貨ペア以外は) NY 17 時台を除いた時間が揃えば作り、区切りが終わってから渡す。再生の規則は版 5。実データで US500・USOIL・XAUUSD 369、JP225 370、EURUSD 383 / 390 平日。作れない日は祝日・短縮日と取り込み途中の当日だけ。設計は 2026-12-28-reference-daily-session-design.md

## 経緯

- 2026-11-14: 起票。
- 2026-12-28: 状態: 裁定待ち — 設計 2026-12-28-reference-daily-session-design.md (C2)。実測で US500・JP225・USOIL の日足は 1 日も作れていない。了承待ち
- 2026-12-28: 状態: 実装中 — 設計 C2 を利用者が了承。実装した。レビューと判定の後に閉じる
- 2026-12-28: 是正内容 — 参照系列の 4 時間足・日足は、週末の閉場と (通貨ペア以外は) NY 17 時台を除いた時間が揃えば作り、区切りが終わってから渡す。再生の規則は版 5。実データで US500・USOIL・XAUUSD 369、JP225 370、EURUSD 383 / 390 平日。作れない日は祝日・短縮日と取り込み途中の当日だけ。設計は 2026-12-28-reference-daily-session-design.md
