# ハーネスによる運用の監理代行 — 設計

版: C0 (2026-12-23)。未承認。正本 `2026-12-05-agentic-fx-canonical-design.md` の §2.2・§4・§9.4・§13 に関わる。

## 0. 何を変えるか

afx の運用と監理を、claude / codex / opencode のどれかを**必要なときだけ呼んで**代行させる。
afx 本体は今までどおり単独で動き続け、最終承認は人が行う。

利用者の指定 (2026-12-23):

- 最終承認は利用者が行う。
- その他の運用と、稼働状況の確認はハーネスが行う。
- 指標・戦略を回すときは、最初の指示を利用者が出し、時間・回数などの制限の中の監理をハーネスが代行する。
- ハーネスを回し続ける必要はない。

困っていることは、画面・CLI・設定・通知が増えて人が管理しきれないことである。
したがって、この設計で入口を増やした分より、人が覚える入口を減らせなければ失敗とする (§9)。

### やらないこと

- 発注・SL 変更・決済・資金保護をハーネスに渡さない。
- 承認・却下・設定変更・本番の入替えを MCP に置かない。
- 常駐する監理 agent を作らない。
- 開発用の checkout と本番の checkout の分離は扱わない。必要だが、unit・`data/`・`plugins/` の場所を動かす別の設計になる。

## 1. 役割

| 担当 | すること | しないこと |
|---|---|---|
| 利用者 | 採用・却下、最初の指示 (目的・期限・回数)、戦略の停止・設定変更・入替えの承認 | 状態の見張り、結果の読み比べ |
| ハーネス (呼ばれたとき) | 稼働の確認、異常の切り分け、指示の範囲内の改善の監理、比較と推奨、承認の材料の準備 | 承認の代行、上限の変更 |
| afx (常時) | 価格の取得、保護、資金の制約、発注、定時の判断、**上限の強制**、異常の通知 | 目的の解釈 |

上限はハーネスの約束ではなく afx が守る。ハーネスが途中で閉じても、誤っても、上限は変わらない。

## 2. 今の事実

コードを読んで確かめた。

| 事実 | 影響 |
|---|---|
| 運用 API は UDS だけ。鍵は principal ごとで、scope が分かれている (`ops/contracts.py`)。`operator` に決定の権限は無い | 承認できない口は、今の仕組みで作れる |
| 鍵の file は同じ uid の process から読める。端末の確認は client 側だけにある | shell を使えるハーネスは、approver や bot の鍵で決定できてしまう (§6) |
| `afx plugin bless` は運用 API を通らず、鍵なしで承認が成立する。`disable`・`rollback` も同じ | 鍵だけを隠しても承認の境界にならない (§6) |
| 改善の job は memory にだけあり、再起動で消える。上限は 1 job 24 回・86,400 秒で、job をまたぐ上限は無い | 「指示の範囲内」を afx が守れない (§4) |
| 期限は次の回を始めるかの判定だけに使い、走行中の回は切らない | 期限を最大で 1 回分 (既定 3,600 秒 + 猶予) 過ぎうる |
| 今回だけの指示 (comment) は prompt に入るが、本文は保存されない | 後から「何を頼んだか」を読めない |
| 建玉ごとの SL/TP と保護の進み具合、週次評価の結果を返す API が無い | 今は DB を直接読んでいる |
| `floor_warning` は承認詳細の API・web・Discord に出ない | ハーネスの推奨も同じ警告を落とす |
| log と activity は、API でも生の行を返す | そのままハーネスへ渡せない (§5.3) |
| daemon の停止・hang を外から見張るものが無い。bot は API に届かないと終わるだけ | 呼ばれていない間の停止に誰も気づかない (§7) |
| MCP の処理 (`tools/mcp_shim.py`) と道具の登録 (`tools/registry.py`) が既にある。外部 library は使っていない | 依存を足さずに作れる |

## 3. 構成

