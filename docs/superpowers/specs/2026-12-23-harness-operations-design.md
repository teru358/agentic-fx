# ハーネスによる運用の監理代行 — 設計

版: C4 (2026-12-24)。C2 を 2026-12-24 に利用者が承認 (裁定 1〜4 は推奨どおり)。正本 `2026-12-05-agentic-fx-canonical-design.md` の §2.2・§4・§9.4・§13 に関わる。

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
| 期限は次の回を始めるかの判定だけに使い、走行中の回は切らない。1 回目は期限を見ない | 期限を 1 回分過ぎうる。1 回目が定期改善を待つと、待ち時間も加わる |
| 今回だけの指示 (comment) は prompt に入るが、本文は保存されない | 後から「何を頼んだか」を読めない |
| 建玉ごとの SL/TP と保護の進み具合、週次評価の結果を返す API が無い | 今は DB を直接読んでいる |
| `floor_warning` は承認詳細の API・web・Discord に出ない | ハーネスの推奨も同じ警告を落とす |
| log と activity は、API でも生の行を返す | そのままハーネスへ渡せない (§5.3) |
| daemon の中では、scheduler と watchdog が互いの死亡と watchdog・supervisor の停滞を見張り、異常なら終了して systemd が再起動する。scheduler が生きたまま固まる場合と、再起動しない終了 (75・76・78) は拾えない | 呼ばれていない間に、保護が止まったまま気づけない場合が残る (§7) |
| MCP の処理 (`tools/mcp_shim.py`) と道具の登録 (`tools/registry.py`) が既にある。既にある依存 (`jsonschema`) だけを使う | 新しい依存を足さずに作れる |

## 3. 構成

```text
利用者 ── 会話 ──> claude / codex / opencode
                      │  手順書 (skill)
                      │  MCP (stdio)
                      v
                  afx mcp ── UDS・supervisor の鍵 ──> daemon の運用 API
                                                        │
利用者 <── Discord の承認カード ── bot ─────────────────┘
利用者 <── 停止の知らせ ── systemd の失敗時の処理 (daemon の外)
```

- `afx mcp` は stdio の小さな server で、運用 API への薄い窓口である。DB・設定・`plugins/` を直接開かない。判断の規則を持たない。
- principal `supervisor` を足す。scope は status・events・approvals の読取、新しい `supervise.read`・`supervise.run`。`decide`・`operate`・`improve.run`・`local_guard`・生の `logs.read` は持たない。
- `operator` を使い回さない。operator は方針・課題の変更もでき、監査で人とハーネスを区別できないため。
- 監査には、使ったハーネスの名前 (`harness:claude|codex|opencode`) を申告値として残す。認可には使わない。

## 4. 指示 (mandate)

利用者の最初の指示を、afx が保存して強制する 1 件の記録にする。

| 項目 | 規則 |
|---|---|
| 目的 | 必須。1,000 字まで |
| 期限 | 必須。開始から 7 日以内 |
| 回数 | 必須。1〜24 回 |
| 有効な指示 | 同時に 1 件だけ |
| 24 時間の総回数 | 24 回まで。直近 24 時間に手動で始まった改善を、経路 (監理・CLI・web) を問わず数える。超えたら監理からの開始だけを断る |

### 4.1 記録と状態

指示の表と、回の表 (指示・予約時刻・mission・結果・失敗の種類・補足) の 2 つを持つ。新しい実行の仕組みは作らず、回の実行は既存の改善の繰り返しに任せる。

- 指示の作成・回の予約・回数の消費・中止は、同じ transaction の規則を通る 1 つの関数に置く。
- 改善の実行権は、監理・CLI・web・定期改善で共通の 1 つとする。走行中の回が終わるまで離さない。中止した直後に新しい指示を作っても、前の回が終わるまで始まらない。
- 定期改善の時刻が来たら、監理は次の回を譲る。
- 回数は始める前に消費し、途中で落ちても戻さない。
- 連続の失敗は回の表から数える。daemon の停止で終わりが記録されていない回は、起動時に「中断」とし、失敗に数える。

### 4.2 再送

監理の全体で 1 つの通し番号を持つ。指示が 1 件も無くても、終わった後も残り、指示か回の状態が変わるたびに増える。
開始・継続・中止の依頼は「最後に見た番号」を必ず添える。番号の照合・更新と、指示や回の作成は同じ transaction で行い、違っていれば afx は何もせず今の状態を返す。
応答が失われてハーネスが同じ依頼を送り直しても、二重に走らない。

### 4.3 時刻

