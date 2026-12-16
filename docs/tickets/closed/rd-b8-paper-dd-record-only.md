---
id: rd-b8-paper-dd-record-only
title: paper DD の記録専用化と解除整理
status: 是正済
priority: 高
kind: 保守
opened: 2026-12-05
closed: 2026-12-16
related: []
---
# [rd-b8-paper-dd-record-only] paper DD の記録専用化と解除整理

**状態**: 是正済 / **優先**: 高 / **種別**: 保守

## 現象

目的: paper の reset / rebase 操作を不要にし、live 用の解除を一入口にする。paper 記録専用化と live 用解除入口整理は別の投入単位にできる。

含む差分 ID と要点 (出典: 差分表):
- A01 (§6.2): paper は DD で拒否・指値停止・取消をせず、作動記録と通知、自動仮想 HWM cut を冪等に確定 (L)
- D01 (§6.2): paper の手動 reset/rebase・世代手入力・解除待ち案内を廃止。live 用の世代照合・HWM 会計は残す (M)
- C04 (§6.2・9.2): replay も記録専用へ統一 (M)
- C05 (§6.3): 将来 live 用の解除を一確認に統合し、未完印は起動時にラッチ側へ自動収束 (L)
- C02 (§4.1・4.2): 引数なし afx ctl から状態に応じた一入口を示す (M)
- D07 (§13.2): 非 daemon shell の候補承認・保護回復の重複経路を削除 (M)

前提の束: なし (C03 の DD 分離は本束の後)

危険: 会計・資金保護・回復印に触れる。単独で入れる。DD 以外の拒否と state・会計異常時の停止は残す。規模 2L+4M・約20 file。

正本の節: §6.2、§6.3、§4.1、§4.2、§13.2 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

優先 (第1期): 束の定義と順序は差分整理の「一緒に入れる束」「推奨の順序」による。

