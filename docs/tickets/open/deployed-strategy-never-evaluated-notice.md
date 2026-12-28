---
id: deployed-strategy-never-evaluated-notice
title: 配備したのに一度も判定できていない戦略を知らせる
status: 裁定待ち
priority: 中
kind: 機能
opened: 2026-12-28
closed: null
related: [rd-b6-v2-identity-weekly-judgment, rd-b11-notice-and-current-state]
---
# [deployed-strategy-never-evaluated-notice] 配備したのに一度も判定できていない戦略を知らせる

**状態**: 裁定待ち / **優先**: 中 / **種別**: 機能

## 現象

配備した戦略が、足の不足などで一度も判定できていなくても、戦略名つきの知らせが無い。例: hurst_four_hour_followthrough は 2026-12-15 の配備から signal が 0 件。4 時間足が 200 本必要で、2026-12-28 時点で 191 本。故障ではないが、記録 (plugin_insufficient_closed_bars) を読まないと分からない。判定して signal が出なかった戦略と、判定できていない戦略の区別もつかない。

## 原因

## 処置案・裁定

案: まず表示だけを足す。戦略の一覧に、戦略と通貨ごとの「最後に判定した時刻」と「判定できない理由 (足が足りない・足が古い・参照系列が使えない・失敗・再起動待ち)」を出す。Discord の通知は、`older-bars-never-backfilled-for-new-strategy` を直した後も待つ戦略が残るなら足す。週次の「標本不足の長期化」の通知と重なるため

設計前の案。配備中の戦略ごとに、最後に判定できた時刻と、できない理由 (足の不足は必要数・現在数・そろう見込みの時期) を持つ。配備時に不足が分かれば承認の結果に添え、続くときは一度だけ知らせ、判定できたら閉じる。週次の「標本不足の長期化」の通知とは分け、二重に出さない。

## 修正内容

## 経緯

- 2026-12-28: 起票。
- 2026-12-28: 状態: 裁定待ち — 下調べを終え、案を書いた
