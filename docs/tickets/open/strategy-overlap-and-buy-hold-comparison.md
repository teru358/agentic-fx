---
id: strategy-overlap-and-buy-hold-comparison
title: 戦略の重なりと買い続けた場合との比較を承認と週次に出す
status: 実装中
priority: 中
kind: 機能
opened: 2026-12-28
closed: null
related: [rd-b6-v2-identity-weekly-judgment, rd-b5-improve-material-opening, per-strategy-virtual-books]
---
# [strategy-overlap-and-buy-hold-comparison] 戦略の重なりと買い続けた場合との比較を承認と週次に出す

**状態**: 実装中 / **優先**: 中 / **種別**: 機能

## 現象

別の戦略として配備したものが、実質は同じ賭けになっていても気づけない。2026-12-28 に配備中の 5 戦略の signal (USDJPY、旧版を含む全期間) を数えると、486 件中 479 件が long。volume_close_pressure の 161 件中 95 件は前後 4 時間以内に close_pressure_followthrough の signal があり、94 件が同方向。両方に採点がある 18 日の日次 pips の相関は 0.74 (標本が少なく目安)。US500 系の 2 戦略も互いに重なる。銘柄どうしの相関分析と元の版との比較はあるが、戦略どうしの重なりと、同じ時間帯に買っただけの成績との比較は見当たらない。相場全体の上げに乗っただけの成績を強みと見誤るおそれがある。

## 原因

## 処置案・裁定

設計前の案。(1) 承認カードと週次に、配備済み戦略との signal の重なり (同じ時間帯・同方向の割合)、売買方向の偏り、日次損益の相関 (標本数つき、少なければ出さない) を示す。(2) 同じ時間帯に同じ向きで持っただけの成績を並べ、相場全体の動き (β) で説明できる分を分ける。どちらも表示だけで、合否の関門や自動停止にはしない。数え方は配備世代に依るので rd-b6-v2-identity-weekly-judgment と一緒に設計する。

## 修正内容

## 経緯

- 2026-12-28: 起票。
- 2026-12-29: 状態: 実装中 — 上乗せと向きの検査の設計 (2026-12-29-strategy-gate-excess-design.md C3) を利用者が了承。上乗せが 0 以下は不合格に変える。戦略どうしの重なりの表示は残る
