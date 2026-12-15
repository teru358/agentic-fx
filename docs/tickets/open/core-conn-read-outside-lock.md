---
id: core-conn-read-outside-lock
title: 発注の書込みが稀に database is locked で即座に失敗する
status: 設計待ち
priority: 高
kind: 不具合
opened: 2026-12-15
closed: null
related: [e2e-phase1-reflection-not-generated, rd-b10-history-auto-sync]
---
# [core-conn-read-outside-lock] 発注の書込みが稀に database is locked で即座に失敗する

**状態**: 設計待ち / **優先**: 高 / **種別**: 不具合

## 現象

発注意図の判定結果を書くところで `database is locked` が 0 ms で出て、発注されずに終わる (`intent_execution_failed`、mission は running のまま)。busy_timeout 5 秒は効かない。`tests/test_e2e_phase1.py` の tick 1 で 1〜10% の頻度で出る。稼働環境の記録では発生 0 件

## 原因

`Scheduler` と executor が使う接続 (`conn_core`) を、tick の後のシグナル保守 (`service.py` の `on_signal_maintenance` の `scheduler.state_fn()` → `outage.state`) が `core_lock` を持たずに読む。executor の thread が暗黙の `BEGIN` を出してから `UPDATE` を打つまでの間にこの読取りが入ると、transaction は読取りとして始まる。その瞬間に別の接続 (週次の集計、履歴の取込など) が書込み中だと、SQLite は読取りから書込みへの昇格を待たずに `SQLITE_BUSY` を返す。

確かめたこと:
- 失敗した瞬間の記録で、3 つの thread (executor の UPDATE・保守の SELECT・週次の集計の書込み) の重なりを確認した
- 2 接続だけの再現: 別 thread の読取りが無ければ 0.5 秒待って成功、あれば 0 ms で失敗
- `test_e2e_phase1` の間に `conn_core` を `core_lock` の外で使う製品側の箇所は、この 1 か所だけ

## 処置案・裁定

案: 保守の判定を、既にある `outage.state_from(conn)` と保守専用の接続 (`conn_signal`) で読む。履歴の自動取得は既にこの形。固定の順で重ねる test と、`conn_core` を `core_lock` の外で使っていないことの test を足す。`conn_core` のほかの経路 (起動・停止・API) も全数を調べる。

## 修正内容

## 経緯

- 2026-12-15: 起票。
