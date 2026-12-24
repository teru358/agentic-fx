---
id: position-filled-ahead-of-clock-unprotected
title: 時計が先へ誤っていた間に建てた建玉が、時計を直した後に守られない
status: 設計待ち
priority: 高
kind: 不具合
opened: 2026-12-24
closed: null
related: [account-snapshot-future-ts-treated-fresh]
---
# [position-filled-ahead-of-clock-unprotected] 時計が先へ誤っていた間に建てた建玉が、時計を直した後に守られない

**状態**: 設計待ち / **優先**: 高 / **種別**: 不具合

## 現象

時計が先へ誤っている間に約定すると、約定の時刻も未来で残る。時計を正しく戻すと、保護の判定を始める足がその未来の時刻になり、時計が追いつくまで SL / TP が判定されない (core/protection_reader.py の _held_times)。追いついた扱いになるので、知らせも出ない。以前からある。直す方向: 約定の時刻が今より先の建玉を見つけて知らせ、判定の開始を決め直す。約定の本当の時刻は記録から分からないので、どこから判定するかを先に決める

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-24: 起票。