```text
利用者 ── 会話 ──> claude / codex / opencode
                      │  手順書 (skill)
                      │  MCP (stdio)
                      v
                  afx mcp ── UDS・supervisor の鍵 ──> daemon の運用 API
                                                        │
利用者 <── Discord の承認カード ── bot ─────────────────┘
利用者 <── 停止の知らせ ── 見張りの timer (daemon の外)
```

- `afx mcp` は stdio の小さな server で、運用 API への薄い窓口である。DB・設定・`plugins/` を直接開かない。判断の規則を持たない。
- principal `supervisor` を足す。scope は status・events・approvals の読取、新しい `supervise.read`・`supervise.run`。`decide`・`operate`・`improve.run`・`local_guard`・生の `logs.read` は持たない。
- `operator` を使い回さない。operator は方針・課題の変更もでき、監査で人とハーネスを区別できないため。
- 監査には、使ったハーネスの名前 (`harness:claude|codex|opencode`) を申告値として残す。認可には使わない。

## 4. 指示 (mandate)

利用者の最初の指示を、afx が保存して強制する 1 件の記録にする。

| 項目 | 規則 |
|---|---|
| 目的 | 必須。1,000 字まで。今回だけの指示と同じ検査を通し、本文を保存する |
| 期限 | 必須。開始から 7 日以内 |
| 回数 | 必須。1〜24 回 |
| 同時 | 有効な指示は 1 件だけ |
| 24 時間の総回数 | 指示をまたいで 24 回まで。定期改善と、人が直接頼んだ改善は数えない |

**数え方**: 回を始める直前に、残り回数の確認と消費を 1 つの transaction で行う。途中で落ちた回も消費済みとし、戻さない。

**期限**: 期限を過ぎたら次の回を始めない。走行中の回は完走させる。このため最大で 1 回分だけ過ぎうることを、開始の応答に実際の時刻で示す。

**終わり方**: 回数を使い切った / 期限 / 連続 2 回の失敗 / 枠切れ / 中止、のどれか 1 つを記録する。終わった指示は再開しない。続けるには利用者の新しい指示が要る。

**再起動**: 記録は残るが、daemon は自動で続きを始めない。次に呼ばれたハーネスが、残りの範囲で続けるかを決める。

**ハーネスにできること**: 残りの範囲で、次の回への補足を変えながら続ける。例えば「出来高の指標は 3 回続けて床を割ったので、時間帯の仮説へ移る」。目的・期限・回数は変えられない。

**目的の優先**: 指示のある回では、保存済みの課題より目的を先に扱う。目的と無関係な古い課題を選んだ回は、結果に「目的外」と記録する。

**開始の承認**: 会話での利用者の指示で足りる。資金を動かさず、採用には別の承認があるため、承認カードは求めない。開始と終了は Discord に 1 行ずつ通知するので、頼んでいない開始に気づける。

## 5. MCP の道具

### 5.1 一覧

| 道具 | 種類 | 返すもの・すること |
|---|---|---|
| `afx_health` | 読む | 稼働、データの状態、口座記録、直近の判断、**今の**障害と過去の障害、次にすべきこと |
| `afx_positions` | 読む | 建玉と待機中の注文ごとの SL/TP、保護がどの足まで進んだか、結果不明の有無 |
| `afx_incidents` | 読む | 指定した時間内の異常を種類ごとにまとめたもの。生の log は返さない |
| `afx_strategies` | 読む | 配備中の戦略ごとの前方成績、週次評価のラベル、直近の再評価 |
| `afx_approvals` | 読む | 承認待ちの一覧か 1 件の材料。床割れ・規則違い・期間違いの警告を必ず含む |
| `afx_improve_status` | 読む | 指示の残り、各回の結果と失敗の理由 |
| `afx_improve_run` | 頼む | 新しい指示で開始するか、有効な指示の続きを n 回走らせる |
| `afx_improve_stop` | 頼む | 指示を終える。走行中の回は完走する |

