# 旧設計書の archive (2026-12-05)

2026-12-05 に設計の正本 `docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md` が全体を置き換えた。
ここにある 67 本は経緯・過去の契約・証跡を読むために残す。現行の規範としては使わない (正本 §0)。

| # | 旧設計書 | 正本での扱い |
|---|---|---|
| 01 | [2026-07-25-agentic-fx-design.md](2026-07-25-agentic-fx-design.md) | §1〜12・15。二つの loop と決定論コアを継承 |
| 02 | [2026-08-03-phase2-8-worker-design.md](2026-08-03-phase2-8-worker-design.md) | §3・8・12。三相、監督、期限、回収 |
| 03 | [2026-08-10-context-overflow-diagnosis-design.md](2026-08-10-context-overflow-diagnosis-design.md) | §12。通信失敗と区別 |
| 04 | [2026-08-10-ohlcv-cache-fallback-design.md](2026-08-10-ohlcv-cache-fallback-design.md) | §7・15。必要範囲と cache/history 分離 |
| 05 | [2026-08-11-gather-deadline-design.md](2026-08-11-gather-deadline-design.md) | §5・12。鮮度と取得期限 |
| 06 | [2026-08-11-phase2-9-foundation-design.md](2026-08-11-phase2-9-foundation-design.md) | §3・5・10。I/O 分離、固定水位、参照整合 |
| 07 | [2026-08-16-phase2-10-improve-loop-design.md](2026-08-16-phase2-10-improve-loop-design.md) | §8〜10・12。候補、承認、journal。旧検証を置換 |
| 08 | [2026-09-10-ledger-preserve-design.md](2026-09-10-ledger-preserve-design.md) | §8・15。全終端と評価 snapshot |
| 09 | [2026-09-12-approval-quality-design.md](2026-09-12-approval-quality-design.md) | §8〜10・12。材料・stdin を継承し封印を廃止 |
| 10 | [2026-09-12-profitability-floor-design.md](2026-09-12-profitability-floor-design.md) | §9。全期間へ統合し pair 別成立を要求 |
| 11 | [2026-09-12-test-hygiene-design.md](2026-09-12-test-hygiene-design.md) | §12・15。実資源を汚さず論理終端を区別 |
| 12 | [2026-09-13-unprofitable-note-hygiene-design.md](2026-09-13-unprofitable-note-hygiene-design.md) | §8。自己申告と機械事実を分離 |
| 13 | [2026-09-14-indicator-consumption-wiring-design.md](2026-09-14-indicator-consumption-wiring-design.md) | §10。宣言依存、Series、outputs、identity |
| 14 | [2026-09-19-indicator-initial-set-design.md](2026-09-19-indicator-initial-set-design.md) | §9・10。独立候補・部分採用・利用棚卸し |
| 15 | [2026-09-19-switch-ops-hardening-design.md](2026-09-19-switch-ops-hardening-design.md) | §10。lock 再検証・journal・自動 retry |
| 16 | [2026-09-21-backtest-failure-readable-design.md](2026-09-21-backtest-failure-readable-design.md) | §8・12。CPU・隔離・計算失敗と診断 |
| 17 | [2026-09-21-closed-bars-and-required-window-design.md](2026-09-21-closed-bars-and-required-window-design.md) | §5・7。必要窓・確定足・形成中足の除外 |
| 18 | [2026-09-21-ops-first-contact-fixes-design.md](2026-09-21-ops-first-contact-fixes-design.md) | §8・11・13。方針・入力・秘密境界 |
| 19 | [2026-09-22-decision-timeframe-config-design.md](2026-09-22-decision-timeframe-config-design.md) | §5・14。単一の判断足と水位起動 |
| 20 | [2026-09-24-outage-stop-and-backfill-design.md](2026-09-24-outage-stop-and-backfill-design.md) | §7。新規停止と共通水位による保護 |
| 21 | [2026-09-26-decision-timeframe-b2-design.md](2026-09-26-decision-timeframe-b2-design.md) | §5・12・15。cursor、期限、lease |
| 22 | [2026-10-01-quiet-market-restricted-state-design.md](2026-10-01-quiet-market-restricted-state-design.md) | §7。無補間を継承し三状態を再定義 |
| 23 | [2026-10-02-approval-parent-facts-design.md](2026-10-02-approval-parent-facts-design.md) | §8〜10・13。親の事実・無害化・欠値 |
| 24 | [2026-10-04-ops-api-design.md](2026-10-04-ops-api-design.md) | §6・13・15。UDS、scope、監査、禁止操作 |
| 25 | [2026-10-04-plugin-worker-sandbox-design.md](2026-10-04-plugin-worker-sandbox-design.md) | §10。load 前隔離と同じ bytes |
| 26 | [2026-10-07-improve-cli-seccomp-design.md](2026-10-07-improve-cli-seccomp-design.md) | §8・12。隔離と有界回収 |
| 27 | [2026-10-09-afx-ops-design.md](2026-10-09-afx-ops-design.md) | §13。独立した bot/web/notify |
| 28 | [2026-10-12-first-run-wizard-design.md](2026-10-12-first-run-wizard-design.md) | §4・13〜15。段階的導入・未完表示・再開 |
| 29 | [2026-10-16-plugin-deploy-ops-design.md](2026-10-16-plugin-deploy-ops-design.md) | §10。配備保守・依存影響・再検証 |
| 30 | [2026-10-19-approval-content-design.md](2026-10-19-approval-content-design.md) | §9・13。承認材料と事実。封印を廃止 |
| 31 | [2026-10-19-improve-loop-quality-design.md](2026-10-19-improve-loop-quality-design.md) | §8。仮説と終端整理、現行予算を維持 |
| 32 | [2026-10-20-trade-notices-design.md](2026-10-20-trade-notices-design.md) | §13。注文・決済 event と公開範囲 |
| 33 | [2026-10-23-cli-surface-design.md](2026-10-23-cli-surface-design.md) | §4・13。入口集約と二段 help |
| 34 | [2026-10-23-web-lan-access-design.md](2026-10-23-web-lan-access-design.md) | §13。公開・許可元・認証の独立設定 |
| 35 | [2026-10-24-improve-feedback-structure-design.md](2026-10-24-improve-feedback-structure-design.md) | §8・16。構造化 feedback、材料遮断を廃止 |
| 36 | [2026-10-25-improve-discord-notice-design.md](2026-10-25-improve-discord-notice-design.md) | §8・13。親の状態に基づく通知 |
| 37 | [2026-10-25-news-source-cli-design.md](2026-10-25-news-source-cli-design.md) | §4・11。源の管理と鍵付き URL の秘匿 |
| 38 | [2026-10-25-reference-series-design.md](2026-10-25-reference-series-design.md) | §7・10。発注しない参照系列 |
| 39 | [2026-10-26-ctl-improve-repeat-design.md](2026-10-26-ctl-improve-repeat-design.md) | §8。親の有界反復と現行予算 |
| 40 | [2026-10-29-baseline-comparison-gate-design.md](2026-10-29-baseline-comparison-gate-design.md) | §9。共通区間の比較表示 |
| 41 | [2026-10-31-indicator-agnostic-duplicate-gate-design.md](2026-10-31-indicator-agnostic-duplicate-gate-design.md) | §9・10。完全コピー以外の一致は警告 |
| 42 | [2026-11-01-econ-window-signal-authority-shadow-design.md](2026-11-01-econ-window-signal-authority-shadow-design.md) | §5・11。回避帯、根拠、採否、shadow |
| 43 | [2026-11-02-read-tool-gap-annotate-design.md](2026-11-02-read-tool-gap-annotate-design.md) | §7。欠落注記と無補間 |
| 44 | [2026-11-02-utc-time-rules-dst-design.md](2026-11-02-utc-time-rules-dst-design.md) | §15。NY 17:00、DST、片道切替 |
| 45 | [2026-11-06-display-timezone-design.md](2026-11-06-display-timezone-design.md) | §13〜15。内部 UTC と offset 表示 |
| 46 | [2026-11-07-approval-base-identity-cas-design.md](2026-11-07-approval-base-identity-cas-design.md) | §9・10。土台照合、再提出・再承認 |
| 47 | [2026-11-07-redo-deployed-strategy-evaluation-design.md](2026-11-07-redo-deployed-strategy-evaluation-design.md) | §7・10・15。履歴世代と追加評価 |
| 48 | [2026-11-08-improve-run-summary-design.md](2026-11-08-improve-run-summary-design.md) | §8・13。要約と証跡。要約を gate にしない |
| 49 | [2026-11-08-web-plugin-improve-hub-design.md](2026-11-08-web-plugin-improve-hub-design.md) | §13。閲覧と明示有効化した限定書込み |
| 50 | [2026-11-09-improve-backtest-skip-readability-design.md](2026-11-09-improve-backtest-skip-readability-design.md) | §8・9。原因開示と評価可能性 |
| 51 | [2026-11-11-backtest-history-freshness-guard-design.md](2026-11-11-backtest-history-freshness-guard-design.md) | §7・9。履歴品質と証跡 |
| 52 | [2026-11-14-backtest-history-sync-design.md](2026-11-14-backtest-history-sync-design.md) | §7。daemon 内同期、queue、cursor、衝突 |
| 53 | [2026-11-14-code-impact-map-design.md](2026-11-14-code-impact-map-design.md) | 製品仕様の対象外。11-17 中止、資源は保持 |
| 54 | [2026-11-14-history-status-and-import-conflicts-design.md](2026-11-14-history-status-and-import-conflicts-design.md) | §7・13。不足・衝突・部分成功と保守排他 |
| 55 | [2026-11-14-killswitch-hwm-rebase-design.md](2026-11-14-killswitch-hwm-rebase-design.md) | §6。paper は自動仮想 cut。解除予約を廃止 |
| 56 | [2026-11-14-ops-alert-delivery-design.md](2026-11-14-ops-alert-delivery-design.md) | §13。状態正本、配送追跡、bot 監視 |
| 57 | [2026-11-14-stage1b-non-deployed-audit-design.md](2026-11-14-stage1b-non-deployed-audit-design.md) | §9・10。非配備再評価。旧固定版数の関所を廃止 |
| 58 | [2026-11-15-web-layout-tabs-design.md](2026-11-15-web-layout-tabs-design.md) | §13。タブと権限・承認材料に応じた form |
| 59 | [2026-11-15-web-write-recover-idle-design.md](2026-11-15-web-write-recover-idle-design.md) | §13。設定中断後の回復と停止前状態の保持 |
| 60 | [2026-11-16-killswitch-latch-pending-limits-design.md](2026-11-16-killswitch-latch-pending-limits-design.md) | §6。live のラッチ契約。paper の DD 停止は廃止 |
| 61 | [2026-11-18-web-css-design.md](2026-11-18-web-css-design.md) | §13。語・記号・未知値の表示 |
| 62 | [2026-11-19-web-charts-equity-strategy-design.md](2026-11-19-web-charts-equity-strategy-design.md) | §6・13。資金・HWM・成績・欠測・作動地点 |
| 63 | [2026-11-19-weekly-deployed-strategy-review-design.md](2026-11-19-weekly-deployed-strategy-review-design.md) | §9。符号・信頼性・棚卸しと条件付き自動 disable |
| 64 | [2026-11-21-datafeed-outage-notice-design.md](2026-11-21-datafeed-outage-notice-design.md) | §7・13。停止理由、epoch、経過と回復 |
| 65 | [2026-11-21-datafeed-short-gap-and-flat-release-design.md](2026-11-21-datafeed-short-gap-and-flat-release-design.md) | §7。欠測保持、10/30 分の通知化、人待ち廃止 |
| 66 | [2026-11-21-trade-mission-turn-budget-design.md](2026-11-21-trade-mission-turn-budget-design.md) | §12・16。既定無効の専用経路は削除候補 |
| 67 | [2026-11-30-less-guarding-freer-improve-design.md](2026-11-30-less-guarding-freer-improve-design.md) | §2・6〜9・16。V2 と材料開放を確定し予約を廃止 |
