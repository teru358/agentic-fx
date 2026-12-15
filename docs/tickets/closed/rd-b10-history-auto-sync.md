---
id: rd-b10-history-auto-sync
title: 履歴の自動同期とオンライン保守
status: 是正済
priority: 高
kind: 保守
opened: 2026-12-05
closed: 2026-12-15
related: [rd-b4-holdout-removal-full-period-floor, rd-b9-data-outage-protection-replay, live-confirmed-bars-into-history]
---
# [rd-b10-history-auto-sync] 履歴の自動同期とオンライン保守

**状態**: 是正済 / **優先**: 高 / **種別**: 保守

## 現象

目的: 履歴同期や修復のための停止・手動取得を減らす。

含む差分 ID と要点 (出典: 差分表):
- A03 (§7.4): 主 pair・参照系列を同じ有界な daemon 履歴同期へ。auto_enabled を実制御にし、保護回復取得は通常同期停止から独立 (L)
- C09 (§7.4): holdout 外の古い穴を expired にして自動修復対象から外す扱いを変更。未完 queue 保持、部分取得を完了扱いにしない (M)。2026-12-14: `expired` の廃止は rd-b4 (holdout の廃止) へ移した。後半の「部分取得・上限外を完了扱いにしない」は今の同期が満たしている
- C10 (§7.4): 同期・import・衝突解決・時刻修復を daemon と共通の排他へ。サービス停止要件を置換 (L)。2026-12-14: 同期・mt5 import・衝突解決は止めずに行える。時刻修復 (`repair-time --apply`) は停止必須のまま残す。あわせて指定した日を照合する `afx history sync --day` を足した

前提の束: B4、B9

危険: DB 排他・履歴世代・保護処理との競合に触れる。規模 2L+1M・約12 file。

正本の節: §7.4 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

優先 (第3期): 束の定義と順序は差分整理の「一緒に入れる束」「推奨の順序」による。

吸収したチケット (6 件、各 id と現象の要点):
- backtest-dedup-cache: (中、[mission-abort-on-tool-budget] から分離 2026-09-08) 同一 (候補, config) の backte…
- backtest-history-snapshot-reproducibility (履歴が変わった後も同じ入力で backtest を再現できるようにする): 評価区間の設計は run の端点と許可参照集合を固定し、1 回の gate 内の候補・guard・基準線を同じ read snapshot で読むが、…
- history-audit-work-root-guarded-misreported (非配備版の監査で work_root を隔離の保護領域に置くと理由が worker_failed になる): audit_non_deployed_version の work_root を data/ など改善隔離の保護領域 (data/・config/・l…
- live-storage-source-mapping-scattered: 起票 2026-09-28 (中、整理): primary → ライブ保存名 (`mt5` → `mt5-live`) の写像が 8 箇所に散在 (s…
- mt5-import-window-before-data-start (--from がデータ開始より前だと importer が停止する): `--from` がデータ開始より前だと bridge が最古バー 1 本を要求窓外で返し importer が fail-closed で停止 (`…
- time-repair-generalize-beyond-known-fingerprint (repair と cache 誤り行検出を他の利用者の履歴へ一般化する): v1 の repair と cache の誤り行検出はこの DB の既知 fingerprint と定数の鍵集合に限る。他の利用者の +3 固定履歴は…

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-15: 取引 pair は取り込み済みの足から、参照銘柄は bridge から自動で履歴に足す。手動の同期・MT5 の取込・食い違いの解決は afx を止めずに行える (時刻修復の適用は停止必須のまま)。指定日の照合 --day を追加。2026-12-15 に配備し、開場中の実機で確認。古い穴の expired の廃止は rd-b4 へ移し、短縮取引の翌日の照合は history-sync-tail-short-session に分けた

## 経緯

- 2026-12-05: 起票。
- 2026-12-12: 状態: 実装中、優先: 高 — 2026-12-12: 段 1 (取引 pair) を実装。bridge から取り直す案は採らず、取り込み済みの 1 分足を評価用の足に束ね、上位足と一致した区間だけを履歴に足す (docs/superpowers/specs/2026-12-12-promote-live-bars-to-history-design.md)。審査は手元の最新の確定足を評価時点とし、遅れは 14 日まで認める。取引用の足の保存は example で 90 日。残り: 参照銘柄の自動化、C09 (古い穴の扱い)、C10 (停止なしの同期・取込・修復)。
- 2026-12-13: 状態: 実装中 — 段 2 (参照銘柄の自動取得) の設計を承認。`docs/superpowers/specs/2026-12-13-reference-history-auto-fetch-design.md`。11-14 の裁定「計測を通ってから・超過で永続停止」は取り下げ
- 2026-12-13: 状態: 実装中 — 段 2 (参照銘柄の自動取得) を実装。レビューは設計 3 回・実装 4 回で閉鎖。実機の確認 (開場後の追いつき、bridge の占有) が残る。残りは C09 (古い穴の扱い) と C10 (停止なしの同期・取込・修復)
- 2026-12-14: 状態: 実装中 — 段 2 の開場後の確認を終えた。見つけた不具合 (応答の最後の足が途中の値) は mt5-response-tail-partial-bar で是正・配備済み。残りは C09 (古い穴の扱い) と C10 (停止なしの同期・取込・修復)
- 2026-12-14: 状態: 実装中 — C10 を実装 (設計 `docs/superpowers/specs/2026-12-14-online-history-maintenance-design.md`)。同期・mt5 import・衝突解決は afx が動いたまま実行でき、取得は `history-fetch.lock`、置換は `deploy_guard` を排他で取る。時刻修復は停止必須のまま (一度きりの大きな書換えで、止めずに行う形にする費用に見合わない)。8 日以上前の食い違いを照合する `afx history sync --day <日> [--symbol <銘柄>]` を足した。C09 は holdout の廃止と一緒に行うため rd-b4 へ移した (`expired` の基準が holdout の境界そのものだから)。実機の確認 (開場中の `--until-done` と、cursor が止まった期間の再照合) が残る
- 2026-12-15: 状態: 実装中 — C10 を配備 (2026-12-15)。残りは実機の確認 (開場中の --until-done、cursor が止まった期間の --day での照合) と、吸収した 6 件の行き先
- 2026-12-15: 状態: 実装中 — 実機の確認 (2026-12-15、開場中・afx 稼働のまま): --until-done は 888 秒・178 要求・98 本追加、--day 2 日は 157 秒。既存の足の変化 0、毎分の取り込みと判断に遅れ無し。参照の 13 日分は照合が保留 (history-sync-tail-short-session)。残りは open の衝突 14 件の扱いと、吸収した 6 件の行き先
- 2026-12-15: 状態: 実装中 — open の衝突 14 件は途中の値の足と見て、既存値の維持で決着した (2026-12-15)。残りは吸収した 6 件の行き先
- 2026-12-15: 是正内容 — 取引 pair は取り込み済みの足から、参照銘柄は bridge から自動で履歴に足す。手動の同期・MT5 の取込・食い違いの解決は afx を止めずに行える (時刻修復の適用は停止必須のまま)。指定日の照合 --day を追加。2026-12-15 に配備し、開場中の実機で確認。古い穴の expired の廃止は rd-b4 へ移し、短縮取引の翌日の照合は history-sync-tail-short-session に分けた