8 個を上限とし、足すときは 1 つ減らすか、この設計を改める。

### 5.2 置かない道具

承認・却下、戦略の停止、設定・方針の変更、履歴の取込み、入替え、kill switch、発注に関わるすべて。
戦略の停止は安全側の操作だが、利用者が会話で明示したときに、ハーネスが既存の CLI (`afx plugin disable`) を使う。MCP に置くと、推奨と実行の間の利用者の一言が抜けやすい。

### 5.3 返す内容の規則

- 応答は 1 回 32 KiB まで。超えたら件数と、絞り込み方を返す。黙って切らない。
- 秘密の伏せ字を通す。生の log・activity・設定・path・鍵の名前は返さない。
- 読めない値は「不明」と返し、正常に見せない。取得時刻を必ず付ける。
- 改善 agent が書いた文 (要約・仮説・申告) は、`untrusted_text` として機械の記録と分けて返す。ニュースの本文は返さない。
- 金額と成績は、使うハーネスの提供元へ送られる。これは今の開発の session と同じで、導入時に一度明示する。

### 5.4 holdout の扱い

今の改善ループは holdout の数値を改善 agent に見せない。ハーネスは承認の材料で holdout を読むので、補足に書けば遮断を破る。
B4・B5 で holdout を廃止するまで、次を守る。

- `afx_improve_status` は holdout の数値を返さず、段と合否だけを返す。
- 補足と目的に、小数・百分率・期間の端点が含まれていたら afx が拒否する。
- 言葉での漏れ (「直近で落ちた」など) は機械では防げない。手順書で禁じ、残る危険として記録する。

## 6. 承認の境界

### 6.1 正直な現状

同じ利用者の権限で shell を使えるハーネスは、鍵を読む、bot の鍵を使う、`bless` を打つ、DB を書く、のどれでも承認に届く。
MCP に承認を置かないことは、うっかりを防ぐが、境界にはならない。今の開発の session も同じ状態である。

想定する危険は、悪意ではなく、行き過ぎと取り違え、そして読んだ文に誘導されることである。

### 6.2 二つの使い方

| | 運用の session | 開発の session |
|---|---|---|
| 目的 | 監理の代行 | コードの変更と入替え |
| 起動 | `afx harness <claude\|codex\|opencode>` | 今までどおり |
| 届くもの | MCP の 8 個。repository は読取だけ | すべて |
| 届かないもの | 鍵の dir (supervisor 以外)、`data/` への書込み、`plugins/`、`config/`、`.env` | なし。会話での承認と記録に頼る |

運用の session は、既存の Landlock の部品で鍵と DB への経路を塞いで起動する。Landlock は socket への接続を仲介しないが、運用 API は鍵が無ければ決定を受け付けない。
systemd の user bus など、同じ uid の別の daemon に頼んで外へ出る経路も塞ぐ必要がある。ここは実 kernel での確認が要り、塞げなければ「境界」と呼ばない。

### 6.3 気づける仕組み

境界ができる前から、次を入れる。

- すべての決定 (`bless` を含む) を、決定した経路つきで Discord に通知する。利用者がしていない承認に気づける。
- `bless` に端末の確認を足し、確認を省略できないようにする。

## 7. 呼ばれていない間

常駐しない以上、異常に最初に気づくのは afx の側でなければならない。

- daemon の外に、5 分ごとの見張りを systemd の user timer で置く。daemon が動いていない、API が応答しない、tick が 10 分以上進まない、のどれかで Discord の webhook へ 1 回知らせ、直ったら 1 回知らせる。
- 見張りは再起動・修復をしない。
- bot が一時的な拒否で終わったままになる不具合を先に直す。
- 通知には、状況の 1 行と「ハーネスで『afx の状態を見て』と頼む」だけを書く。
- 機械の電源断は、同じ機械の見張りでは分からない。残る穴とする。

## 8. 手順書 (skill)

正本は repository の `harness/skills/` に置き、3 つのハーネスで同じ文を使う。

