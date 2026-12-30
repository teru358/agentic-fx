# 実装順

利用者が 2026-12-24 に了承した順番。設計は `docs/superpowers/specs/2026-12-24-mcp-window-design.md` (以下「窓口の設計」) と `2026-12-23-harness-operations-design.md`。
表の上から 1 つずつ進める (番号の順ではない)。終わったら状態を書き換え、次を始める。順番を変えるときは理由を末尾に残す。未完了のチケットは、凍結したものを除き、すべてどこかの行に載せる。

状態: 未着手 / 進行中 / 配備待ち / 済み

| 順 | 状態 | 内容 | チケット |
|---|---|---|---|
| 1 | 済み (2026-12-24) | 段 1 の配備: 承認の警告、停止と停滞の検出、読む道具の MCP | 閉じた |
| 2 | 済み (2026-12-24) | 資金保護の不具合とカレンダーの取得間隔 | 閉じた |
| 2b | 見送り (2026-12-24) | 実装中に見つかった資金保護の残り | 閉じた |
| 3 | 済み (2026-12-24) | 段 A: MCP の確認画面で plugin の承認。web の書込みを消す | `harness-operations` |
| 4 | 済み (2026-12-25) | 隔離・秘密・資源の不具合。順 8 の不具合のうち 5 件も一緒に入れる | 閉じた |
| 5 | 済み (2026-12-25) | 改善の引き継ぎ (`2026-12-25-improve-handoff-design.md`)。評価の worker の作り直しとプロセス数の上限 (`2026-12-25-long-run-small-fixes-design.md` 1・6 節) を一緒に入れる | (閉じた。改善の材料の残りは凍結) |
| 6 | 済み (2026-12-30)。手順書の 2 節 (指標の更新後の再ロック、Pine script) は 2026-12-28 に書いた。必須の参照足の飢餓は 2026-12-28 に直した。配備の収束の不具合も 2026-12-28 に直した。残りの rd-b11 は凍結したので、この段は済み (6-1 は 2026-12-25、6-2 改善の監理は 2026-12-26 に配備済み、6-3 依頼とニュース源の追加も 2026-12-26 に配備済み。残りは一覧のチケット。設計は `2026-12-25-supervision-and-requests-design.md`、2026-12-25 了承) | 段 B: 改善の監理、戦略の停止・方針・ニュース源などの依頼。週次で不合格の戦略は停止を提案して承認を待つ | 閉じた (rd-b11 の残りは凍結) |
| 8 | 進行中。残りは優先が低いので、順 6 の合間に入れる | 横断の確認と、長く動かすための不具合 | `tick-quote-fetch-holds-core-lock` `bridge-keeps-running-abandoned-requests` |
| 7 | 済み (2026-12-27) | 段 C: 設定の反映 (`2026-12-27-settings-restart-design.md`) と、起動できない設定のときに最後に動いた設定で起動すること (`2026-12-27-settings-last-good-design.md`) | 閉じた |
| 7b | 済み (2026-12-27) | 改善の監理を始めるときに backend とモデルを選ぶ (codex・claude。opencode は 1.x だけ)。設計は `2026-12-27-improve-runner-choice-design.md` | 閉じた |
| 7c | 未着手 | opencode 2.x を隔離の下で動かす (7b は 1.x だけに対応) | `opencode-v2-under-isolation` |
| 9 | 進行中。残りは、今は使っていない 1d の戦略だけなので、次は順 10 | 評価の正しさ | `daily-strategy-backtest-raises` |
| 10 | 進行中 | 評価と材料の作り替え。左から順に | `trade-decision-structured-reasons` |
| 11 | 未着手 | 段 D: 初期設定 | `paper-starting-balance-cashflow-history` |
| 12 | 未着手 | 運用の session の隔離 (別の設計)。常駐 agent に監理を任せるかも、ここで決める | `resident-agent-supervision` |

## 順番を待たずに進めてよいもの

| 内容 | いつ | チケット |
|---|---|---|
| 状態と証跡の控え (電源断が続いたため) | 2 の後、間に入れる | `rd-b13-evidence-retention-backup` |
| 実 spread を発注と指値の約定前の検査に使う (記録は既存の保存で足りた) | 済み (2026-12-25)。足ごとの保存と、約定・再生・plugin・判断への適用も済み (2026-12-28) | — |
| test の整理と並列化 | 手が空いたとき | `rd-x-test-infra` |

## 変更の記録

