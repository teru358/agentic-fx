# チケット一覧

自動生成: `ticket.py index` (tickets skill)。手で編集しない。
未完了: 17 件。完了分は closed/。凍結: 44 件 (末尾)。

## 実装中 (6)

### 機能 (5)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [harness-operations](open/harness-operations.md) | 高 | 2026-12-24 | ハーネスに運用の監理を代行させる (小さな MCP + 手順書) |
| [market-map](open/market-map.md) | 中 | 2026-12-31 | 通貨の強弱と銘柄ごとの流れを 1 枚で見る |
| [world-view-judgment](open/world-view-judgment.md) | 中 | 2027-01-01 | 定期の取引判断に、世界のお金の流れとニュースの影響を渡す |
| [backtest-trade-frequency](open/backtest-trade-frequency.md) | 中 | 2027-01-02 | 成績に検証の時間足・取引の頻度・月ごとの偏りを出す |
| [discord-notice-heading](open/discord-notice-heading.md) | 中 | 2027-01-02 | Discord の知らせの見出しを取引の知らせと同じ 2 段にそろえる |

### 保守 (1)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [rd-b13-evidence-retention-backup](open/rd-b13-evidence-retention-backup.md) | 低 | 2026-12-05 | 証跡保持と backup |

## 設計待ち (11)

### 不具合 (7)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [news-search-language](open/news-search-language.md) | 中 | 2026-12-31 | 日本語のニュース検索が内容で当たらない |
| [paper-starting-balance-cashflow-history](open/paper-starting-balance-cashflow-history.md) | 低 | 2026-11-15 | paper.starting_balance の変更が cashflow 履歴に残らない |
| [tick-quote-fetch-holds-core-lock](open/tick-quote-fetch-holds-core-lock.md) | 低 | 2026-12-26 | 資金保護の処理が排他の中で価格の取得を待つ |
| [bridge-keeps-running-abandoned-requests](open/bridge-keeps-running-abandoned-requests.md) | 低 | 2026-12-28 | bridge が、切断された足の取得を最後まで続けて次を待たせる |
| [daily-strategy-backtest-raises](open/daily-strategy-backtest-raises.md) | 低 | 2026-12-29 | 1d の戦略は backtest が例外になり評価できない |
| [reference-late-bar-retry](open/reference-late-bar-retry.md) | 低 | 2026-12-30 | 監視だけの銘柄の足が遅れて届くと、戦略がその回の判断を見送る |
| [news-stale-line-old-articles](open/news-stale-line-old-articles.md) | 低 | 2027-01-01 | 古い記事が何件も混ざる源で、更新停止の知らせが遅い |

### 機能 (3)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [improve-directive-constraints](open/improve-directive-constraints.md) | 中 | 2026-12-31 | 改善の指示の条件を、機械が確かめる設定として渡す |
| [opencode-v2-under-isolation](open/opencode-v2-under-isolation.md) | 低 | 2026-12-27 | opencode 2.x を改善の隔離の下で動かす |
| [resident-agent-supervision](open/resident-agent-supervision.md) | 低 | 2026-12-29 | 常駐 agent (Hermes Agent など) に監理を任せる部品 |

### 保守 (1)

| id | 優先 | 起票 | 概要 |
|---|---|---|---|
| [rd-x-test-infra](open/rd-x-test-infra.md) | 中 | 2026-12-05 | テスト基盤 (flake・順序依存・資源漏れ) |

## 凍結 (44)