| 手順書 | 中身 |
|---|---|
| `afx-check` | 状態を見る順番、正常の見分け方、異常の種類ごとの次の一手、利用者に戻す条件 |
| `afx-improve` | 指示の聞き取り (目的・期限・回数が揃うまで始めない)、回ごとの見直し、早めに終える条件、終わりの報告の形 |
| `afx-review` | 承認の材料の読み方、床・取引数・前回との条件の違いの確認、推奨の書き方。最後は必ず利用者の承認で終える |

- 配る形は、claude では plugin (MCP + skill)、codex と opencode では MCP の登録と skill の配置とする。登録は手順書の 1 節で済ませ、専用のウィザードは作らない。
- 手順書に数値の閾値を書かない。閾値は afx が応答で返す。二重管理を避けるため。

## 9. 進め方と、成功の測り方

| 段 | 内容 | 終わりの条件 |
|---|---|---|
| 0 | チケットの仕分けを反映する (付録 A)。文書だけ | 利用者の承認どおりに状態が揃う |
| 1 | 承認画面の床割れの警告、bot の終了、見張り、決定の通知、`bless` の端末確認。読む道具 6 個と `afx-check`・`afx-review` | 12-23 の夜に行った確認と戦略の比較を、DB を直接開かずに行える |
| 2 | 指示の記録と強制、頼む道具 2 個、`afx-improve`、失敗の理由の是正 | ハーネスを途中で閉じても上限を超えず、次の session が続きを説明できる |
| 3 | 運用の session の隔離 (§6.2) | 運用の session から承認・DB の書込みに届かないことを実測で示す |

段ごとに、配備の承認を別に取る。
段 3 が済むまで、利用者のいない長時間の監理には使わない。利用者が会話に居る監理は、段 2 から使ってよい。

段 1 と 2 で増えるコードは 1,500 行以内を目安とする (test を除く)。超えそうなら止めて見直す。

段 2 の配備から 4 週間で、次を見る。

- 利用者が直接打った afx の命令の種類。目標は、承認と初回の指示を除いて 0。
- 未完了のチケットの数 (12-23 は 107 件)。増えていたら、この形も管理しきれていない。
- 監理の途中で利用者に戻した回数と、その理由。

## 10. 画面と CLI の仕分け

「凍結」は、動くまま残し、機能を足さない。直すのは資金・秘密・隔離に関わる不具合だけとする。

| 対象 | 扱い | 理由 |
|---|---|---|
| Discord の承認カードと通知 | 残す | 最終承認の場所。直近 1 か月の決定 32 件のうち 31 件が bot 経由 |
| `afx ctl` の status・approval・jobs・improve・policy | 残す | ハーネスが使えないときの予備 |
| `afx plugin`・`history`・`keys`・`check`・`status` | 残す | 保守と復旧 |
| web の閲覧 | 凍結 | 図での確認には役立つ |
| web からの書込み | 凍結 | 既定で無効のまま広げない |
| `afx init`・`afx ops`・`afx news`・補完 | 凍結 | 使い手は当面、利用者だけ |
| 引数なしの `afx` の対話 shell | やめる | 既に廃止予定。約 840 行 |
| `afx ctl ask` | やめる候補 | 同じ問いをハーネスに聞ける。取引判断と実行枠を取り合わなくなる |

やめるものは、段 2 の後に別の変更として消す。先に消さない。

## 11. 正本の変更

承認の後、実装と同じ commit で直す。

- §2.2「人の承認は代行不可」は維持する。運用の session と開発の session の区別を足す。
- §4 の入口の表を、「ハーネスに頼む」と「Discord で承認する」を中心に縮める。
- §9.4 の自動 disable は、裁定 1 に従う。
- §13 に principal `supervisor`、指示、見張りを足す。

## 12. 裁定が要ること

