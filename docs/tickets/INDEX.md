# チケット一覧

自動生成: `ticket.py index` (tickets skill)。手で編集しない。
未完了: 71 件。完了分は closed/。

## 実装中 (2)

### 機能 (1)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [harness-operations](open/harness-operations.md) | 高 | 2026-12-24 | ハーネスに運用の監理を代行させる (小さな MCP + 手順書) |

### 保守 (1)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [rd-b13-evidence-retention-backup](open/rd-b13-evidence-retention-backup.md) | 低 | 2026-12-05 | 証跡保持と backup |

## 実装待ち (2)

### 保守 (2)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [scheduler-bars-per-tick-memo](open/scheduler-bars-per-tick-memo.md) | 低 | 2026-09-06 | 凍結: 複数ペア化すると tick ごとの価格取得が注文数に比例して増える |
| [improve-gate-reopen-without-restart](open/improve-gate-reopen-without-restart.md) | 低 | 2026-12-28 | 凍結: 改善の隔離 gate が閉じると afx の再起動まで開かない |

## 裁定待ち (5)

### 不具合 (4)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [one-minute-bars-starved-when-pairs-exceed-budget](open/one-minute-bars-starved-when-pairs-exceed-budget.md) | 中 | 2026-12-28 | 1 分足の取得の合計が予算を超えると、片方の通貨が取れなくなる |
| [price-fetch-has-no-total-time-limit](open/price-fetch-has-no-total-time-limit.md) | 低 | 2026-12-28 | 価格の取得 1 回の全体の時間に上限が無い |
| [relock-duplicates-signal-on-same-bar](open/relock-duplicates-signal-on-same-bar.md) | 低 | 2026-12-28 | 戦略の再ロックの前後で、同じ足の signal が 2 行できる可能性 |
| [mt5-import-window-before-data-start](open/mt5-import-window-before-data-start.md) | 低 |  | 凍結: --from がデータ開始より前だと importer が停止する |

### 機能 (1)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [deployed-strategy-never-evaluated-notice](open/deployed-strategy-never-evaluated-notice.md) | 中 | 2026-12-28 | 配備したのに一度も判定できていない戦略を知らせる |

## 設計待ち (62)

