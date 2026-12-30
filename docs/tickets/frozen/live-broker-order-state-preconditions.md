---
id: live-broker-order-state-preconditions
title: 実発注へ進む前に、注文の照合と保護の順を直す
status: 凍結
priority: 高
kind: 不具合
opened: 2026-12-26
closed: null
related: [cross-cutting-invariant-review, live-kill-switch-unified-release]
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [live-broker-order-state-preconditions] 実発注へ進む前に、注文の照合と保護の順を直す

**状態**: 凍結 / **優先**: 高 / **種別**: 不具合

## 現象

横断の確認で、paper では起きないが、実際の broker をつなぐと建玉が保護されない・二重に決済される経路が 5 つ見つかった。実発注へ進む前に全部を直す。

## 原因

コードを読んで確かめた (2026-12-26)。paper の broker は取消・決済が必ず成功し、照合は「注文なし」を返すので、どれも起きない。

| # | 起きること | 場所 |
|---|---|---|
| 1 | 取消と約定が行き違い、broker が取消を断ると、約定の記録が無いまま PROTECTION_PENDING に残る。SL/TP も決済もされない | `Scheduler._expire_limit`、`Executor.cancel_order` |
| 2 | 決済を送った直後に落ちると、送った印はメモリだけなので、再起動の後にもう一度送る。照合が「注文なし」と答えたときも送り直す | `Executor.close_sent`、`Scheduler._send_close`・`_resolve_unknowns` |
| 3 | 発注が broker に届いた後、記録の前に落ちると、照合の「注文なし」で拒否扱いになり、broker 側の建玉だけが残りうる | `Scheduler._recover_stranded`・`_resolve_unknowns` |
| 4 | 照合と決済の再送が建玉の保護より前にあり、broker の応答を待つ間、全部の建玉の保護が止まる | `Scheduler._tick_body` |
| 5 | DD のラッチは新規の判断を断ったときだけ書かれる。DD の間に判断が無いと、戻った後にラッチなしで通る。正本 §6.3 は自動で解除しないと定める | `Executor._evaluate_and_execute_open` |
| 6 | 起動時の指値の取消しに broker が「約定済み」と答えると、建玉になる。通貨が `pairs` に無いと、その通貨の足は次の起動まで取られない | `core/close_only.py` の `_MAY_HOLD`、`Scheduler.cancel_close_only_limits` |

## 処置案・裁定

着手の条件: 実際の broker へ発注する設計を始めるとき。それまでは直さない (2026-12-26 利用者の了承)。

- 1〜3: 照合が「未約定・約定済み・決済済み・不明」を分けて答えることと、再送しても 1 回しか効かない識別子を、broker の契約にする。
- 4: broker への通信を排他の外へ出すか、保護を先にして応答に期限を付ける。`tick-quote-fetch-holds-core-lock` と合わせて見る。
- 6: 取消しの結果で建玉になった通貨を、その場で価格の取得と監視の対象に足す。
- 5: tick の DD の判定でラッチを書く。`live-kill-switch-unified-release` と一緒に決める。

## 修正内容

## 凍結

- 2026-12-30: 理由 — paper では起きず、実際の broker をつなぐときに初めて要る (2026-12-26 利用者の了承)
- 2026-12-30: 再開の条件 — 実際の broker へ発注する設計を始めるとき。着手の前に全部を直す

## 経緯

- 2026-12-26: 起票。
- 2026-12-27: 6 を追加。
- 2026-12-30: 凍結 (前の状態: 設計待ち)