| # | 問い | 推奨 | 理由 |
|---|---|---|---|
| 1 | 週次で不合格の戦略を、自動で止めるか、停止を提案して承認を待つか | 提案して待つ | 最終承認は利用者という指定に合う。待つ間も資金の制約は効く。正本 §9.4 の変更になる |
| 2 | 隔離 (段 3) の前に、改善の監理 (段 2) を使ってよいか | 利用者が会話に居るときだけ使う | 今の開発の session より危険は増えない。無人の利用だけを段 3 まで待つ |
| 3 | 仕分け (付録 A) のとおり、43 件を凍結し 5 件を閉じてよいか | よい | 凍結は `見送り` ではなく、印を付けて open に残す。一覧の先頭から外れる |

## 13. 変更履歴

| 日付 | 版 | 変更 | 理由 |
|---|---|---|---|
| 2026-12-23 | C0 | 新規 | 運用と開発が同じ session に集まり、利用者が管理しきれなくなったため |

## 付録 A. 未完了チケットの仕分け (107 件)

### 段 1・2 で直す — 5 件

| チケット | 理由 |
|---|---|
| `approval-views-omit-floor-warning` | 承認の材料から警告が落ちる。ハーネスの推奨も同じ材料を読むので最初に直す |
| `bot-exits-on-transient-api-rejection` | 呼ばれていない間の異常は通知だけが頼り。bot が止まったままになるのを先に直す |
| `seed-priority` | 利用者の指示より古い課題が選ばれる。「初回の指示」が効く前提に反する |
| `legacy-e2e-diag` | codex の失敗の本当の理由が読めないと、監理で原因を見分けられない |
| `trade-timeout-on-startup` | 停止による打ち切りと本物の時間切れが区別できず、稼働の診断を誤らせる |

### 段 1・2 の設計に吸収する — 5 件

| チケット | 理由 |
|---|---|
| `improve-runner-choice` | 指示の中で backend / model を選ぶ口として入れる |
| `rd-b11-notice-and-current-state` | 「今の障害」と「過去の障害」の区別 (C25) を MCP の稼働状況の土台にする。画面の部分は凍結 |
| `rd-x-plugin-deploy` | 指標の更新後の再ロックなどは、専用の画面でなく手順書で扱う。収束の不具合だけコードで直す |
| `pine-script-to-plugin` | 変換はハーネスが行い、人の候補置き場へ置く手順で足りる見込み。変換器は作らない |
| `weekly-plugin-inventory-notice` | 週次の確定は本番で動いている (5 週分)。残る「停止の提案」の通知は、短い 1 行と監理の手順書に分ける |

### 続ける (先) — 10 件

| チケット | 理由 |
|---|---|
| `close-retry-failure-skips-protection` | 資金保護。同じ tick の建玉の保護が飛ぶ |
| `gate-pytest-dev-writable-and-ldso-exec` | 隔離。生成コードの検査の穴 |
| `cross-cutting-invariant-review` | 資金・隔離・秘密・状態の横断の確認 |
| `rd-b12-auto-recovery-of-routine-failures` | C14 (走行中の改善の回収) と C22 (一時失敗の再試行) は無人運転の前提。C21 は B6 の後 |
| `rd-x-secret-redaction` | 秘密。ハーネスへ渡す読取の伏せ字にも効く |
| `improve-handler-unexpected-exception-text-reaches-agent` | 秘密。想定外の例外の文面が agent に届く |
| `account-snapshot-future-ts-treated-fresh` | 資金保護。時計が戻ると古い口座値を新鮮と扱う |
| `backtest-rpc-timeout-does-not-stop-parent-work` | 時間の上限を過ぎても処理が残る。「制限内」の前提に反する |
| `backtest-tmp-state-leaks-and-tmp-quota` | /tmp の枯渇で改善と本番が止まる |
| `history-sync-tail-short-session` | 年末年始の短縮取引でも起こりうる |

### 続ける (後) — 14 件

