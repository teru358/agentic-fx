# 履歴の同期・取込・衝突の解決を、afx を止めずに行う 設計 C0

日付: 2026-12-14 / 土台: main 7ee677a1 / チケット: rd-b10-history-auto-sync の残り (C09・C10)。正本 §7.4。

## 1. 何を変えるか (動作)

いま: `afx history sync`・`afx history import`・`afx history conflicts resolve` は afx が動いていると `instance_locked` で断られる。止めている間は売買も保護の監視も止まる。
変更後: 3 つとも afx が動いたまま実行できる。afx が止まっていても今までどおり動く。あわせて、指定した 1 日を bridge と照合し直す `afx history sync --day` を足す。

変えないもの: `afx history repair-time --apply` (停止が要る。§2-2)、古い穴の `expired` (§2-1)、自動の写しと自動の取得の中身。

## 2. 前提を疑った結果

1. **C09 (古い穴を expired にしない) は、holdout の廃止 (rd-b4 の D03) と一緒に行う。** `expired` は「holdout の始まりより前になった」という意味しか持たず、境界そのものを D03 が消す。境界を残したまま expired だけやめると、書込みを禁じた範囲の穴が open のまま残り、同期が毎回「穴あり」で終わる。本番の queue は open 0・expired 0 (54 件すべて resolved) で、急ぐ理由も無い。C09 のもう 1 つの要求「部分取得・上限外を完了扱いにしない」は、今の同期が満たしている (再開点と `unprocessed` の行)。
2. **時刻修復は止めたまま残す。** `repair-time --apply` はこの DB の指紋だけに合う 1 回きりの修復で、適用済み。ほかの DB では指紋が合わず動かない。14 万行を 1 つの transaction で書き換え、取引用の足と承認も変えるので、動かしたまま行う形にする費用に見合わない。正本の「時刻修復も止めずに」をこの裁定に合わせて直す。
3. **daemon の中へは移さない。** 正本が求めるのは「同じ排他と検査を使い、止めない」ことで、daemon の生きた状態は要らない。CLI の置き場の原則どおり最上位の `afx history` のまま、別 process で動かす。別 process から同じ DB へ書く CLI (`afx plugin bless` など) は既にある。
4. **止めることが黙って守っていたもの**を §4 の表に挙げ、1 つずつ置き換える。instance lock を外すだけでは足りない。

## 3. 仕組み

### 3.1 取得の排他: `data/history-fetch.lock`

bridge から履歴を取る処理は、同時に 1 つだけにする。flock で、次の 3 つが取得の前から終わりまで持つ: `afx history sync`、`afx history import --source mt5`、daemon の参照銘柄の自動取得の 1 回。

- 手動は最長 12 分待つ (自動の 1 回は最長 10 分)。待ち始めに 1 行出す。取れなければ `history_fetch_busy`、rc 1。
- 自動は待たない。取れなければ要求せず、10 分後にやり直す (理由 `manual_running`)。
- 同期の run の記録 (`mark_interrupted` が走行中の行を全部終端する) はこの lock の中だけで行うので、生きている run を落とさない。
- Dukascopy の取込と衝突の解決は bridge を使わないので取らない。書込みどうしは今までどおり `history-mutation.lock` が排他する。

### 3.2 DB の開き方

- 始めに instance lock を試す。**取れたら** `init_db` を行い、すぐ放す (長い取込の間、daemon の起動を妨げない)。**取れなければ**、保持者が setup・enroll なら今までどおり断り、それ以外は daemon とみなして `init_db` を呼ばずに開く (`connect_existing_rw`)。要る表と列が無ければ `schema_not_ready` (rc 1) で、daemon の再起動を案内する。
- `repair-time --apply` は instance lock を持ち続ける。手動の操作が instance lock を放した後も重ならないよう、`history-fetch.lock` も取る (待たない)。

### 3.3 bridge への要求

手動の要求も、自動と同じ履歴用の枠に載せる (`X-Bridge-History-Request-Id` と caller=`history`)。

- 間隔: 同期は今の 5 秒、取込は 1 秒。どちらも**直前の応答にかかった時間の 10 倍**を下回らない (bridge の占有を 1 割以下に抑える)。
- timeout は 10 秒。時間切れはその操作を失敗で終える (native の呼出しは外から止められないので、重ねて要求しない)。409 は 5 秒おきに最長 1 分待つ。
- daemon が動いているとき (始めに instance lock が取れなかったとき) は、要求の前に DB の `datafeed_outage_state` を読み、`ready` でなければ最長 10 分待つ。戻らなければ `not_ready` で終える。daemon が止まっているときは見ない (古い状態が残っているため)。
- 取込は 1 系列をメモリに取り終えてから書く今の形を保つ。途中で終われば 0 件で、最初からやり直す。

### 3.4 書込み

- 審査は評価の間、共有の lease を持つ。手動の書込みは、取得済みの応答を持ったまま lease を最長 10 分待つ (`run_series` に待ち時間の引数を足す。既定は今の「待たない」)。取得から書込みまでの期限 (600 秒) は待ちの分だけ延ばす。
- batch は今の 5,000 行・50ms のまま、batch の間を 50ms 空ける。`WriterAdmission` は daemon の process の中だけの仕組みなので CLI は参加できない。daemon の主な接続は 5 秒待ち、待たない接続 (経済指標・待機の評価・取引 event) は取り直す作りになっている。
- 衝突の置換は DB 全体の控えをやめる。元の値は `history_conflicts` の `existing_json` に残り、置換は 1 行なので、控えが無くても戻せる。今の控えは 1 件ごとに 464MB を書き、その間 lease を持つので審査を落とす。

