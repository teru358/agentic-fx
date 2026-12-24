# 実装順

利用者が 2026-12-24 に了承した順番。設計は `docs/superpowers/specs/2026-12-24-mcp-window-design.md` (以下「窓口の設計」) と `2026-12-23-harness-operations-design.md`。
上から 1 つずつ進める。終わったら状態を書き換え、次を始める。順番を変えるときは理由を末尾に残す。未完了のチケットは、凍結したものを除き、すべてどこかの行に載せる。

状態: 未着手 / 進行中 / 配備待ち / 済み

| 順 | 状態 | 内容 | チケット |
|---|---|---|---|
| 1 | 済み (2026-12-24) | 段 1 の配備: 承認の警告、停止と停滞の検出、読む道具の MCP | 閉じた |
| 2 | 済み (2026-12-24) | 資金保護の不具合とカレンダーの取得間隔 | 閉じた |
| 2b | 裁定待ち (見送りを提案) | 実装中に見つかった資金保護の残り | `position-filled-ahead-of-clock-unprotected` |
| 3 | 未着手 | 段 A: MCP の確認画面で plugin の承認。web の書込みを消す | `harness-operations` |
| 4 | 未着手 | 隔離・秘密・資源の不具合 | `gate-pytest-dev-writable-and-ldso-exec` `improve-handler-unexpected-exception-text-reaches-agent` `rd-x-secret-redaction` `backtest-rpc-timeout-does-not-stop-parent-work` `backtest-tmp-state-leaks-and-tmp-quota` |
| 5 | 未着手 | 改善の引き継ぎ (窓口の設計 §8.2) | `improve-empty-backlog-crashes-slot` `seed-priority` `legacy-e2e-diag` `rd-x-improve-tool-responses` (`rd-b5-improve-material-opening` の C11 の一部) |
| 6 | 未着手 | 段 B: 改善の監理、戦略の停止・方針・ニュース源などの依頼。週次で不合格の戦略は停止を提案して承認を待つ | `trade-timeout-on-startup` `rd-b12-auto-recovery-of-routine-failures` `improve-runner-choice` `weekly-plugin-inventory-notice` `rd-b11-notice-and-current-state` `rd-x-plugin-deploy` `pine-script-to-plugin` `rd-b7-auto-disable` |
| 7 | 未着手 | 段 C: 設定の反映 | `rd-x-config-reload` `graceful-stop-waits-mission` |
| 8 | 未着手 | 横断の確認と、長く動かすための不具合 | `cross-cutting-invariant-review` `signal-maintenance-offload-worker` `ohlcv-cache-retention-cutoff-fixed-at-start` `activity-log-grows-without-rotation` `rlimit-nproc-per-uid-does-not-bound-worker` `escape-probe-manual-measurement` `ops-keys-orphan-secret-temp-after-hard-crash` `loader-double-read-hash` `history-sync-settled-conflict-still-listed` `clock-ahead-judges-forming-bars` |
| 9 | 未着手 | 評価の正しさ | `rd-x-real-spread` `replay-econ-band-ignores-bar-width` `backtest-avg-r-currency-mismatch` `backtest-aggregates-partial-minute-bars` `reference-daily-session-completeness` `backtest-worker-cpu-budget-shrinks-with-timeframe` |
| 10 | 未着手 | 評価と材料の作り替え。左から順に | `rd-b6-v2-identity-weekly-judgment` `rd-b4-holdout-removal-full-period-floor` `rd-b5-improve-material-opening` `backtest-history-snapshot-reproducibility` `backtest-dedup-cache` `rd-x-sandbox-false-reject` `improve-new-candidate-metric-reference-set-freeze` |
| 11 | 未着手 | 段 D: 初期設定 | `paper-starting-balance-cashflow-history` |
| 12 | 未着手 | 運用の session の隔離 (別の設計) | |

## 順番を待たずに進めてよいもの

| 内容 | いつ | チケット |
|---|---|---|
| 状態と証跡の控え (電源断が続いたため) | 2 の後、間に入れる | `rd-b13-evidence-retention-backup` |
| 実 spread の記録だけ先に入れる (9 で使う量を貯める) | 2 の後、間に入れる | `rd-x-real-spread` |
| 公開 file に残る個人のパス | 手が空いたとき | `tracked-files-contain-author-home-path` |
| test の整理と並列化 | 手が空いたとき | `rd-x-test-infra` `test-suite-parallel-run` |

## 変更の記録

| 日付 | 変更 | 理由 |
|---|---|---|
| 2026-12-24 | 作成。了承された 10 段の間に、長く動かすための不具合 (8 の後半)・評価の正しさ (9)・隔離 (12) と、段に入れない 4 行を足した | 凍結を除く全チケットと突き合わせると、どの段にも無いものがあった |