| チケット | 理由 |
|---|---|
| `rd-x-real-spread` | 裁定済み (先に記録)。約定と資金制約の正しさ |
| `replay-econ-band-ignores-bar-width` | 評価の正しさ |
| `backtest-avg-r-currency-mismatch` | 評価の正しさ |
| `backtest-aggregates-partial-minute-bars` | 評価の正しさ |
| `reference-daily-session-completeness` | 評価の正しさ |
| `backtest-worker-cpu-budget-shrinks-with-timeframe` | 評価の正しさ。短い足だけ予算不足で落ちる |
| `ohlcv-cache-retention-cutoff-fixed-at-start` | 再起動しないと保持期間が進まない |
| `rlimit-nproc-per-uid-does-not-bound-worker` | 隔離 |
| `escape-probe-manual-measurement` | 隔離。人手での実測が要る |
| `ops-keys-orphan-secret-temp-after-hard-crash` | 秘密。承認者の鍵の移設と同じ部品 |
| `tracked-files-contain-author-home-path` | 公開リポジトリに個人のパスが残る |
| `rd-b13-evidence-retention-backup` | 証跡と復元 |
| `activity-log-grows-without-rotation` | 長期運転の資源 |
| `paper-starting-balance-cashflow-history` | 会計の記録 |

### 続ける (評価と改善の作り替え。段 2 の後) — 8 件

| チケット | 理由 |
|---|---|
| `backtest-history-snapshot-reproducibility` | 再現性。B4・B6 と同じ設計で扱う |
| `backtest-dedup-cache` | 同じ評価で予算を使わない。上の再現性の後 |
| `rd-b6-v2-identity-weekly-judgment` | 戦略の比較の土台。ハーネスの入口ができてから |
| `rd-b4-holdout-removal-full-period-floor` | 評価の区間。B6 の後 |
| `rd-b5-improve-material-opening` | 改善の材料。B4 の後 |
| `rd-x-improve-tool-responses` | 改善の質 |
| `rd-x-sandbox-false-reject` | 改善の質 |
| `improve-new-candidate-metric-reference-set-freeze` | 改善の質の指標 |

### test の整理 (`rd-x-test-infra` にまとめる) — 10 件

| チケット | 理由 |
|---|---|
| `scheduler-tick-watchdog-health-check-test-fails` | 赤い test |
| `plugin-inherited-filter-test-hits-fingerprint-selftest-first` | 赤い test |
| `mission-worker-improve-rpc-frame-test-fails` | 赤い test |
| `opencode-subreaper-real-cli-test-red` | 赤い test |
| `worker-runner-cleanup-tests-fail-in-long-batch` | 順序依存 |
| `test-fetchers-leaks-fake-httpx-get` | 順序依存 |
| `improve-e2e-canary-matches-clock` | 時刻で落ちる test |
| `first-run-acceptance-doc-quotes-drift` | 赤い test。手順書の逐語照合をやめる案もある |
| `rd-x-test-infra` | 上の 8 件をここへまとめる |
| `test-suite-parallel-run` | 判定の時間 |

### 裁定待ち (§12 の 1) — 1 件

| チケット | 理由 |
|---|---|
| `rd-b7-auto-disable` | 正本は「不合格版の自動 disable」。監理が停止を提案し利用者が承認する形にするなら不要になる |

### 確かめて閉じる — 6 件

| チケット | 理由 |
|---|---|
| `signal-mission-max-turns-failures` | 12-15 以降の手数切れは 0 件 (signal 起動 36 本) |
| `cancel-stall-in-cancelling-state` | 12-23 の配備で CANCELLING を回収するようにした |
| `strategy-attribution-and-shadow-evaluation` | 戦略別の採点と週次の確定は本番で動いている。残りが無いかだけ確かめる |
| `weekly-improve-rebacktests-deployed-strategies` | 同上 |
| `legacy-e2e-ttl` | モデルの構成が変わった。今も起きるか確かめる |
| `legacy-oc-websearch-ssl` | 間欠の外部要因。最近の記録で起きているか確かめる |