### 3.5 世代 (epoch) の記録

`submit`・`bless`・改善ループは、審査が lease を放した**後**に `history_epoch` を読んで承認の依頼に書く。動いたまま置換できるようになると、古い履歴で出した成績に新しい世代が付き、承認時の照合を通ってしまう。
→ 世代は審査が lease の中で読み、`StrategyGateVerdict`・`GateOutcome` で運び、3 か所ともそれを書く。`bless` は承認の照合を通らずに配備するので、保存の transaction の中で今の世代と比べ、違えば `history_epoch_changed` で断る。

### 3.6 指定した日の照合: `afx history sync --day <YYYY-MM-DD> [--symbol <銘柄>]`

status は、自動の取得が見つけた食い違いを「`afx history sync` が照合・記録する」と案内する。実際の同期は直近 7 日と queue の日しか見ないので、それより古い日は照合されず、置換の根拠 (`bridge_verified_run_id`) も付かない。
→ その日だけを、穴の修復と同じ操作 (検査尾つき、遮断あり) で取り直す。`--day` は繰り返せる。`--symbol` を省けば全銘柄。holdout より前の日と未来の日は断る。cursor は動かさない。`--rescan-holdout`・`--until-done` とは一緒に使えない。

### 3.7 表示・文書

status の「daemon を止めて」3 か所、`cli_surface` の「daemon 停止中のみ」3 か所、ウィザードの手順 7、`history-import.md`・`reevaluate-deployed-after-history-repair.md`・`ops-api-2026-10-09.md`・`bot-and-killswitch.md`、正本 §7.4。`NextAction` の `stop_daemon_then_*` は status の中だけで使うので名前も変える。

## 4. 止めることが守っていたもの

| 守っていたもの | 置き換え |
|---|---|
| 同期どうし・取込どうしが重ならない | §3.1 |
| 手動の要求と自動の取得が bridge で重ならない | §3.1・§3.3 |
| 手動の要求が取引の価格取得を待たせない | §3.3 (間隔・timeout・ready) |
| 走行中の run を誤って終端しない | §3.1 |
| 動いている DB に schema の変更を掛けない | §3.2 |
| 審査の途中で履歴が変わらない | 今ある共有の lease。手動は待つ (§3.4) |
| 成績と世代が食い違わない | §3.5 |
| 時刻修復・setup・enroll と重ならない | §3.2 |
| 途中で daemon が起動・停止する | 起動: instance lock は放してあるので起動でき、書込みは lease と短い batch で並ぶ。始めに見た「止まっている」は変えない (ready は見ないが、間隔と timeout は効く)。停止: 手動は続く |
| 手動の process が落ちる | flock は OS が放す。確定した batch は残り、run は次の同期が `interrupted` にする |

## 5. 受入

| # | 条件 |
|---|---|
| A1 | instance lock を別 process が持っていても、sync・mt5 import・resolve (keep / replace) が完了する。setup・enroll の保持者では断り、DB を開かない |
| A2 | daemon が動いているとき `init_db` を呼ばない。表か列が足りなければ何も書かず `schema_not_ready` |
| A3 | sync を 2 つ同時に起動すると片方が待ち、走行中の run は `interrupted` にならない。自動の取得の最中は手動が待ち、手動の最中は自動が要求 0 で 10 分後に回る |
| A4 | 要求の間隔が、下限と「直前の所要 × 10」の大きい方になる。timeout で次を要求しない。409 は待って続く。`ready` でなければ要求しない |
| A5 | 審査が lease を持つ間は書かず、放れた後に要求し直さずに書く。10 分で諦めれば 0 件 |
| A6 | 実物の DB 規模 (464MB の写し) で 10 万行を取り込む間、別 process の書込み (5 秒待ち) が失敗せず、待ちの最大を記録する。lease を持つ時間が審査の待ち 10 秒を超えない |
| A7 | 審査の後・依頼の作成の前に置換が入ると、submit・改善ループの依頼は承認時に `history_epoch_changed`、bless は配備せずに断る |
| A8 | `--day` が、8 日以上前の食い違いを根拠つきの衝突として記録し、そのまま replace できる。cursor は不変。holdout より前・未来は要求 0 で断る |
| A9 | 置換が DB の控えを作らず、`conflicts show` に元の値が残る |
| A10 | `repair-time --apply` は daemon・手動の取得のどちらが動いていても断る |
| A11 | daemon が止まっているときの sync・import・resolve の結果が今と同じ |

配備後の実機: 開場中に `afx history sync --until-done` を動かしたまま打ち、trade mission・data: ready・bridge の占有と tick の待ちに変化が無いことを見る。cursor が 11-26 で止まっているので、自動が埋めた日も照合し直す (6 銘柄 × 約 12 日)。既存の途中の値の足 6 本は、利用者の裁定 (12-14) どおり置換しない。

## 6. task

T1 = 世代の記録 (§3.5) と A7。T2 = `history-fetch.lock`・DB の開き方・要求と書込みの待ち・resolve の控え (§3.1〜3.4) と A1〜A6・A9〜A11。T3 = `--day` (§3.6) と A8。T4 = 表示・文書・チケット (C09 を rd-b4 へ移す)。順番は T1 → T2 → T3 → T4。T1 は単独で先に入れてよい。

## 7. 戻し方

revert。schema と設定の変更は無い。`history-fetch.lock` は空の file なので残してよい。

## 変更履歴

| 日付 | 版 | 変更 | 理由 | commit |
|---|---|---|---|---|
| 2026-12-14 | C0 | 初版 | 履歴の保守のたびに afx を止めている | — |
