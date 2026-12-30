---
id: rd-b4-holdout-removal-full-period-floor
title: holdout の廃止と評価区間の記録
status: 凍結
priority: 低
kind: 保守
opened: 2026-12-05
closed: null
related: [rd-b6-v2-identity-weekly-judgment]
frozen: 2026-12-30
frozen_from: 実装待ち
---
# [rd-b4-holdout-removal-full-period-floor] holdout の廃止と評価区間の記録

**状態**: 凍結 / **優先**: 低 / **種別**: 保守

## 現象

目的: 手動履歴整備と封印管理を減らし、評価区間を比較できるようにする。旧評価は保存する。

含む差分 ID と要点 (出典: 差分表):
- D03 (§9.1): 移動 holdout・封印・holdout gate・再走査指定を廃止。旧 holdout 記録の読取と履歴修復証跡は残す (L)。2026-12-14: rd-b10 の C09 (古い穴を `expired` にしない) をここへ移した。`expired` の基準が holdout の境界そのものなので、境界を消す D03 と一緒に行う
- C15 (§9.2): 総取引数30件から pair ごと30件へ。zero-trade 除外・PF 欠値通過・平均R欠値通過を廃止し全期間の DD・頻度床を保存 (M)
- C16 (§9.2): 候補の必要窓・参照可用性・warm-up 後の実評価区間を保存。基準線は共通区間で比較 (L)
- C17 (§9.2): 経済指標回避帯の backtest 適用を運用者が選び評価 identity へ保存 (M、段階導入可)

前提の束: B3、B6 の C18 (C17 は段階導入可)

危険: 承認・評価証跡の整合に触れる。旧評価は保存する。規模 2L+2M・約15 file。

正本の節: §9.1、§9.2 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

優先 (第2期): 束の定義と順序は差分整理の「一緒に入れる束」「推奨の順序」による。

吸収したチケット (2 件、各 id と現象の要点):
- gate-admission-helper (gate 検査が 3 経路で重複し drift する): (2026-09-06、設計): submit/bless/improve の 3 経路が gate チェックリストを各自再導出し drift (ma…
- human-corridor-gate-rows-null-outcome: (中、2026-09-12 opus 調査、codex 設計 r1 I2 の副産物) 人間回廊 (`submit_candidate` / `bles…

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 標本を通貨ごとに求める変更だけ入れ、holdout は残すと決めた (2026-12-30 利用者が了承)
- 2026-12-30: 再開の条件 — 隠した期間のせいで履歴の保守に手作業が続く、または holdout の結果が合否に効いていないと分かったとき

## 経緯

- 2026-12-05: 起票。
- 2026-12-14: rd-b10 から C09 (古い穴を `expired` にしない) を移した。理由: `expired` は「holdout の始まりより前になった」という意味しか持たず、境界を残したまま `expired` だけやめると、書込みを禁じた範囲の穴が open のまま残って同期が毎回「穴あり」で終わる。D03 で境界を消すときに一緒に扱う (設計 `docs/superpowers/specs/2026-12-14-online-history-maintenance-design.md` §2)。
- 2026-12-16: 状態: 設計待ち — rd-b8 の C04 から、§9.2 の「DD の作動地点を成績と並べて表示する」を移した。審査用の期間の作動地点を出すと、その期間の情報が改善側に渡るため、holdout の廃止と一緒に入れる。作動地点は backtest の snapshot (source=auto_dd_cut) から取れるが、いまは保存していない
- 2026-12-30: 状態: 実装待ち、優先: 低、題名: 凍結: holdout の廃止と評価区間の記録 — 標本を通貨ごとに 30 件求める変更だけ入れ、残りを凍結した (利用者が了承。設計は 2026-12-30-per-pair-floor-design.md)。残り: holdout・封印・`--rescan-holdout`・`expired` の廃止、DD の作動地点の表示、実評価区間の記録と共通区間での比較、経済指標の回避帯の backtest への適用。再開の条件: 隠した期間のせいで履歴の保守に手作業が続く、または holdout の結果が合否に効いていないと分かる
- 2026-12-30: 凍結 (前の状態: 実装待ち)
