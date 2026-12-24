# チケット一覧

自動生成: `ticket.py index` (tickets skill)。手で編集しない。
未完了: 90 件。完了分は closed/。

## 実装中 (5)

### 不具合 (1)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [econ-calendar-fetch-half-day](open/econ-calendar-fetch-half-day.md) | 中 | 2026-12-24 | 経済指標カレンダーの取得を 12 時間おきにし、古いという知らせを正す |

### 機能 (2)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [harness-operations](open/harness-operations.md) | 高 | 2026-12-24 | ハーネスに運用の監理を代行させる (小さな MCP + 手順書) |
| [weekly-plugin-inventory-notice](open/weekly-plugin-inventory-notice.md) | 中 | 2026-10-29 | 週次の棚卸し: 未使用の指標と成績の悪い戦略を停止の提案として通知する |

### 保守 (2)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [rd-b12-auto-recovery-of-routine-failures](open/rd-b12-auto-recovery-of-routine-failures.md) | 高 | 2026-12-05 | 通常失敗の自動回復 (cgroup・承認・通信) |
| [rd-b13-evidence-retention-backup](open/rd-b13-evidence-retention-backup.md) | 低 | 2026-12-05 | 証跡保持と backup |

## 実装待ち (3)

### 不具合 (2)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [legacy-e2e-diag](open/legacy-e2e-diag.md) | 高 | 2026-08-30 | codex 失敗の理由が stderr 最終行だけで、本当のエラーが読めない |
| [wizard-codex-model-list-fetch-failed](open/wizard-codex-model-list-fetch-failed.md) | 低 | 2026-10-31 | 凍結: afx init: codex のモデル一覧取得に失敗する |

### 保守 (1)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [scheduler-bars-per-tick-memo](open/scheduler-bars-per-tick-memo.md) | 低 | 2026-09-06 | 凍結: 複数ペア化すると tick ごとの価格取得が注文数に比例して増える |

## 裁定待ち (3)

### 不具合 (1)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [mt5-import-window-before-data-start](open/mt5-import-window-before-data-start.md) | 低 |  | 凍結: --from がデータ開始より前だと importer が停止する |

### 機能 (2)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [seed-priority](open/seed-priority.md) | 高 |  | ユーザーの種まきより古い observation が選ばれ指示が無視された |
| [escape-probe-manual-measurement](open/escape-probe-manual-measurement.md) | 中 | 2026-10-04 | 改善 agent の檻からの脱出可否を人手で実測する |

## 設計待ち (79)