### 不具合 (26)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [live-broker-order-state-preconditions](open/live-broker-order-state-preconditions.md) | 高 | 2026-12-26 | 凍結: 実発注へ進む前に、注文の照合と保護の順を直す |
| [improve-new-candidate-metric-reference-set-freeze](open/improve-new-candidate-metric-reference-set-freeze.md) | 中 | 2026-10-22 | 方向性指標の「新規候補」の参照集合を観測開始時点で凍結する |
| [reference-daily-session-completeness](open/reference-daily-session-completeness.md) | 中 | 2026-11-14 | 非24時間銘柄の1d参照を取引セッションに沿って確定する |
| [replay-econ-band-ignores-bar-width](open/replay-econ-band-ignores-bar-width.md) | 中 | 2026-12-16 | 5m・15m の再生で、回避帯にかかる足でも指値が約定する |
| [older-bars-never-backfilled-for-new-strategy](open/older-bars-never-backfilled-for-new-strategy.md) | 中 | 2026-12-28 | 新しい戦略に要る過去の足を取りに行かず、貯まるまで動かない |
| [pair-rules-vs-data-availability](open/pair-rules-vs-data-availability.md) | 低 | 2026-09-03 | 凍結: データの無い通貨ペアを agent に見せてしまう余地がある |
| [backtest-aggregates-partial-minute-bars](open/backtest-aggregates-partial-minute-bars.md) | 低 | 2026-10-01 | backtest と resample が欠けた 1m 足をある分だけ集約し、部分的な足を作る |
| [runner-trade-backend-error-wording-mismatch](open/runner-trade-backend-error-wording-mismatch.md) | 低 | 2026-10-02 | 凍結: runner.trade の backend の検証文言が受け付け方と食い違う |
| [seccomp-chmod-eperm-breaks-codex-rollout](open/seccomp-chmod-eperm-breaks-codex-rollout.md) | 低 | 2026-10-11 | 凍結: seccomp の chmod/fchmod EPERM で codex の rollout 書込みが失敗する |
| [first-start-check-times-out-on-model-download](open/first-start-check-times-out-on-model-download.md) | 低 | 2026-10-17 | 凍結: 初回起動の確認が埋め込みモデル取得中に timeout して失敗表示になる |
| [ops-probe-child-env-drops-xdg-config-home](open/ops-probe-child-env-drops-xdg-config-home.md) | 低 | 2026-10-24 | 凍結: afx ops の probe 子 process に XDG_CONFIG_HOME が渡らない |
| [news-cli-distinguish-permission-from-missing-db](open/news-cli-distinguish-permission-from-missing-db.md) | 低 | 2026-10-25 | 凍結: afx news が root 未解決・権限不足も「DB がありません」と出す |
| [improve-gpt6-models-fail-isolated-selftest](open/improve-gpt6-models-fail-isolated-selftest.md) | 低 | 2026-10-27 | 凍結: gpt-6 系モデルで improve 隔離の自己試験が通らない |
| [paper-starting-balance-cashflow-history](open/paper-starting-balance-cashflow-history.md) | 低 | 2026-11-15 | paper.starting_balance の変更が cashflow 履歴に残らない |
| [web-approval-detail-budget-review](open/web-approval-detail-budget-review.md) | 低 | 2026-11-18 | 凍結: 承認詳細で日本語の長い申告があると params の差分と申告が切られる |
| [backtest-avg-r-currency-mismatch](open/backtest-avg-r-currency-mismatch.md) | 低 | 2026-11-19 | backtest の avg_r が口座通貨の損益を quote 通貨のリスク額で割る |
| [afx-status-next-step-duplicated-on-schema-mismatch](open/afx-status-next-step-duplicated-on-schema-mismatch.md) | 低 | 2026-12-07 | 凍結: 設定の版が合わないとき afx status の次の操作が 2 か所に重なって出る |
| [init-migration-only-shows-step9-text](open/init-migration-only-shows-step9-text.md) | 低 | 2026-12-07 | 凍結: 移行だけの afx init で使わない段 9 の案内文が先に出る |
| [old-afx-unit-restarts-on-exit-78](open/old-afx-unit-restarts-on-exit-78.md) | 低 | 2026-12-07 | 凍結: 古い生成の afx unit は終了コード 78 でも再起動を繰り返す |
| [init-on-broken-state-leaves-setup-marker](open/init-on-broken-state-leaves-setup-marker.md) | 低 | 2026-12-12 | 凍結: 壊れた状態ファイルで afx init を打つと起動できなくなる |
| [tick-quote-fetch-holds-core-lock](open/tick-quote-fetch-holds-core-lock.md) | 低 | 2026-12-26 | 資金保護の処理が排他の中で価格の取得を待つ |
| [startup-error-shows-settings-line](open/startup-error-shows-settings-line.md) | 低 | 2026-12-27 | 控えが無いとき、起動できない設定 file の行の値が journal に出る |
| [worker-deadline-select-fd-limit](open/worker-deadline-select-fd-limit.md) | 低 | 2026-12-27 | worker への片付け期限の送信が、fd 番号 1024 以上で失敗する |
| [bridge-keeps-running-abandoned-requests](open/bridge-keeps-running-abandoned-requests.md) | 低 | 2026-12-28 | bridge が、切断された足の取得を最後まで続けて次を待たせる |
| [backtest-scheduler-log-leak](open/backtest-scheduler-log-leak.md) | 低 |  | 凍結: backtest の内部 scheduler の失敗がログに出る |
| [missions-finished-at-is-logical](open/missions-finished-at-is-logical.md) | 低 |  | 凍結: missions.finished_at が実際より早い時刻になる |

