---
id: live-kill-switch-unified-release
title: live の kill switch 解除を一確認の統合操作にする
status: 凍結
priority: 低
kind: 機能
opened: 2026-12-12
closed: null
related: [rd-b8-paper-dd-record-only]
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [live-kill-switch-unified-release] live の kill switch 解除を一確認の統合操作にする

**状態**: 凍結 / **優先**: 低 / **種別**: 機能

## 現象

正本 §6.3 は、live の kill switch 解除を、表示した状態との照合と HWM の切下げを含む一確認の操作と定めるが、今は世代指定の reset だけがある。着手条件は live の broker を作るとき。範囲と受入条件は経緯の項。

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: live でだけ要る。paper の kill switch は記録だけ
- 2026-12-30: 再開の条件 — 実際の broker へ発注する設計を始めるとき

## 経緯

- 2026-12-12: 起票。
- 2026-12-12: 状態: 設計待ち — 範囲: (a) §6.3 の一確認 (表示・照合の項目、切下げを伴うときの前提、直前の再検査、古い世代の拒否、解除予約なし) と §4.1 の引数なし afx ctl の kill switch の項目。世代指定 reset はそれまでの暫定。(b) 受入条件 6 項: 1. client は完全一致の確認、応答喪失・結果不明で再送しない、preview の取り直しの上限、DTO を信用しない入力として無害化 / 2. 統合解除の lock 順を定義し、逆順・自己待ちを防ぐ (待機の deadline・停止合図・例外時の解放を検証) / 3. 解除・切下げと commit-core・MTM の先行順を barrier で固定 / 4. 同時要求・使用済みの確認情報の再利用でも二重 cut・二重解除せず、実行直前の状態・会計条件の変化を拒否 / 5. COMMIT 前後の障害・応答喪失・会計確定後で state 変更前の停止を区別し、永続記録 (要求の監査 ID と確定結果) との照合で回復 / 6. 表示した世代・会計値と送る確認情報の結び付きを検証。偽の LATCH broker の試験は内部契約の検証に限り、実 broker での受入を別に要求する。(c) 残した会計部品 (apply_rebase・rebase_figures・RebaseOutcomeUnknown) の再判定。(d) 状態ファイルの作り直し (afx init・復旧の手順・古い退避の戻し) で世代が戻る・ラッチが消える問題: 既存 state の引継ぎは保つ、既存 event の世代を floor にする、DB・table が無い (0) と読取失敗を分ける、時計の巻戻しと消失が重なる fixture、状態ファイルが戻ったときの自動再開の扱い。(e) 同じ世代の kill_switch_latched の activity を 1 件にする: intent ごとの gate_rejected は残す、通知の sweep とは独立に完了を判定する。
- 2026-12-24: 優先: 低、題名: 凍結: live の kill switch 解除を一確認の統合操作にする — 凍結 (設計 2026-12-23-harness-operations-design.md): live 向け
- 2026-12-30: 凍結 (前の状態: 設計待ち)
