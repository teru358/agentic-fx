---
id: rd-b9-data-outage-protection-replay
title: データ停止・保護再生の統合
status: 是正済
priority: 高
kind: 保守
opened: 2026-12-05
closed: 2026-12-23
related: [rd-b8-paper-dd-record-only]
---
# [rd-b9-data-outage-protection-replay] データ停止・保護再生の統合

**状態**: 是正済 / **優先**: 高 / **種別**: 保守

## 現象

目的: 停止・後着・欠測から人を呼ばず復帰する。内部で三段階: (1) 永続水位と時刻順 (2) 後着・欠測・uncertain (3) 三状態と data resume 廃止。人待ちだけ先に消す順序は避ける。

含む差分 ID と要点 (出典: 差分表):
- A02 (§7.3): pair 別メモリの処理済み印から、注文別の永続共通適用水位へ (L)
- C07 (§7.3): 最新足中心の処理を、足・期限・決済の時刻順処理へ。期限足 open / 欠落時の後続 open と実価格時刻を保存 (L)
- C08 (§7.3): 接触検出を人待ちにせず後着接触を通常規則で処理。既処理との矛盾は uncertain として記録・通知 (L)
- C06 (§7.2): ready / 停止 / 起動観測待ちの三状態へ統合。restricted/degraded・flat 限定解除・健全 tick 数による人待ちを置換 (L)
- D02 (§7.2): data resume・ack・人による欠測受容・移行確認待ちを廃止 (M)
- C01 (§4.1): データ停止を導入未完に結び付けず、回復操作不要と表示 (M)
- C03 (§6.1): 指値約定前にも新規 open と共通の適用制約を再検査 (L、DD 分離は B8 後)

前提の束: C03 の DD 分離は B8 後

危険: 約定・決済・会計・水位に触れる。内部でも段階を分ける。規模 5L+2M・約23 file。

正本の節: §7.2、§7.3、§6.1、§4.1 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

優先 (第1期): 束の定義と順序は差分整理の「一緒に入れる束」「推奨の順序」による。

吸収したチケット (6 件、各 id と現象の要点):
- datafeed-no-tick-minutes-counted-as-gap (週明けの tick 無し時間を欠損と数え 15m 取得が約 1 日失敗): 週明け開場 (日曜 21:00 UTC) 直後に MT5 USDJPY の tick が薄く、1m 足の無い時間 (2026-11-01 は 21:0…
- db-healthcheck-continuous-session-freshness: 起票 2026-09-28 (中、`/code-review high` stalled r1): `service.py:1243` `db_hea…
- first-run-empty-1m-starts-degraded (初期化直後に 1m 足が空だと degraded から始まる (実機で確認)): 成功だが空の応答は即 degraded という規則のため、新規に初期化した直後の最初の取得で 1m 足が空だと停止の状態から始まる。実際の価格源では取…
- normal-protection-evaluates-latest-bar-only (通常の SL/TP・指値の判定が最新の 1m 足しか見ない): scheduler の通常保護 (`_process_limit_fills` / `_process_exits`) は、tick ごとに最新の確定…
- outage-leftover-transaction-partial-commit (停止判定の rollback 失敗で残った中途の書き込みが、次の足の保存で確定し得る): 停止判定が自分の transaction の rollback に失敗すると、中途の書き込み (state だけ・gap だけ等) が接続に残る。次の…
- outage-observe-closed-guard-unpinned: 起票 2026-09-29 (低、テスト強度): `OutageStateMachine.observe` の「閉場中は観測しない」early ret…

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-23: 第 1〜3 段と C03 (指値約定直前の資金制約の再検査) を 12-16〜12-23 に配備した。C03 の配備後に data: ready、取引判断の完了、建玉の保護の水位の前進を実機で確認。設計は 2026-12-16-order-protection-watermark・2026-12-23-late-bars-and-unattended-recovery・2026-12-23-limit-fill-recheck の各 design。配備中の戦略の再評価は運用手順で行う

## 経緯

- 2026-12-05: 起票。
- 2026-12-16: 状態: 実装中 — 第 1 段 (注文ごとの永続水位と時刻順、A02・C07) の設計を利用者が承認。設計は docs/superpowers/specs/2026-12-16-order-protection-watermark-design.md。日次決済の足が 3 分待っても無いときは実際の気配で決済する。残り: 第 2 段 (後着・欠測・uncertain、C08)、第 3 段 (三状態・data resume 廃止、C06・D02・C01)、C03
- 2026-12-23: 状態: 実装中 — 第 2 段 (後着・欠測・uncertain、C08) と第 3 段 (状態の統合・data resume 廃止、C06・D02・C01) を実装。設計は docs/superpowers/specs/2026-12-23-late-bars-and-unattended-recovery-design.md。残り: C03 (指値約定直前の Risk Gate の再検査) を単独で設計する
- 2026-12-23: 状態: 実装中 — C03 (指値約定直前の資金制約の再検査) を実装。設計は docs/superpowers/specs/2026-12-23-limit-fill-recheck-design.md。残り: 本番への配備
- 2026-12-23: 是正内容 — 第 1〜3 段と C03 (指値約定直前の資金制約の再検査) を 12-16〜12-23 に配備した。C03 の配備後に data: ready、取引判断の完了、建玉の保護の水位の前進を実機で確認。設計は 2026-12-16-order-protection-watermark・2026-12-23-late-bars-and-unattended-recovery・2026-12-23-limit-fill-recheck の各 design。配備中の戦略の再評価は運用手順で行う
