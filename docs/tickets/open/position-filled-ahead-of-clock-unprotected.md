---
id: position-filled-ahead-of-clock-unprotected
title: 時計が先へ誤っていた間に建てた建玉が、時計を直した後に守られない
status: 裁定待ち
priority: 低
kind: 不具合
opened: 2026-12-24
closed: null
related: [account-snapshot-future-ts-treated-fresh]
---
# [position-filled-ahead-of-clock-unprotected] 時計が先へ誤っていた間に建てた建玉が、時計を直した後に守られない

**状態**: 裁定待ち / **優先**: 低 / **種別**: 不具合

## 現象

時計が先へ誤っている間に約定すると、約定の時刻も未来で残る。時計を正しく戻すと、保護の判定を始める足がその未来の時刻になり、時計が追いつくまで SL / TP が判定されない (core/protection_reader.py の _held_times)。追いついた扱いになるので、知らせも出ない。以前からある。直す方向: 約定の時刻が今より先の建玉を見つけて知らせ、判定の開始を決め直す。約定の本当の時刻は記録から分からないので、どこから判定するかを先に決める

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-24: 起票。
- 2026-12-24: 状態: 裁定待ち、優先: 低 — 実測で、ずれが 151 秒以上なら新規が止まり、判定の開始が余分に遅れるのは約 2 分半以内 (発注が時計の跳びや休場の境と重なる例外でも 20 分ほど)。直すと、時計が後ろへ誤ったときに誤決済の経路ができるため、見送りを提案。設計 = docs/superpowers/specs/2026-12-24-future-fill-protection-design.md (C2)
