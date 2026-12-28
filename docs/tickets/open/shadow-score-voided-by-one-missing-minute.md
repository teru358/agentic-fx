---
id: shadow-score-voided-by-one-missing-minute
title: 1 分足が 1 本欠けるだけで、その日の採点が全部無効になる
status: 実装中
priority: 中
kind: 不具合
opened: 2026-12-28
closed: null
related: [rd-b6-v2-identity-weekly-judgment]
---
# [shadow-score-voided-by-one-missing-minute] 1 分足が 1 本欠けるだけで、その日の採点が全部無効になる

**状態**: 実装中 / **優先**: 中 / **種別**: 不具合

## 現象

採否の採点 (resolve_shadow) は、期限までに足の無い分が 1 つでもあると全体を data_insufficient にする。2026-12-24 (値動きが少なく、足のできない分があった) の採否は 12 件すべてが無効になり、close_pressure_followthrough の新しい版は 10 件中 8 件が数えられない。約定と SL/TP の判定は、後の足が届いた穴を受け入れる。戦略の週次判定に要る 30 件が貯まりにくくなる。rd-b6-v2-identity-weekly-judgment と一緒に設計する。

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-28: 起票。
- 2026-12-28: 状態: 設計待ち — 本番の採点 313 件のうち 23 件が該当し、欠けはどれも 1〜2 分の連続だった。期限までに後の足が届く欠けだけを飛ばす設計案を書いた (了承待ち)
- 2026-12-28: 状態: 実装中 — 設計 2026-12-28-score-gap-design.md C2 を利用者が了承 (作業用 branch での実装)