### 機能 (19)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [backtest-history-snapshot-reproducibility](open/backtest-history-snapshot-reproducibility.md) | 高 | 2026-11-14 | 履歴が変わった後も同じ入力で backtest を再現できるようにする |
| [backtest-dedup-cache](open/backtest-dedup-cache.md) | 中 | 2026-09-08 | 同一 (候補, config) の backtest 再実行で予算を消費しない (run6: 6 枠中 3 枠がビット… |
| [trade-decision-structured-reasons](open/trade-decision-structured-reasons.md) | 中 | 2026-12-26 | 取引判断の記録に否定条件・失敗の見込み・見送りの種類を足す |
| [opencode-v2-under-isolation](open/opencode-v2-under-isolation.md) | 中 | 2026-12-27 | opencode 2.x を改善の隔離の下で動かす |
| [strategy-overlap-and-buy-hold-comparison](open/strategy-overlap-and-buy-hold-comparison.md) | 中 | 2026-12-28 | 戦略の重なりと買い続けた場合との比較を承認と週次に出す |
| [indicator-reference-oracle-gate](open/indicator-reference-oracle-gate.md) | 低 | 2026-09-15 | 凍結: indicator の正しさを確かめる門が無い |
| [intent-evidence-timeframe-gate](open/intent-evidence-timeframe-gate.md) | 低 | 2026-09-27 | 凍結: 判断足と無関係な足を根拠にした OPEN を gate が弾かない |
| [trade-cron-hybrid-mode](open/trade-cron-hybrid-mode.md) | 低 | 2026-09-28 | 凍結: 取引判断の起動を建玉の有無で切り替える |
| [afx-init-reset-builtin](open/afx-init-reset-builtin.md) | 低 | 2026-10-12 | 凍結: afx init --reset (内蔵のリセット) を追加する |
| [wizard-stage4-menu-per-role](open/wizard-stage4-menu-per-role.md) | 低 | 2026-10-14 | 凍結: 段 4 の LLM 構成メニューを役割ごとの 2 問に揃える |
| [bridge-expose-margin-mode](open/bridge-expose-margin-mode.md) | 低 | 2026-10-16 | 凍結: bridge の /account に margin_mode (netting / hedging) を出す |
| [per-strategy-virtual-books](open/per-strategy-virtual-books.md) | 低 | 2026-10-16 | 凍結: 戦略ごとの実帳簿 (同一口座内の仮想分割、両建ては戦略間のみ) |
| [wizard-script-conventions-and-selection-ui](open/wizard-script-conventions-and-selection-ui.md) | 低 | 2026-10-16 | 凍結: ウィザード台本の表記規約と選択 UI (矢印選択・色) の整備 |
| [init-news-source-remove-on-revisit](open/init-news-source-remove-on-revisit.md) | 低 | 2026-10-25 | 凍結: afx init 段 3 の再入時に入力済みのニュース源を取り消せない |
| [cli-datetime-input-in-display-timezone](open/cli-datetime-input-in-display-timezone.md) | 低 | 2026-11-06 | 凍結: CLI の日時入力 (--from / --to) を表示 tz で解釈する |
| [web-decision-close-vs-hold-r-compare](open/web-decision-close-vs-hold-r-compare.md) | 低 | 2026-11-19 | 凍結: 判断による決済と SL/TP まで持った場合の R の比較を見せる |
| [web-price-chart-overlays](open/web-price-chart-overlays.md) | 低 | 2026-11-19 | 凍結: 価格チャートに指標・シグナル・建玉を重ねて見せる |
| [live-kill-switch-unified-release](open/live-kill-switch-unified-release.md) | 低 | 2026-12-12 | 凍結: live の kill switch 解除を一確認の統合操作にする |
| [plugin-naming-and-retention-policy](open/plugin-naming-and-retention-policy.md) | 低 | 2026-12-28 | 凍結: plugin の命名・由来の表示・保有上限の方針 |

### 保守 (17)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [rd-b12-auto-recovery-of-routine-failures](open/rd-b12-auto-recovery-of-routine-failures.md) | 高 | 2026-12-05 | 通常失敗の自動回復 (cgroup・承認・通信) |
| [rd-b4-holdout-removal-full-period-floor](open/rd-b4-holdout-removal-full-period-floor.md) | 中 | 2026-12-05 | holdout 廃止と全期間の床 |
| [rd-b5-improve-material-opening](open/rd-b5-improve-material-opening.md) | 中 | 2026-12-05 | 改善材料と探索の開放 |
| [rd-b6-v2-identity-weekly-judgment](open/rd-b6-v2-identity-weekly-judgment.md) | 中 | 2026-12-05 | V2 identity と週次判定 |
| [rd-x-real-spread](open/rd-x-real-spread.md) | 中 | 2026-12-05 | 実 spread の保持と risk gate / plugin への供給 |
| [rd-x-sandbox-false-reject](open/rd-x-sandbox-false-reject.md) | 中 | 2026-12-05 | 改善 sandbox 検査の誤拒否 |
| [rd-x-test-infra](open/rd-x-test-infra.md) | 中 | 2026-12-05 | テスト基盤 (flake・順序依存・資源漏れ) |
| [live-storage-source-mapping-scattered](open/live-storage-source-mapping-scattered.md) | 低 | 2026-09-28 | 凍結: 価格源からライブ保存名への写像が 8 箇所に散在する |
| [improve-admission-hashes-cli-every-mission](open/improve-admission-hashes-cli-every-mission.md) | 低 | 2026-10-11 | 凍結: 改善の受付が毎回 CLI の実行 file を hash する |
| [time-repair-generalize-beyond-known-fingerprint](open/time-repair-generalize-beyond-known-fingerprint.md) | 低 | 2026-11-03 | 凍結: repair と cache 誤り行検出を他の利用者の履歴へ一般化する |
| [history-audit-work-root-guarded-misreported](open/history-audit-work-root-guarded-misreported.md) | 低 | 2026-11-15 | 凍結: 非配備版の監査で work_root を隔離の保護領域に置くと理由が worker_failed になる |
| [code-reuse-and-symbol-search](open/code-reuse-and-symbol-search.md) | 低 | 2026-11-17 | 凍結: コードの重複防止と source 検索の軽量化の方式を決める |
| [rd-b11-notice-and-current-state](open/rd-b11-notice-and-current-state.md) | 低 | 2026-12-05 | 通知と現在状態の表示 |
| [rd-x-decision-watermark](open/rd-x-decision-watermark.md) | 低 | 2026-12-05 | 凍結: 判断水位駆動の signal producer |
| [rd-x-maintenance-refactor](open/rd-x-maintenance-refactor.md) | 低 | 2026-12-05 | 凍結: 保守リファクタ (重複実装・ハードコードの整理) |
| [codex-model-list-reaches-github](open/codex-model-list-reaches-github.md) | 低 | 2026-12-27 | 隔離の外で起こす codex が github.com へ接続しようとする |
| [opencode-node-modules-copytree](open/opencode-node-modules-copytree.md) | 低 |  | 凍結: mission ごとに node_modules を丸ごと複製する |