### 見送りで閉じる — 5 件

| チケット | 理由 |
|---|---|
| `improve-catchup-runs-at-startup` | 正本 §8.1 で仕様と決まっている |
| `improve-daily-params-weekly-algorithm` | 正本 §8.1 で「別の自動 loop として追加しない」と決まっている |
| `legacy-t9b-go-not-sent-parent-runaway` | わざと壊したコードでだけ起きる |
| `legacy-oc-resume-discard` | 1 度も通っていない経路の確認だけが残る |
| `legacy-2026-08-23-e-11-m3-m7` | 旧設計書との差の裁定。旧設計書は規範でなくなった |

### 凍結 — 43 件

| チケット | 理由 |
|---|---|
| `afx-init-reset-builtin` | 初期設定 |
| `cli-datetime-input-in-display-timezone` | CLI の使い勝手 |
| `first-start-check-times-out-on-model-download` | 初期設定 |
| `init-migration-only-shows-step9-text` | 初期設定 |
| `init-news-source-remove-on-revisit` | 初期設定 |
| `init-on-broken-state-leaves-setup-marker` | 初期設定 |
| `news-cli-distinguish-permission-from-missing-db` | CLI の使い勝手 |
| `old-afx-unit-restarts-on-exit-78` | 初期設定。本番の unit が該当しないことだけ先に確かめる |
| `ops-probe-child-env-drops-xdg-config-home` | 初期設定 |
| `wizard-codex-model-list-fetch-failed` | 初期設定 |
| `wizard-script-conventions-and-selection-ui` | 初期設定 |
| `wizard-stage4-menu-per-role` | 初期設定 |
| `afx-status-next-step-duplicated-on-schema-mismatch` | CLI の使い勝手 |
| `runner-trade-backend-error-wording-mismatch` | 文言 |
| `web-approval-detail-budget-review` | web |
| `web-decision-close-vs-hold-r-compare` | web。必要なら比較の道具で返す |
| `web-https-for-writes` | web からの書込みを広げない |
| `web-price-chart-overlays` | web |
| `mt5-import-window-before-data-start` | 初回取込 |
| `time-repair-generalize-beyond-known-fingerprint` | 他の利用者向け |
| `bridge-expose-margin-mode` | live 向け |
| `live-kill-switch-unified-release` | live 向け |
| `pair-rules-vs-data-availability` | 複数ペアに広げるとき |
| `scheduler-bars-per-tick-memo` | 複数ペアに広げるとき |
| `signal-maintenance-offload-worker` | 性能。困っていない |
| `per-strategy-virtual-books` | 大きな機能追加 |
| `trade-cron-hybrid-mode` | 大きな機能追加 |
| `rd-x-config-reload` | 設定変更は承認つきの再起動で足りる |
| `rd-x-decision-watermark` | signal の起動の作り替え |
| `intent-evidence-timeframe-gate` | 判断の質。実害の記録が無い |
| `indicator-reference-oracle-gate` | 採用は利用者が承認する |
| `rd-x-maintenance-refactor` | 動作は変わらない |
| `live-storage-source-mapping-scattered` | 動作は変わらない |
| `loader-double-read-hash` | 動作は変わらない |
| `opencode-node-modules-copytree` | 性能。困っていない |
| `improve-admission-hashes-cli-every-mission` | 性能。困っていない |
| `improve-gpt6-models-fail-isolated-selftest` | 今のモデルでは動く |
| `seccomp-chmod-eperm-breaks-codex-rollout` | codex の記録の書込みだけ |
| `history-audit-work-root-guarded-misreported` | 理由の文言 |
| `missions-finished-at-is-logical` | 所要時間の表示が短く出る |
| `backtest-scheduler-log-leak` | ログの雑音 |
| `graceful-stop-waits-mission` | 改善の走行中だけ。入替えの手順書で走行中を避ける |
| `code-reuse-and-symbol-search` | 開発の道具 |