| 日付 | 変更 | 理由 |
|---|---|---|
| 2026-12-24 | 作成。了承された 10 段の間に、長く動かすための不具合 (8 の後半)・評価の正しさ (9)・隔離 (12) と、段に入れない 4 行を足した | 凍結を除く全チケットと突き合わせると、どの段にも無いものがあった |
| 2026-12-25 | 実 spread は記録の段を省き、検査に使う設計を先に進める | 既に保存している気配で頻度が分かり、利用者が了承した |
| 2026-12-26 | 順 6 に、頼んだその場で承認まで進める流れとニュース源の追加を足した | 利用者の方針変更 |
| 2026-12-26 | 順 10 の末尾に、取引判断の記録に項目を足すチケットを足した | 公開の指標の分析から起票し、利用者が了承した |
| 2026-12-26 | 順 8 の `tick-quote-fetch-holds-core-lock` を末尾へ移した | 実測で待ちが最大 44 ms と分かり、着手の条件を決めた |
| 2026-12-26 | 順 8 に環境の読取り失敗の扱い (environment-read-failure-blamed-on-candidate) を足した | 試験の隔離のレビューで見つかった。起きるのは機械の障害のときだけで、安全側に倒れるので後にする |
| 2026-12-26 | 順 8 の横断の確認 (cross-cutting-invariant-review) を完了として外した | 見つかった 5 件を直した |
| 2026-12-26 | 順 8 → 7 → 7b (改善のモデル選択、順 6 から独立) → 6 の残り、の順に変えた。番号は参照が切れないよう変えない | 利用者の決定。モデル選択は claude と opencode も含めるので、隔離の再確認を作る順 7 の後にする |
| 2026-12-26 | 順 8 から活動記録の切り替え (activity-log-grows-without-rotation) を外した | 実測で増え方が小さく、利用者が見送りを了承した |
| 2026-12-26 | 順 8 の stop-consumes-retry-counts と environment-read-failure-blamed-on-candidate を完了として外した | 直した。残る 1 件は着手の条件を待つ |
| 2026-12-27 | 順 7 から先に直す不具合 2 件 (removed-pair-stops-position-protection・settings-accept-infinite-limits) を完了として外し、順 6 の末尾に hard-reference-bars-starved-by-failing-pair を足した | 直した。足した 1 件はレビューで見つかった。以前からの動きで、停止の側に倒れるので後にする |
| 2026-12-27 | 順 7 の rd-x-config-reload と wizard-codex-model-list-fetch-failed を完了として外し、settings-last-good-start を足した | 設定の反映を配備した。残りの段 C-2 をチケットにした |
| 2026-12-27 | 順 8 に startup-error-shows-settings-line を足した | 控えでの起動の受入で見つかった。控えがあれば出ず、以前からの動きなので後にする |
| 2026-12-27 | 順 7 を済みにし、settings-last-good-start と graceful-stop-waits-mission を完了として外した | 段 C-2 を配備した |
| 2026-12-27 | 順 7b を済みにし、7c (opencode 2.x) を足した | 7b を配備した。opencode 2.x は今の隔離で動かない |
| 2026-12-27 | 順 6 を順 8・7c の前に移し、rd-b12-auto-recovery-of-routine-failures から再開する | 残りの中で優先が高く、実装の途中のため。順 8 の残りはどれも優先が低い (利用者が了承) |
| 2026-12-28 | 順 6 から rd-b7-auto-disable を完了として外し、rd-b12-auto-recovery-of-routine-failures を順 10 の rd-b6 の後へ移した。隔離 gate の自動回復 (improve-gate-reopen-without-restart) は分けて凍結した | 停止の提案は配備済み。rd-b12 の残りは rd-b6 が前提。gate が閉じた実績は 0 件 (利用者が了承) |
| 2026-12-28 | 順 6 から pine-script-to-plugin を完了として外した。手順書は既存の 4 本に足さず afx-plugin を新しく作った | 候補を作って提出する仕事が、どの手順書の役割にも合わなかった |
| 2026-12-28 | 順 6 の rd-x-plugin-deploy を完了として外し、残りを順 8 の relock-duplicates-signal-on-same-bar と、凍結の plugin-naming-and-retention-policy に分けた | 直した。残りは確認か方針の裁定が要る |
| 2026-12-28 | 順 8 に one-minute-bars-starved-when-pairs-exceed-budget と price-fetch-has-no-total-time-limit を足した | 参照足の取得のレビューで見つかった。以前からの動きで、本番で起きた記録は無い |
| 2026-12-28 | 順 8 に deployed-strategy-never-evaluated-notice、順 10 に strategy-overlap-and-buy-hold-comparison を足した | 外部の記事を読んで本番と比べ、同じ問題が見つかった。重なりの数え方は配備世代に依るので rd-b6 の次に置く |
| 2026-12-28 | 順 8 に bridge-keeps-running-abandoned-requests を足した | 1 分足の取得の順番の設計レビューで見つかった。以前からの動きで、本番で起きた記録は確かめていない |
| 2026-12-28 | 順 8 に older-bars-never-backfilled-for-new-strategy を足し、deployed-strategy-never-evaluated-notice より先にした | 知らせる機能の下調べで、待っている原因が取得の側にあると分かった |
| 2026-12-28 | price-fetch-has-no-total-time-limit を見送りで外した | 利用者の裁定。取得元は同じ計算機にあり、起きた記録が無い |
| 2026-12-28 | 順 8 の 6 件 (1 分足の順番・起動の失敗の文・期限の送信・過去の足の補充・同じ足の重複・判定の状態の表示) を外した | 是正済み |
| 2026-12-28 | 順 9 から、再生で回避帯の足幅を無視する件を外した | 是正済み |
| 2026-12-28 | 順 9 から、欠けた 1 分足からの集計の件を外した | 見送り (利用者の了承)。割合が小さく、捨てると正しい足まで失う |
| 2026-12-28 | 順 9 から、参照系列の日足を市場の休みに合わせる件を外した | 是正済み |
| 2026-12-28 | 順 11 の先頭に confirm-screen-too-many-steps を足した | 利用者の報告。今も設定は変えられるので、機能と優先の高い不具合の後にする (利用者の指示)。初期設定も同じ確認画面を使うので、その直前に直す |
| 2026-12-28 | 順 10 に shadow-score-voided-by-one-missing-minute を足した | 本番の採点を数えて見つかった。週次の判定に要る標本が貯まりにくくなるので rd-b6 と一緒に設計する |
| 2026-12-29 | shadow-score-voided-by-one-missing-minute を終えて外した | 本番へ配備し、過去の採点 313 件をやり直した。rd-b6 の残りは観測の起点・評価と承認の結び付け |
| 2026-12-29 | 順 11 から confirm-screen-too-many-steps を完了として外した | 確認画面の選ぶ回数を減らし、rd-b6 の第 2 段 (週次の判定) と一緒に配備した。rd-b6 の残りは第 3 段で、要否から確かめる |
| 2026-12-29 | 順 8 の先頭に day-close-earlier-and-entry-cutoff を足した | 精算の時刻の spread が広く、早めると実測で改善する (利用者が実装を了承) |
| 2026-12-29 | 順 8 の先頭に reflection-missing-sl-tp を足した | 反省の材料の抜けで、誤った教訓が取引判断に渡っている (利用者が修正を了承) |
| 2026-12-29 | 順 10 の先頭に、履歴の再現 (backtest-history-snapshot-reproducibility) と、それを鍵に使う backtest-dedup-cache を移した | 評価の作り替えは前後の比較で確かめるので、先に同じ結果を再現できるほうが確実 (利用者が了承) |
| 2026-12-29 | 順 10 から、履歴の再現・backtest の使い回し・sandbox の事前検査・戦略の重なりを外した | 実装して閉じた |
| 2026-12-29 | 順 8 に limit-already-reached-at-placement を足した | EURUSD の売りの指値が、判断の間に届いて実質の成行になった (利用者が了承) |
| 2026-12-29 | 順 8 から limit-already-reached-at-placement を外した | 実装して閉じた |
| 2026-12-30 | shrink-size-to-leverage-cap を凍結で起票した (どの段にも載せない) | 設計とレビューまで行い、却下 221 件のうち置けるようになるのは 1 件だけで、改善の根拠も無い (利用者が了承) |
| 2026-12-30 | llm-text-simplified-kanji を順番の外で直して閉じた | ローカル LLM の反省と判断の理由に簡体字が混じる (利用者が了承) |
| 2026-12-30 | 順 10 から rd-b6-v2-identity-weekly-judgment を外して閉じ、rd-b12-auto-recovery-of-routine-failures を外して凍結した。次は順 6 の rd-b11 | rd-b6 の残りは実装済みか不要。rd-b12 の残り (承認後の自動のやり直し) は、承認 168 件・切替 129 件で要る例が無い (利用者が了承) |
| 2026-12-30 | 順 8 の codex-model-list-reaches-github を外した | 直して閉じた |
| 2026-12-30 | 順 6 の rd-b11-notice-and-current-state を外して凍結し、順 6 を済みにした。次は順 10 の先頭 (rd-b4) | 累積の警告が「今の障害」に出続ける所だけ直した。残りは本番で起きた記録が無いか、設定で無効 (利用者が了承) |
| 2026-12-30 | 順 10 から rd-b4-holdout-removal-full-period-floor を外して凍結した。次は rd-b5 | 標本を通貨ごとに見る所だけ直した。holdout は、代わりになる検査が無いので残す (利用者が了承) |
| 2026-12-30 | 順 10 から rd-b5-improve-material-opening を外して凍結した。次は improve-new-candidate-metric-reference-set-freeze | holdout を残すので、材料の全面の開放はやめた。隠した期間の成績を外し、戦略の中の計算を許す所だけ直した (利用者が了承) |
| 2026-12-30 | 順 10 から improve-new-candidate-metric-reference-set-freeze を外した。次は trade-decision-structured-reasons | 直す対象の指標が、コードにも正本にも無いので見送りで閉じた (利用者が了承) |
