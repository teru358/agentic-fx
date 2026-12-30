---
id: improve-gate-reopen-without-restart
title: 改善の隔離 gate が閉じると afx の再起動まで開かない
status: 凍結
priority: 低
kind: 保守
opened: 2026-12-28
closed: null
related: [rd-b12-auto-recovery-of-routine-failures]
frozen: 2026-12-30
frozen_from: 実装待ち
---
# [improve-gate-reopen-without-restart] 改善の隔離 gate が閉じると afx の再起動まで開かない

**状態**: 凍結 / **優先**: 低 / **種別**: 保守

## 現象

改善の worker の後始末に失敗すると gate が閉じ、afx を再起動するまで改善・canary・自己試験がすべて断られる。取引判断と建玉の保護は続く。残っている log (2026-08-01 以降) で閉じた記録は 0 件

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 実績が 0 件で、隔離の境界に gate を開く経路を足すのに見合わない (2026-12-28 利用者が了承)
- 2026-12-30: 再開の条件 — 本番で 1 度でも gate が閉じたとき。設計 2026-12-28-improve-gate-recovery-design.md の版 2 から、閉鎖確認で始める

## 経緯

- 2026-12-28: 起票。
- 2026-12-28: 状態: 実装待ち — 凍結 (2026-12-28 利用者が了承): 実績 0 件で、隔離の境界に gate を開く経路を足すのに見合わない。着手の条件: 本番で 1 度でも閉じたとき。設計は 2026-12-28-improve-gate-recovery-design.md 版 2 (着手時に閉鎖確認から)。rd-b12 の C14 を分けた
- 2026-12-30: 凍結 (前の状態: 実装待ち)