- 期限は 1 回目も含め、実行権を取った後に確かめる。走行中の回は完走させるので、過ぎうるのは最大で 1 回分である。開始の応答に、遅くとも終わる時刻を示す。
- 期限は UTC で保存し、動いている間は経過時間でも数えて、早いほうで切る。
- 時計が、記録にある最後の時刻より前へ戻っていたら、新しい回を断る。

### 4.4 終わりと再開

終わり方は、使い切り / 期限 / 連続 2 回の失敗 / 枠切れ / 中止のどれか 1 つ。終わった指示は再開しない。
daemon が再起動しても、自動では続きを始めない。次に呼ばれたハーネスが、残りの範囲で続けるかを決める。

ハーネスは、残りの範囲で次の回への補足を変えられる。例えば「出来高の指標は 3 回続けて床を割ったので、時間帯の仮説へ移る」。目的・期限・回数は変えられない。
指示のある回では、保存済みの課題より目的を先に扱う。

### 4.5 文の扱い

目的と補足は DB に残り、改善 agent の prompt に入る。保存の前に秘密の検査を通し、当たれば断る。保存期間は、その回の mission の記録と同じにする。

### 4.6 守れないこと

afx は、利用者が本当に指示したかを確かめられない。24 回の上限は負荷の上限であり、人の指示の証明ではない。
終わった後にハーネスが勝手に新しい指示を作ることは、手順書で禁じ、開始の通知で気づけるようにする。失うのは LLM の枠と計算時間で、資金と配備には届かない (裁定 2)。

## 5. MCP の道具

### 5.1 一覧

| 道具 | 段 | 返すもの・すること |
|---|---|---|
| `afx_health` | 1 | 稼働、データの状態、口座記録、直近の判断、**今の**障害、指定した時間内の異常を種類ごとにまとめたもの |
| `afx_positions` | 1 | 建玉と待機中の注文ごとの SL/TP、保護がどの足まで進んだか、結果不明の有無 |
| `afx_strategies` | 1 | 配備中の戦略ごとの前方成績、週次評価のラベル、直近の再評価 |
| `afx_approvals` | 1 | 承認待ちの一覧か 1 件の材料。床割れ・規則違いの警告を必ず含む。期間の違いは警告にせず、詳細の `reevaluation.period` で見る |
| `afx_improve_status` | 2 | 指示の残り、各回の結果と失敗の理由 |
| `afx_improve_run` | 2 | 新しい指示で開始するか、有効な指示の続きを n 回走らせる |
| `afx_improve_stop` | 2 | 指示を終える。走行中の回は完走する |
| `afx_propose_stop` | 2 | 戦略の停止の提案を作る。止めるのは、利用者が Discord で押したとき |

8 個を上限とし、足すときは 1 つ減らすか、この設計を改める。

### 5.2 置かない道具

承認・却下、戦略の停止そのもの、設定・方針の変更、履歴の取込み、入替え、kill switch、発注に関わるすべて。

停止の提案は、承認依頼と同じ列に「止める / 続ける」のカードとして出す。対象は、戦略の内容の hash と配備の世代で固定し、待つ間に入れ替わっていたら無効にする。
段 2 までと、開発の session では、利用者が会話で明示したときに既存の `afx plugin disable` を使う。

### 5.3 返す内容の規則

- 応答は 1 回 32 KiB まで。超えたら件数と、絞り込み方を返す。黙って切らない。
- 秘密の伏せ字を通す。生の log・activity・設定・path・鍵の名前は返さない。
- 読めない値は「不明」と返し、正常に見せない。取得時刻を必ず付ける。
- 改善 agent が書いた文 (要約・仮説・申告) は、`untrusted_text` として機械の記録と分けて返す。ニュースの本文は返さない。
- 金額と成績は、使うハーネスの提供元へ送られる。これは今の開発の session と同じで、導入時に一度明示する。

### 5.4 holdout の扱い

今の改善ループは、holdout の数値を改善 agent に見せない。監理が入ると、承認の材料で holdout を読んだハーネスが次の探索を選ぶので、数値を書かなくても評価の情報が探索へ戻る。
文の検査ではこれを防げないので、防げるとは書かない。

- `afx_improve_status` は、holdout の数値を返さず、段と合否だけを返す。
- 手順書では、承認の準備と改善の監理を同じ session で行わない。
- それでも残る偏りは、B4 で holdout を廃止するまで受け入れる。監理つきの指示から出た候補には、承認の材料にその旨を示す。

## 6. 承認の境界

### 6.1 正直な現状

同じ利用者の権限で shell を使えるハーネスは、鍵を読む、bot の鍵を使う、`bless` を打つ、DB を書く、のどれでも承認に届く。
MCP に承認を置かないことは、うっかりを防ぐが、境界にはならない。今の開発の session も同じ状態である。

