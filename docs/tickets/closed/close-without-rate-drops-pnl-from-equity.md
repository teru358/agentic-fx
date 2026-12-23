---
id: close-without-rate-drops-pnl-from-equity
title: 換算レートが無い決済の損益が equity から漏れる
status: 是正済
priority: 中
kind: 不具合
opened: 2026-12-16
closed: 2026-12-23
related: [rd-b9-data-outage-protection-replay]
---
# [close-without-rate-drops-pnl-from-equity] 換算レートが無い決済の損益が equity から漏れる

**状態**: 是正済 / **優先**: 中 / **種別**: 不具合

## 現象

決済のとき換算レートも最後の健全レートも無いと、realized_pnl が NULL のまま closed になる (`executor._finish_close`)。残高の集計は NULL を除き、建玉も時価評価から外れるので、その損益が equity と DD に出ない。口座通貨と決済通貨が同じ銘柄では起きない。換算が戻ったら確定し、それまで口座の値を信用しない扱いを、人手なしで戻る形で決める

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-23: 決済の換算を今のレート、最後の健全なレート、発注時に保存したレートの順に使い、損益の計算を 1 箇所にまとめた。12-23 に配備。設計は 2026-12-23-stranded-orders-and-close-rate-design.md

## 経緯

- 2026-12-16: 起票。
- 2026-12-23: 状態: 実装中 — 設計を利用者が承認。docs/superpowers/specs/2026-12-23-stranded-orders-and-close-rate-design.md
- 2026-12-23: 状態: 実装中 — 実装・レビュー・全体の判定が完了。残る赤は以前からの 2 件だけ (opencode の子プロセス回収、bridge 不達の初期化は単独で緑)。残り: 本番への配備
- 2026-12-23: 是正内容 — 決済の換算を今のレート、最後の健全なレート、発注時に保存したレートの順に使い、損益の計算を 1 箇所にまとめた。12-23 に配備。設計は 2026-12-23-stranded-orders-and-close-rate-design.md