吸収したチケット (3 件、各 id と現象の要点):
- ctl-guard-recovery-entry (保護の回復を afx ctl の 1 か所から番号で選べるようにする): kill switch の解除・HWM の付け直し・データ再開は、通知を読んだ運用者が `afx ctl --as approver killswit…
- killswitch-generation-floor-on-state-recreate (state を作り直したときの kill switch 世代の再利用を防ぐ): init と wizard が既存の state を引き継ぐ契約は保ったまま、state file が無く新しく作るときだけ、既存の ops_even…
- killswitch-latched-activity-repeats (同一 kill switch 世代で繰り返される latch activity を一件にする): open intent を同じ latched 世代で評価するたびに kill_switch_latched の activity が記録される。St…

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-16: 含む差分 6 件 (A01・D01・C02・C04・C05 の今の分・D07) を入れ終えた。C02: 引数なしの `afx ctl` が、対応が要る項目 (価格データの再開・候補の承認待ち) を番号つきで、ほかの確認と確認できない欄を分けて出す。番号の操作だけが approver の別 client を使い、送る直前に状態を照合する。C04: backtest の再生は DD で止めず作動回数 dd_trips と再生の規則の版 replay_rules=2 を結果に残し、口座の記録が確定できない再生は失敗にする。違う版で評価した依頼は承認のときに通常は失効、再評価は保留。codex・/code-review high・codex の確認 2 回、影響する test で確認し、本番で一覧の表示と status を確かめた。live の統合解除は live-kill-switch-unified-release、作動地点の表示は rd-b4-holdout-removal-full-period-floor に残す

## 経緯

- 2026-12-05: 起票。
- 2026-12-10: 状態: 実装中 — 前半 A01 の設計 C5 (2026-12-08 承認、検知は MTM で新 snapshot を保存した tick、replay は LATCH のまま) の資金保護の核を実装: paper は DD・ラッチで新規・約定を止めず、MTM の transaction 内で作動を台帳 paper_dd_trips に記録し HWM を付け直す。口座記録の故障状態 (起動直後は未検証で新規・約定を保留)、rollback 失敗で残った transaction の接続の commit を SQLite の authorizer で拒否、起動時に旧ラッチと marker を収束。codex 4 周・/code-review high・変異 143 件 (生存は同値のみ) で閉鎖。通知・表示・文書と D01/C05/C02/D07/C04 は残り
- 2026-12-10: 状態: 実装中 — 前半 A01 の通知と表示・文書を入れ、main に merge。通知: paper の作動を guard_state_changed で、口座記録の故障・回復・未確定の書込みの残存を service_health_changed で出す (再起動をまたぐ回復も通知)。表示: status と web は記録のみを旧ラッチより優先し、累積 cut が閾値の 3 倍を超えるか集計に非有限値があれば警告、資金推移の最大 DD は入出金を繰り越した高値で出す。codex 3 周・/code-review high・ローカル LLM 3 本 (test の穴 9 件を補完)・全束判定で閉鎖。残りは D01・C05・C02・D07・C04
- 2026-12-11: 状態: 実装中 — D01 完了。paper は server で kill switch の reset・reconcile を拒否し (409 invalid_state・detail record_only、状態・台帳は不変)、ctl は事前に status を読んで案内し送らない。shell・splash・status も記録のみの表記に揃えた。手動 rebase は入口 (client・cli・route 2 本・OpsService wrapper・配管・PaperBroker 限定の適格性判定・表示) を撤去し、旧 route の監査は退役 route 表で旧 code に解決する。HWM 会計の部品 (apply_rebase 等) と手動台帳は残した。daily help の kill switch 行は外し、保護の回復行は data resume が残るので D02 で外す。吸収 3 チケットの帰属: ctl-guard-recovery-entry は C02 (「rebase と reset の別要求・別確認」は C05 の統合確認に置き換え済み、データ再開の分は D02 で消える)、killswitch-generation-floor-on-state-recreate は C05 (世代 floor に加え稼働中の state 消失の検出を独立の受入条件にする)、killswitch-latched-activity-repeats は C05 (replay 互換は C04、旧チケットの fixture = ラッチ → 拒否の反復 → 解除 → 再ラッチ の結果互換を完了条件にし、paper で再発しないことだけでは閉じない)。C05 の受入条件: (1) client は完全一致の確認・応答喪失や結果不明で再送しない・preview の取り直しの上限・DTO を信用しない入力として無害化、(2) 統合解除の lock 順を定義し逆順・自己待ちを防ぐ (待機の deadline・停止合図・例外時の解放を検証)、(3) 解除・切下げと commit-core・MTM の先行順を barrier で固定する、(4) 同時要求・使用済みの確認情報の再利用でも二重 cut・二重解除せず、実行直前の状態・会計条件の変化を拒否する、(5) COMMIT 前後の障害・応答喪失・会計確定後で state 変更前の停止を区別し、永続記録 (要求の監査 ID と確定結果) との照合で回復する、(6) 表示した世代・会計値と送る確認情報の結び付きを検証する。加えて注入した偽の LATCH broker で受入を確かめ、C05 の着手が延びるときは残した会計部品 (apply_rebase・paper_equity 等) を見直す。残りは C05・C02・D07・C04。
- 2026-12-12: 状態: 実装中 — C05 を分割し (利用者の裁定)、今の分を実装。(1) 稼働中に状態ファイルが無い・読めないことを tick の先頭で観測し、読めない間は新規発注・指値約定・判断の起動・signal の消費を止める (建玉の保護・決済・取消は続ける)。status は kill switch 欄だけ理由つきの不明にし、通知は故障と回復で 1 回ずつ。(2) 解除途中の印は起動時に機械がラッチ側で確定し、人の killswitch reconcile (ctl・shell・route) を撤去。(3) 復旧の手順を docs/operations/bot-and-killswitch.md §7 に置く (paper 限定、daemon を止めない)。(4) paper_equity を製品コードから削除。統合解除 (§6.3 の一確認)・受入条件 6 項・世代 floor は live-kill-switch-unified-release へ移した。吸収 3 件の行き先: ctl-guard-recovery-entry は状態に応じた一入口が C02、データ再開の分が D02、kill switch の一確認が live の票。killswitch-generation-floor-on-state-recreate は稼働中の消失の検出が本件、作り直しで世代が戻る問題が live の票。killswitch-latched-activity-repeats は replay の fixture と結果互換 (BacktestResult の canonical byte) が C04、同じ世代の activity を 1 件にする分が live の票。残りは C02・D07・C04。
- 2026-12-12: 状態: 実装中 — D07 完了。対話 shell から承認・却下・再試行・保護の回復 (killswitch reset・data resume)・stop を外し、shell の主体は status.read・operate・improve.run の 3 scope だけにした。対話起動の割込みは全起動で停止要求にし、ウィザードは手動起動でも操作 API を有効にして常駐の選択を setup.json の daemon に残す。起動画面の最後の行は listener の後に出す。残りは C02・C04。 承認・再試行・却下が止まった理由 (固定語) を `afx ctl` が原因と次の操作つきで出す。
- 2026-12-16: 状態: 実装中 — C04 を利用者の裁定 (2026-12-15) で B6 を待たずに入れる。B6 (C18〜C20) には再生の規則の識別が無く、待っても準備が進まないため。backtest の再生を paper と同じ記録のみに替え、結果に replay_rules=2 と dd_trips を残す。規則が違う結果を止めるのは候補の承認のときだけ (通常の依頼は失効、再評価は保留) で、配備中の再評価は求めない。比較画面は規則の違いを注記する。実測は 28 通りで床の合否の変化 1 件 (未配備の候補、頻度の床)、配備中の 6 本は変化なし。残り: §9.2 の作動地点を成績と並べる表示は、審査用の期間の情報が改善側に渡るので holdout の廃止 (rd-b4) の後に回す。設計は docs/superpowers/specs/2026-12-15-replay-dd-record-only-design.md
- 2026-12-16: 是正内容 — 含む差分 6 件 (A01・D01・C02・C04・C05 の今の分・D07) を入れ終えた。C02: 引数なしの `afx ctl` が、対応が要る項目 (価格データの再開・候補の承認待ち) を番号つきで、ほかの確認と確認できない欄を分けて出す。番号の操作だけが approver の別 client を使い、送る直前に状態を照合する。C04: backtest の再生は DD で止めず作動回数 dd_trips と再生の規則の版 replay_rules=2 を結果に残し、口座の記録が確定できない再生は失敗にする。違う版で評価した依頼は承認のときに通常は失効、再評価は保留。codex・/code-review high・codex の確認 2 回、影響する test で確認し、本番で一覧の表示と status を確かめた。live の統合解除は live-kill-switch-unified-release、作動地点の表示は rd-b4-holdout-removal-full-period-floor に残す