### 不具合 (37)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [backtest-rpc-timeout-does-not-stop-parent-work](open/backtest-rpc-timeout-does-not-stop-parent-work.md) | 高 | 2026-09-21 | backtest の待ち時間超過後も親の処理と worker が走り続ける |
| [trade-timeout-on-startup](open/trade-timeout-on-startup.md) | 高 | 2026-09-28 | 停止による打ち切りの trade mission が timeout と記録される |
| [improve-handler-unexpected-exception-text-reaches-agent](open/improve-handler-unexpected-exception-text-reaches-agent.md) | 高 | 2026-10-02 | 改善 mission の handler で想定外例外の文面が agent に届く |
| [gate-pytest-dev-writable-and-ldso-exec](open/gate-pytest-dev-writable-and-ldso-exec.md) | 高 | 2026-10-03 | gate の pytest は /dev 全体が書き込み可で ld.so 経由で任意の ELF を起動できる |
| [backtest-tmp-state-leaks-and-tmp-quota](open/backtest-tmp-state-leaks-and-tmp-quota.md) | 高 | 2026-10-25 | backtest の一時 state が /tmp に残り続け、/tmp の枯渇で改善 mission が落ちる |
| [account-snapshot-future-ts-treated-fresh](open/account-snapshot-future-ts-treated-fresh.md) | 高 | 2026-11-19 | 時計が戻ると未来時刻の口座 snapshot が新鮮と扱われ続ける |
| [history-sync-tail-short-session](open/history-sync-tail-short-session.md) | 高 | 2026-12-15 | 短縮取引の翌日は履歴の照合が保留のままになり、案内も効かない |
| [close-retry-failure-skips-protection](open/close-retry-failure-skips-protection.md) | 高 | 2026-12-23 | 決済の再試行の書込み失敗で、同じ tick の建玉の保護が飛ぶ |
| [position-filled-ahead-of-clock-unprotected](open/position-filled-ahead-of-clock-unprotected.md) | 高 | 2026-12-24 | 時計が先へ誤っていた間に建てた建玉が、時計を直した後に守られない |
| [backtest-worker-cpu-budget-shrinks-with-timeframe](open/backtest-worker-cpu-budget-shrinks-with-timeframe.md) | 中 | 2026-09-20 | strategy の backtest は plugin worker 1 プロセスを再生全体で使い回すので、`plu… |
| [tracked-files-contain-author-home-path](open/tracked-files-contain-author-home-path.md) | 中 | 2026-10-02 | 追跡ファイルに作者のホームの絶対パスが残る |
| [improve-new-candidate-metric-reference-set-freeze](open/improve-new-candidate-metric-reference-set-freeze.md) | 中 | 2026-10-22 | 方向性指標の「新規候補」の参照集合を観測開始時点で凍結する |
| [ohlcv-cache-retention-cutoff-fixed-at-start](open/ohlcv-cache-retention-cutoff-fixed-at-start.md) | 中 | 2026-11-03 | cache の保持期間 cutoff が起動時刻で固定され再起動まで進まない |
| [reference-daily-session-completeness](open/reference-daily-session-completeness.md) | 中 | 2026-11-14 | 非24時間銘柄の1d参照を取引セッションに沿って確定する |
| [replay-econ-band-ignores-bar-width](open/replay-econ-band-ignores-bar-width.md) | 中 | 2026-12-16 | 5m・15m の再生で、回避帯にかかる足でも指値が約定する |
| [improve-empty-backlog-crashes-slot](open/improve-empty-backlog-crashes-slot.md) | 中 | 2026-12-24 | 課題が 1 件も無いと定期改善が内部の例外で落ちる |
| [pair-rules-vs-data-availability](open/pair-rules-vs-data-availability.md) | 低 | 2026-09-03 | 凍結: データの無い通貨ペアを agent に見せてしまう余地がある |
| [backtest-aggregates-partial-minute-bars](open/backtest-aggregates-partial-minute-bars.md) | 低 | 2026-10-01 | backtest と resample が欠けた 1m 足をある分だけ集約し、部分的な足を作る |
| [runner-trade-backend-error-wording-mismatch](open/runner-trade-backend-error-wording-mismatch.md) | 低 | 2026-10-02 | 凍結: runner.trade の backend の検証文言が受け付け方と食い違う |
| [rlimit-nproc-per-uid-does-not-bound-worker](open/rlimit-nproc-per-uid-does-not-bound-worker.md) | 低 | 2026-10-03 | RLIMIT_NPROC は uid 全体の値で worker の子プロセス数を縛れない |
| [activity-log-grows-without-rotation](open/activity-log-grows-without-rotation.md) | 低 | 2026-10-04 | activity ログが無期限に伸びる |
| [ops-keys-orphan-secret-temp-after-hard-crash](open/ops-keys-orphan-secret-temp-after-hard-crash.md) | 低 | 2026-10-09 | 鍵 rotate が key:written 直後に強制停止されると平文の一時 file が鍵 dir に残る |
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
| [backtest-scheduler-log-leak](open/backtest-scheduler-log-leak.md) | 低 |  | 凍結: backtest の内部 scheduler の失敗がログに出る |
| [graceful-stop-waits-mission](open/graceful-stop-waits-mission.md) | 低 |  | graceful stop が走行中 improve mission の timeout (最大 60 分) を待つ … |
| [missions-finished-at-is-logical](open/missions-finished-at-is-logical.md) | 低 |  | 凍結: missions.finished_at が実際より早い時刻になる |

### 機能 (20)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [backtest-history-snapshot-reproducibility](open/backtest-history-snapshot-reproducibility.md) | 高 | 2026-11-14 | 履歴が変わった後も同じ入力で backtest を再現できるようにする |
| [backtest-dedup-cache](open/backtest-dedup-cache.md) | 中 | 2026-09-08 | 同一 (候補, config) の backtest 再実行で予算を消費しない (run6: 6 枠中 3 枠がビット… |
| [improve-runner-choice](open/improve-runner-choice.md) | 中 | 2026-11-08 | 改善の実行ごとに backend / model の候補を選べるようにする |
| [pine-script-to-plugin](open/pine-script-to-plugin.md) | 低 | 2026-09-12 | Pine script を plugin に変換する手段が無い |
| [indicator-reference-oracle-gate](open/indicator-reference-oracle-gate.md) | 低 | 2026-09-15 | 凍結: indicator の正しさを確かめる門が無い |
| [intent-evidence-timeframe-gate](open/intent-evidence-timeframe-gate.md) | 低 | 2026-09-27 | 凍結: 判断足と無関係な足を根拠にした OPEN を gate が弾かない |
| [trade-cron-hybrid-mode](open/trade-cron-hybrid-mode.md) | 低 | 2026-09-28 | 凍結: 取引判断の起動を建玉の有無で切り替える |
| [afx-init-reset-builtin](open/afx-init-reset-builtin.md) | 低 | 2026-10-12 | 凍結: afx init --reset (内蔵のリセット) を追加する |
| [wizard-stage4-menu-per-role](open/wizard-stage4-menu-per-role.md) | 低 | 2026-10-14 | 凍結: 段 4 の LLM 構成メニューを役割ごとの 2 問に揃える |
| [bridge-expose-margin-mode](open/bridge-expose-margin-mode.md) | 低 | 2026-10-16 | 凍結: bridge の /account に margin_mode (netting / hedging) を出す |
| [per-strategy-virtual-books](open/per-strategy-virtual-books.md) | 低 | 2026-10-16 | 凍結: 戦略ごとの実帳簿 (同一口座内の仮想分割、両建ては戦略間のみ) |
| [signal-maintenance-offload-worker](open/signal-maintenance-offload-worker.md) | 低 | 2026-10-16 | signal maintenance を tick から別 worker へ切り出す |
| [wizard-script-conventions-and-selection-ui](open/wizard-script-conventions-and-selection-ui.md) | 低 | 2026-10-16 | 凍結: ウィザード台本の表記規約と選択 UI (矢印選択・色) の整備 |
| [init-news-source-remove-on-revisit](open/init-news-source-remove-on-revisit.md) | 低 | 2026-10-25 | 凍結: afx init 段 3 の再入時に入力済みのニュース源を取り消せない |
| [cli-datetime-input-in-display-timezone](open/cli-datetime-input-in-display-timezone.md) | 低 | 2026-11-06 | 凍結: CLI の日時入力 (--from / --to) を表示 tz で解釈する |
| [web-https-for-writes](open/web-https-for-writes.md) | 低 | 2026-11-08 | 凍結: 同梱 web を HTTPS で動かし LAN から書込めるようにする |
| [web-decision-close-vs-hold-r-compare](open/web-decision-close-vs-hold-r-compare.md) | 低 | 2026-11-19 | 凍結: 判断による決済と SL/TP まで持った場合の R の比較を見せる |
| [web-price-chart-overlays](open/web-price-chart-overlays.md) | 低 | 2026-11-19 | 凍結: 価格チャートに指標・シグナル・建玉を重ねて見せる |
| [rd-x-config-reload](open/rd-x-config-reload.md) | 低 | 2026-12-06 | 凍結: 許可した設定だけを daemon 再起動なしで再読込する (afx ctl config reload) |
| [live-kill-switch-unified-release](open/live-kill-switch-unified-release.md) | 低 | 2026-12-12 | 凍結: live の kill switch 解除を一確認の統合操作にする |

### 保守 (22)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [cross-cutting-invariant-review](open/cross-cutting-invariant-review.md) | 高 | 2026-11-14 | 横断の不変条件の再確認 (資金保護・隔離・秘密・状態の整合) |
| [rd-x-secret-redaction](open/rd-x-secret-redaction.md) | 高 | 2026-12-05 | 秘密・URL の伏せ字の抜け |
| [rd-b4-holdout-removal-full-period-floor](open/rd-b4-holdout-removal-full-period-floor.md) | 中 | 2026-12-05 | holdout 廃止と全期間の床 |
| [rd-b5-improve-material-opening](open/rd-b5-improve-material-opening.md) | 中 | 2026-12-05 | 改善材料と探索の開放 |
| [rd-b6-v2-identity-weekly-judgment](open/rd-b6-v2-identity-weekly-judgment.md) | 中 | 2026-12-05 | V2 identity と週次判定 |
| [rd-x-improve-tool-responses](open/rd-x-improve-tool-responses.md) | 中 | 2026-12-05 | 改善 tool 応答と失敗の見せ方 |
| [rd-x-plugin-deploy](open/rd-x-plugin-deploy.md) | 中 | 2026-12-05 | plugin 配備まわり (再ロック・命名・切替の整理) |
| [rd-x-real-spread](open/rd-x-real-spread.md) | 中 | 2026-12-05 | 実 spread の保持と risk gate / plugin への供給 |
| [rd-x-sandbox-false-reject](open/rd-x-sandbox-false-reject.md) | 中 | 2026-12-05 | 改善 sandbox 検査の誤拒否 |
| [rd-x-test-infra](open/rd-x-test-infra.md) | 中 | 2026-12-05 | テスト基盤 (flake・順序依存・資源漏れ) |
| [test-suite-parallel-run](open/test-suite-parallel-run.md) | 中 | 2026-12-14 | 全体テストを並列に回して時間を縮める |
| [live-storage-source-mapping-scattered](open/live-storage-source-mapping-scattered.md) | 低 | 2026-09-28 | 凍結: 価格源からライブ保存名への写像が 8 箇所に散在する |
| [improve-admission-hashes-cli-every-mission](open/improve-admission-hashes-cli-every-mission.md) | 低 | 2026-10-11 | 凍結: 改善の受付が毎回 CLI の実行 file を hash する |
| [time-repair-generalize-beyond-known-fingerprint](open/time-repair-generalize-beyond-known-fingerprint.md) | 低 | 2026-11-03 | 凍結: repair と cache 誤り行検出を他の利用者の履歴へ一般化する |
| [history-audit-work-root-guarded-misreported](open/history-audit-work-root-guarded-misreported.md) | 低 | 2026-11-15 | 凍結: 非配備版の監査で work_root を隔離の保護領域に置くと理由が worker_failed になる |
| [code-reuse-and-symbol-search](open/code-reuse-and-symbol-search.md) | 低 | 2026-11-17 | 凍結: コードの重複防止と source 検索の軽量化の方式を決める |
| [rd-b11-notice-and-current-state](open/rd-b11-notice-and-current-state.md) | 低 | 2026-12-05 | 通知と現在状態の表示 |
| [rd-b7-auto-disable](open/rd-b7-auto-disable.md) | 低 | 2026-12-05 | 不合格版の自動 disable |
| [rd-x-decision-watermark](open/rd-x-decision-watermark.md) | 低 | 2026-12-05 | 凍結: 判断水位駆動の signal producer |
| [rd-x-maintenance-refactor](open/rd-x-maintenance-refactor.md) | 低 | 2026-12-05 | 凍結: 保守リファクタ (重複実装・ハードコードの整理) |
| [loader-double-read-hash](open/loader-double-read-hash.md) | 低 |  | `_discover_one` が bytes を持ちながら path 版 `content_hash(entry)`… |
| [opencode-node-modules-copytree](open/opencode-node-modules-copytree.md) | 低 |  | 凍結: mission ごとに node_modules を丸ごと複製する |