想定する危険は、悪意ではなく、行き過ぎと取り違え、そして読んだ文に誘導されることである。

### 6.2 二つの使い方

| | 運用の session | 開発の session |
|---|---|---|
| 目的 | 監理の代行 | コードの変更と入替え |
| 起動 | 専用の起動の命令 | 今までどおり |
| 届くもの | MCP の 8 個。repository は読取だけ | すべて |
| 届かないもの | supervisor 以外の鍵、`data/`・`plugins/`・`config/`・`.env` | なし。会話での承認と記録に頼る |

運用の session の隔離は、別の設計書で扱う。少なくとも次の経路を 1 つずつ実測で塞ぎ、塞げないものが残れば「境界」と呼ばない。

- 同じ uid の process への操作、起動時に引き継ぐ file descriptor と環境変数
- 運用 API・session bus・`systemd --user`・tmux / screen などの socket
- ハーネス自身の設定・hook・別の MCP・plugin
- git の hook・外部の補助命令・認証

`tools`・`runners` にある改善 worker の隔離を土台にできるかも、そこで決める。

### 6.3 気づける仕組み

境界ができる前から、次を入れる。

- すべての決定 (`bless` を含む) を、決定した経路つきで Discord に通知する。利用者がしていない承認に気づける。
- `bless` に端末の確認を足し、確認を省略できないようにする。

## 7. 呼ばれていない間

常駐しない以上、異常に最初に対処し、知らせるのは afx の側でなければならない。新しい監視の process は作らず、daemon の中の見張りと systemd の機能を使う。

- **固まったとき**: daemon の中の watchdog が、scheduler の「死亡」に加えて「10 分進んでいない」を見る。scheduler は処理の 1 段 (保護、取得、戦略 1 本の評価など) が終わるたびに進みを記録する。止まっていれば既存の致命的エラーの経路で終了し、systemd が再起動して保護を再開させる。市場の価格ではなく処理の進みで数えるので、閉場中も誤らない。
- systemd の `WatchdogSec` は使わない。`NotifyAccess` を開ける必要があり、改善の隔離の受付検査 (`core/unit_admission.py`) が `none` を要求しているためである。process 全体が固まり watchdog も動かない場合は拾えない。残る穴とする。
- **再起動で直らないとき**: 途中の再起動では知らせず (`RestartMode=direct`)、再起動しない終了 (75・76・78) と、30 分に 20 回の再起動を超えて止まったときだけ、unit の失敗時の処理 (`OnFailure`) から Discord の webhook へ 1 回知らせる。人が止めて後始末が時間内に終われば失敗にならず、知らせない。停止の待ちが時間切れになると、手で止めても失敗になり知らせが出る (後始末が終わらなかったのは事実)。
- **異常終了から戻ったとき**: 次の起動で「異常終了の後に再開した」と知らせる。人の停止要求で止まり、致命的エラーが無ければ、停止の待ちが時間切れでもこの知らせは出さない。同じ知らせは 1 時間に 1 回までとし、間の回数を添える。
- unit に関わるものは、使い捨ての unit で実際に固める・落とす・止める試験をしてから本番の unit に入れる。段ごとの所要時間も先に測る。周の間隔は、12-08 以降の約 14,700 周で、閉場などをまたぐ 2 回を除きすべて 75 秒以内だった (取得の記録から)。
- bot が一時的な拒否で終わったままになる不具合を先に直す。
- 通知には、状況の 1 行と「ハーネスで『afx の状態を見て』と頼む」だけを書く。
- webhook へ送れないときと、機械の電源断は知らせられない。残る穴とする。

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
| 1 | 承認画面の床割れの警告、bot の終了、停滞の検出と失敗の知らせ、決定の通知、`bless` の端末確認。読む道具 4 個と `afx-check`・`afx-review` | 12-23 の夜に行った確認と戦略の比較を、DB を直接開かずに行える |
| 2 | 指示の記録と強制、残りの道具 4 個、停止の提案のカード、`afx-improve`、失敗の理由の是正 | ハーネスを途中で閉じても上限を超えず、次の session が続きを説明できる |
| 3 | 運用の session の隔離 (§6.2、別の設計書) | 運用の session から承認・DB の書込みに届かないことを実測で示す |

段ごとに、配備の承認を別に取る。
段 2 と段 3 の間の使い方は裁定 3 に従う。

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
- §8.1 に指示の記録と、改善の実行権の共通化を足す。
- §8.2 に、監理が入る間の holdout の扱い (§5.4) を足す。
- §10.3 に、`bless` の端末確認と停止の提案を足す。
- §13 に principal `supervisor`、停滞の検出と失敗の知らせを足す。
- §15.1 に指示の表を足す。

