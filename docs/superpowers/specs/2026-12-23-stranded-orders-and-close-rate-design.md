# 途中で落ちた注文と、換算できない決済の損益 — 設計 (2026-12-23)

チケット: `submitted-order-left-unprotected`、`close-without-rate-drops-pnl-from-equity`。本番の DB には、どちらに当たる注文も今は無い (読取専用で確認)。

## 1. 途中の状態に残る注文
### 今の状態
- 発注は SUBMITTING → SUBMITTED → (成行: PROTECTION_PENDING → OPEN / 指値: PENDING_FILL) を 3 回の commit で進める (`executor._evaluate_and_execute_open`)。取消は CANCELLING → CANCELLED の 2 回 (`cancel_order`、期限切れの `_expire_limit`)。
- 間で落ちるか書込みに失敗すると、SUBMITTING・SUBMITTED・CANCELLING に残る。回収は PROTECTION_PENDING・UNKNOWN 系・CLOSING だけ。残った注文は建玉数と総リスクを占め続け、誰も直さない。

### 直すこと
1. **paper の発注の結果は 1 回で確定する。** broker の応答の後、SUBMITTING を起点に、SUBMITTED (broker の id 込み) → PROTECTION_PENDING → OPEN (指値は SUBMITTED → PENDING_FILL) を 1 つの transaction にする。既存の `transition_with_record` を使い、observer は今までどおり commit の後に遷移の順で呼ばれる。intent の記録の commit は含めない。
2. **tick の始めに、途中に残った注文を結果不明へ移す。** 発注と取消は core_lock の中で終わるので、tick が見る SUBMITTING・SUBMITTED・CANCELLING は必ず置き去りである。SUBMITTING・SUBMITTED → SUBMIT_UNKNOWN、CANCELLING → CANCEL_UNKNOWN。後は既存の照合が進める (paper は「注文なし」と答えるので REJECTED・CANCELLED になる)。
   - SUBMITTED → SUBMIT_UNKNOWN を許す遷移に足す。
   - 移したときに activity を 1 件書く。1 件の失敗で、他の注文の回収と建玉の保護を止めない。
- 置き去りの成行を、後から約定したことにはしない。約定の記録 (価格・時刻) が無く、paper の broker には建玉が無い。

## 2. 換算できない決済の損益
### 今の状態
換算レートも最後の健全レートも無いと (起動の直後など)、`realized_pnl` が NULL のまま CLOSED になる (`_finish_close`、`_retry_close`)。残高は NULL を除いて足すので、損益が equity・DD・日次損失に出ない。後で直す処理は無い (文言は「次回同期で解消」と書いている)。口座通貨と決済通貨が同じ銘柄 (今の USDJPY) では起きない。

### 直すこと
損益を未確定のまま残さない。そのために、使えるレートが必ず 1 つある状態にする。
1. 発注のとき、検査に使った決済通貨 → 口座通貨のレートを注文に保存する (`orders.entry_quote_rate`、列を 1 つ足す)。レートが無ければ発注は今も拒否されるので、必ず値がある。
2. 決済の換算は、今のレート → 最後の健全レート → **注文に保存したレート**の順に使う。後の 2 つは今と同じく degraded として記録し、どれを使ったかを activity に書く。
3. `_finish_close` と `_retry_close` にある同じ損益の計算を 1 つの関数に寄せる。

- ずれるのは損益の換算だけで、元本ではない。誤差は「決済通貨建ての粗損益 × レートの差」。手数料は口座通貨建てなので、損益が 0 に近い取引では勝ち負けが変わることもある。今の「最後の健全レート」も古さの上限は無く、同じ性質の割り切りである。
- 保存する前の古い注文で、どのレートも無いときだけ、今までどおり NULL になる (本番に該当は無い。口座通貨と同じ銘柄では起きない)。
- 後から確定する処理・口座の停止・日初の基準の補正・集計や通知の「未確定」の扱いは要らない。

### 選ばなかった案
未確定のまま残し、換算が戻ったら確定する案。戻るまで口座の値を信用できないので新規を止め、予約の再検査・日初の基準・DD の欠け・改善の集計・振り返り・通知のそれぞれに「未確定」の扱いが要る。得られる正確さ (数 % の換算のずれ) に見合わない。

## 3. 確かめること
- 発注の各 commit の前後で落とす (成行・指値): 再起動後の tick で、OPEN / PENDING_FILL か REJECTED のどちらかになり、枠が空く。途中の状態に残らない。
- 取消・期限切れの途中で落とす: 回収すると CANCELLED になる。正常に終わった期限切れは今までどおり EXPIRED。
- 結果不明の間は新規を止め、解決したら同じ tick か次の tick で戻る。
- 決済通貨が口座通貨でない銘柄で、起動直後に換算できないまま決済: 損益は保存したレートで入り、残高・equity・日次損失に出る。今のレート・最後の健全レートがあればそちらを使う。
- CLOSING の再試行・snapshot 経由の決済でも同じ。
- 古い DB を開くと列が足され、既存の行は変わらない。
- backtest: 既存の列・損益・equity 曲線・指標は一致し、golden の差は新しい列だけ。

## 変更履歴
| 日付 | 版 | 変更 | 理由 |
|---|---|---|---|
| 2026-12-23 | C1 | 初版 (設計レビュー 2 周、利用者が承認) | 途中で落ちた注文が残り、換算できない決済の損益が口座に出なかった |
