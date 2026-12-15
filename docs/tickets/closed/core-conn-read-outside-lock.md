---
id: core-conn-read-outside-lock
title: 発注の書込みが稀に database is locked で即座に失敗する
status: 是正済
priority: 高
kind: 不具合
opened: 2026-12-15
closed: 2026-12-15
related: [e2e-phase1-reflection-not-generated, rd-b10-history-auto-sync]
---
# [core-conn-read-outside-lock] 発注の書込みが稀に database is locked で即座に失敗する

**状態**: 是正済 / **優先**: 高 / **種別**: 不具合

## 現象

発注意図の判定結果を書くところで `database is locked` が 0 ms で出て、発注されずに終わる (`intent_execution_failed`、mission は running のまま)。busy_timeout 5 秒は効かない。`tests/test_e2e_phase1.py` の tick 1 で 1〜10% の頻度で出る。稼働環境の記録では発生 0 件

## 原因

`Scheduler` と executor が使う接続 (`conn_core`) を、tick の後のシグナル保守 (`service.py` の `on_signal_maintenance` の `scheduler.state_fn()` → `outage.state`) が `core_lock` を持たずに読む。executor の thread が暗黙の `BEGIN` を出してから `UPDATE` を打つまでの間にこの読取りが入ると、transaction は読取りとして始まる。その瞬間に別の接続 (週次の集計、履歴の取込など) が書込み中だと、SQLite は読取りから書込みへの昇格を待たずに `SQLITE_BUSY` を返す。

確かめたこと:
- 失敗した瞬間の記録で、3 つの thread (executor の UPDATE・保守の SELECT・週次の集計の書込み) の重なりを確認した
- 2 接続だけの再現: 別 thread の読取りが無ければ 0.5 秒待って成功、あれば 0 ms で失敗
- 全数調査 (静的 + 実行して記録) で、lock の外の読取りは 3 か所: ①シグナル保守の状態判定 (`on_signal_maintenance`)、②判断の前の健全性確認 (`db_healthcheck`)、③シグナル起動の発注前の確認 (`TradeLoop._run_signal_mission`)。②③は判断の thread で動き、tick の書込み (SL / TP の決済を含む) と重なりうる。`PriceProvider` の気配・換算レートは DB 接続に触れない

## 処置案・裁定

案: 保守の判定を、既にある `outage.state_from(conn)` と保守専用の接続 (`conn_signal`) で読む。履歴の自動取得は既にこの形。固定の順で重ねる test と、`conn_core` を `core_lock` の外で使っていないことの test を足す。`conn_core` のほかの経路 (起動・停止・API) も全数を調べる。

## 修正内容

- ① `Scheduler.unlocked_state_fn` を置き、保守専用の接続で `outage.state_from` を読む。止める条件 (データ状態 + 状態ファイル) は lock の中の判定と同じ
- ② 読取専用の接続 (`conn_supervisor`) で読む
- ③ `core_lock` を短く取って読む
- 見張り (`tests/core_conn_guard.py`) を 2 本の通しの test に掛け、lock の外で `conn_core` を使ったら赤にする。割り込んでも書込みが待って成功することを固定の順の test で確かめる
- 2026-12-15: lock の外の読取り 3 か所を、保守専用・読取専用の接続か短い core_lock で読む形に直した。通しの test は 120 回で失敗 0 (修正前 1〜10%)。2026-12-15 に配備し、再起動後の取引判断の完了を確認

## 経緯

- 2026-12-15: 起票。
- 2026-12-15: 状態: 実装中 — 利用者が案を承認 (直してから配備)
- 2026-12-15: 是正内容 — lock の外の読取り 3 か所を、保守専用・読取専用の接続か短い core_lock で読む形に直した。通しの test は 120 回で失敗 0 (修正前 1〜10%)。2026-12-15 に配備し、再起動後の取引判断の完了を確認