## 12. 裁定が要ること

| # | 問い | 推奨 | 理由と、反対の見方 |
|---|---|---|---|
| 1 | 週次で不合格の戦略を、自動で止めるか、停止を提案して承認を待つか | 提案して待つ。返事が無ければ週次で出し直す | 最終承認は利用者という指定に合う。待つ間は新規の注文が続くが、paper であり資金の制約も効く。live にするときは決め直す。正本 §9.4 の変更になる |
| 2 | 改善の開始は、会話での指示だけでよいか、Discord の確認も要るか | 会話だけでよい。開始は通知する | 失うのは LLM の枠と時間だけ。確認を足せば勝手な開始は防げるが、毎回 1 手間増える |
| 3 | 隔離 (段 3) の前に、改善の監理 (段 2) を使ってよいか | 利用者が会話に居るときだけ使う | 今の開発の session より届く範囲は増えない。ただし、同席していても承認を技術で守れてはいない。レビューは、隔離を先にするか、この状態を承知で使うと決めるよう求めた |
| 4 | 付録 A のとおり、40 件を凍結し 5 件を見送りで閉じてよいか | よい | 凍結は open のまま印を付け、一覧の先頭から外す。今の使い方 (paper・1 ペア) で要る、資金保護・隔離・秘密・無人運転の是正は凍結しない。live や複数ペアに広げるときは見直す |

## 13. 変更履歴

| 日付 | 版 | 変更 | 理由 |
|---|---|---|---|
| 2026-12-23 | C0 | 新規 | 運用と開発が同じ session に集まり、利用者が管理しきれなくなったため |
| 2026-12-23 | C1 | 指示の記録・再送・時刻の規則を定めた。見張りの timer をやめて systemd の機能にした。数値の表記検査をやめた。停止の提案を足した。隔離を別の設計書に分けた。凍結から 2 件を外した | レビュー 1 周目。daemon の中の見張りを見落としていた |
| 2026-12-23 | C2 | 送り直しの照合を監理全体の通し番号にした。生存の知らせを処理の段ごとにし、再起動と通知の条件を定めた。凍結から 1 件を外した | レビュー 2 周目 |
| 2026-12-24 | C3 | 固まったときの検出を `WatchdogSec` から daemon の中の見張りに変えた。利用者から見た動きは同じ | 改善の隔離が `Type=exec`・`NotifyAccess=none` を前提にしており、緩められない |
| 2026-12-24 | C4 | 実装に合わせた。期間の違いは詳細で見る。監理の読取の枠は接続の上限に合わせて絞る。閉場中の口座記録の古さは今の障害に数えない。systemd 254 未満では失敗の知らせを置かない | 実装して分かったこと |
| 2026-12-29 | C5 | 本文は変えていない。回数の上限の撤廃は正本 §8.1 | 手動の改善の上限をなくした |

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

### 続ける (後) — 17 件

| チケット | 理由 |
|---|---|
| `signal-maintenance-offload-worker` | 戦略の評価が長いと、同じ周の保護が遅れる。段 1 の実測で要るかを決める |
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
| `loader-double-read-hash` | 読取りの間に file が変わると、2 つの hash が別の内容を指しうる |
| `graceful-stop-waits-mission` | 改善の走行中に停止を長く待つ。隔離の自己試験へ停止が伝わらない件も含む |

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

### 凍結 — 40 件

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
| `per-strategy-virtual-books` | 大きな機能追加 |
| `trade-cron-hybrid-mode` | 大きな機能追加 |
| `rd-x-config-reload` | 設定変更は承認つきの再起動で足りる |
| `rd-x-decision-watermark` | signal の起動の作り替え |
| `intent-evidence-timeframe-gate` | 判断の質。実害の記録が無い |
| `indicator-reference-oracle-gate` | 採用は利用者が承認する |
| `rd-x-maintenance-refactor` | 動作は変わらない |
| `live-storage-source-mapping-scattered` | 動作は変わらない |
| `opencode-node-modules-copytree` | 性能。困っていない |
| `improve-admission-hashes-cli-every-mission` | 性能。困っていない |
| `improve-gpt6-models-fail-isolated-selftest` | 今のモデルでは動く |
| `seccomp-chmod-eperm-breaks-codex-rollout` | codex の記録の書込みだけ |
| `history-audit-work-root-guarded-misreported` | 理由の文言 |
| `missions-finished-at-is-logical` | 所要時間の表示が短く出る |
| `backtest-scheduler-log-leak` | ログの雑音 |
| `code-reuse-and-symbol-search` | 開発の道具 |