- [afx-init-reset-builtin](frozen/afx-init-reset-builtin.md) afx init --reset (内蔵のリセット) を追加する
- [afx-status-next-step-duplicated-on-schema-mismatch](frozen/afx-status-next-step-duplicated-on-schema-mismatch.md) 設定の版が合わないとき afx status の次の操作が 2 か所に重なって出る
- [backtest-scheduler-log-leak](frozen/backtest-scheduler-log-leak.md) backtest の内部 scheduler の失敗がログに出る
- [bridge-expose-margin-mode](frozen/bridge-expose-margin-mode.md) bridge の /account に margin_mode (netting / hedging) を出す
- [cli-datetime-input-in-display-timezone](frozen/cli-datetime-input-in-display-timezone.md) CLI の日時入力 (--from / --to) を表示 tz で解釈する
- [code-reuse-and-symbol-search](frozen/code-reuse-and-symbol-search.md) コードの重複防止と source 検索の軽量化の方式を決める
- [first-start-check-times-out-on-model-download](frozen/first-start-check-times-out-on-model-download.md) 初回起動の確認が埋め込みモデル取得中に timeout して失敗表示になる
- [history-audit-work-root-guarded-misreported](frozen/history-audit-work-root-guarded-misreported.md) 非配備版の監査で work_root を隔離の保護領域に置くと理由が worker_failed になる
- [improve-admission-hashes-cli-every-mission](frozen/improve-admission-hashes-cli-every-mission.md) 改善の受付が毎回 CLI の実行 file を hash する
- [improve-gate-reopen-without-restart](frozen/improve-gate-reopen-without-restart.md) 改善の隔離 gate が閉じると afx の再起動まで開かない
- [improve-gpt6-models-fail-isolated-selftest](frozen/improve-gpt6-models-fail-isolated-selftest.md) gpt-6 系モデルで improve 隔離の自己試験が通らない
- [indicator-reference-oracle-gate](frozen/indicator-reference-oracle-gate.md) indicator の正しさを確かめる門が無い
- [init-migration-only-shows-step9-text](frozen/init-migration-only-shows-step9-text.md) 移行だけの afx init で使わない段 9 の案内文が先に出る
- [init-news-source-remove-on-revisit](frozen/init-news-source-remove-on-revisit.md) afx init 段 3 の再入時に入力済みのニュース源を取り消せない
- [init-on-broken-state-leaves-setup-marker](frozen/init-on-broken-state-leaves-setup-marker.md) 壊れた状態ファイルで afx init を打つと起動できなくなる
- [intent-evidence-timeframe-gate](frozen/intent-evidence-timeframe-gate.md) 判断足と無関係な足を根拠にした OPEN を gate が弾かない
- [live-broker-order-state-preconditions](frozen/live-broker-order-state-preconditions.md) 実発注へ進む前に、注文の照合と保護の順を直す
- [live-kill-switch-unified-release](frozen/live-kill-switch-unified-release.md) live の kill switch 解除を一確認の統合操作にする
- [live-storage-source-mapping-scattered](frozen/live-storage-source-mapping-scattered.md) 価格源からライブ保存名への写像が 8 箇所に散在する
- [missions-finished-at-is-logical](frozen/missions-finished-at-is-logical.md) missions.finished_at が実際より早い時刻になる
- [mt5-import-window-before-data-start](frozen/mt5-import-window-before-data-start.md) --from がデータ開始より前だと importer が停止する
- [news-cli-distinguish-permission-from-missing-db](frozen/news-cli-distinguish-permission-from-missing-db.md) afx news が root 未解決・権限不足も「DB がありません」と出す
- [old-afx-unit-restarts-on-exit-78](frozen/old-afx-unit-restarts-on-exit-78.md) 古い生成の afx unit は終了コード 78 でも再起動を繰り返す
- [opencode-node-modules-copytree](frozen/opencode-node-modules-copytree.md) mission ごとに node_modules を丸ごと複製する
- [ops-probe-child-env-drops-xdg-config-home](frozen/ops-probe-child-env-drops-xdg-config-home.md) afx ops の probe 子 process に XDG_CONFIG_HOME が渡らない
- [pair-rules-vs-data-availability](frozen/pair-rules-vs-data-availability.md) データの無い通貨ペアを agent に見せてしまう余地がある
- [per-strategy-virtual-books](frozen/per-strategy-virtual-books.md) 戦略ごとの実帳簿 (同一口座内の仮想分割、両建ては戦略間のみ)
- [plugin-naming-and-retention-policy](frozen/plugin-naming-and-retention-policy.md) plugin の命名・由来の表示・保有上限の方針
- [rd-b11-notice-and-current-state](frozen/rd-b11-notice-and-current-state.md) 通知と現在状態の表示の残り
- [rd-b12-auto-recovery-of-routine-failures](frozen/rd-b12-auto-recovery-of-routine-failures.md) 承認後の配備の失敗を自動でやり直す
- [rd-b4-holdout-removal-full-period-floor](frozen/rd-b4-holdout-removal-full-period-floor.md) holdout の廃止と評価区間の記録
- [rd-b5-improve-material-opening](frozen/rd-b5-improve-material-opening.md) 改善材料と探索の開放
- [rd-x-decision-watermark](frozen/rd-x-decision-watermark.md) 判断水位駆動の signal producer
- [rd-x-maintenance-refactor](frozen/rd-x-maintenance-refactor.md) 保守リファクタ (重複実装・ハードコードの整理)
- [runner-trade-backend-error-wording-mismatch](frozen/runner-trade-backend-error-wording-mismatch.md) runner.trade の backend の検証文言が受け付け方と食い違う
- [seccomp-chmod-eperm-breaks-codex-rollout](frozen/seccomp-chmod-eperm-breaks-codex-rollout.md) seccomp の chmod/fchmod EPERM で codex の rollout 書込みが失敗する
- [shrink-size-to-leverage-cap](frozen/shrink-size-to-leverage-cap.md) レバレッジの上限を超える発注は、数量を縮めて出す
- [time-repair-generalize-beyond-known-fingerprint](frozen/time-repair-generalize-beyond-known-fingerprint.md) repair と cache 誤り行検出を他の利用者の履歴へ一般化する
- [trade-cron-hybrid-mode](frozen/trade-cron-hybrid-mode.md) 取引判断の起動を建玉の有無で切り替える
- [web-approval-detail-budget-review](frozen/web-approval-detail-budget-review.md) 承認詳細で日本語の長い申告があると params の差分と申告が切られる
- [web-decision-close-vs-hold-r-compare](frozen/web-decision-close-vs-hold-r-compare.md) 判断による決済と SL/TP まで持った場合の R の比較を見せる
- [web-price-chart-overlays](frozen/web-price-chart-overlays.md) 価格チャートに指標・シグナル・建玉を重ねて見せる
- [wizard-script-conventions-and-selection-ui](frozen/wizard-script-conventions-and-selection-ui.md) ウィザード台本の表記規約と選択 UI (矢印選択・色) の整備
- [wizard-stage4-menu-per-role](frozen/wizard-stage4-menu-per-role.md) 段 4 の LLM 構成メニューを役割ごとの 2 問に揃える

