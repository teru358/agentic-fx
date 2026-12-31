# 評価用履歴の import (`afx history import`) の運用

評価用履歴 (`ohlcv_history`) を MT5 または Dukascopy から取り込む手順です。契約の正本は `docs/superpowers/specs/archive/2026-11-14-history-status-and-import-conflicts-design.md` (C2.2) と、同期 (手動の `afx history sync`・gap queue) の `docs/superpowers/specs/archive/2026-11-14-backtest-history-sync-design.md` (C5) です。履歴の穴埋めのあとに承認を再評価する手順は `docs/operations/reevaluate-deployed-after-history-repair.md` §7 にあります。

## 1. 配備の順序: コードの更新 → daemon を再起動 → import・sync

新しい衝突の記録 (`history_conflicts`) と同期の表 (`history_sync_*`)、共通の import 経路は、コードを更新して **daemon を再起動した後**に使います。

1. コードを更新し、`systemctl --user restart afx` で daemon を再起動する。起動時に新しい表が作られる (既存 DB への追加は冪等で、再起動を重ねても変わらない)。`afx status` が `history sync: not initialized` と出ている間は、まだ導入されていません。
2. `afx status` の `evaluation history` と `history sync` で状態を確かめる。
3. daemon は**止めずに**、開場中に `afx history import ...` (初回・holdout より古い履歴) または `afx history sync` (holdout 内の更新・穴修復)、`afx history conflicts resolve` を実行できます。setup・enroll の最中は `instance_locked` (rc 1) で何も書かずに終わります。

**配備の直後は、daemon を再起動してから使います。** 動いている daemon が新しい版の表・列を作る前に実行すると、`schema_not_ready` (rc 1) で何も書かずに終わります (daemon の再起動が案内されます)。**コードの更新は、手で動かしている import・sync・resolve が終わってから**行ってください。新しい版の schema 移行と古い版の手動操作が重なることだけは防いでいません。

`afx history repair-time --apply` は例外で、daemon・sync・mt5 import のどれが動いていても断られます。daemon を止めてから行います (停止中は建玉の保護と kill switch の監視も止まります)。

履歴を書く処理どうし (import・time repair・衝突の置換) は、DB と同じ directory の `history-mutation.lock` で排他され、取れなければ `database_busy` で何も書かずに終わります。bridge から取る処理 (`afx history sync`・`afx history import --source mt5`・参照銘柄の自動取得・見取り図の価格の取得) は `history-fetch.lock` で 1 つずつです。daemon の通常の取引 DB 書込みは止めません。

## 1a. 初回の導入と、その後の同期

- **初回は主 pair と参照を同じ開始日から入れる。** 対象は `pairs` と `datafeed.watch_symbols` の全銘柄と、口座通貨への換算に要る銘柄 (円の口座で EURUSD を使うなら USDJPY) で、足幅は設定の `backtest.base_interval` (1m / 5m / 15m) です。1 銘柄ずつ `afx history import --source mt5 --symbol <銘柄> --from <開始日> --to <終了日> --interval <base_interval>` を実行します (daemon は止めなくてよい)。主だけを古くまで入れると、参照が評価から外れ得ます (評価区間の設計が確定した後は、その診断の表示に従ってください)。
- **以後の更新と穴修復は同期で行う。** `afx history sync [--rescan-holdout] [--until-done]` は手動の同期で、銘柄・期間を指定しません。対象は holdout 内と直近 (後ろ窓) と gap queue の日だけで、in-sample は作りません。指定した日だけを bridge と照合し直すときは `afx history sync --day <YYYY-MM-DD> [--day ...] [--symbol <銘柄>]` です (`--symbol` を省けば全銘柄)。日は holdout の始まり以後の、全部確定した、開場のある日に限り、`--rescan-holdout`・`--until-done` とは併用できません (引数だけで分かる断りは rc 2 で、bridge にも DB にも触りません)。検査を通る日は食い違いが根拠つきの衝突になり、そのまま `replace-with-incoming` できます (遮断・検査尾の不足では衝突も根拠も 0 件で、理由が出ます)。途中で失敗した日は、同じ `--day` で続きから進みます。`afx history gaps list` で未処理の穴と、holdout 外になって自動修復しない日数を、`afx history conflicts list` / `show <id>` で衝突を確かめ、`afx history conflicts resolve <id> --action keep-existing|replace-with-incoming --reason ...` で解決します。
- **取引 pair は自動で写る。** `datafeed.primary: mt5`・`backtest.eval_source: mt5`・`backtest.history_sync.auto_enabled: true` のとき、daemon は取り込み済みの 1 分足 (`ohlcv_cache`) を `backtest.base_interval` の足にまとめ、`ohlcv_history` (`source=mt5`) に足します。起動直後に 1 回、以後は 1 時間ごと (書けなかった回は 10 分後) で、bridge には要求せず、閉場中も動きます。照合の足 (`datafeed.primary_intervals` の足のうち、評価用の足の整数倍で最小のもの) があれば、その足 1 本の区間ごとに 1 分足の合計 (4 本値と出来高) が一致し、区間の終わりから 30 分以上たったものだけを写します。一致しない区間は保留し、揃えば次の回で写ります。既にある行・衝突の記録・cursor・gap には触りません。既にある足と 4 本値が違う区間があれば、`afx status` にその本数が出ます (直すのは手動の `afx history sync --day <日>` です)。`keep-existing` で残すと決めた食い違いは、今の履歴の値と今の値の両方が記録と同じ間は数えません (参照銘柄の表示からは、次にその日を見直した回で消えます)。取り直しても食い違いの記録が出ない足は決着できませんが、そのままでかまいません。自動の写しの状態も `afx status` の `history sync` に出ます。
- **参照銘柄も自動で取る。** 上の 3 条件に加え `datafeed.watch_symbols` (取引 pair と重ならないもの) と `datafeed.mt5.bridge_url` があり、`backtest.base_interval` が 1m / 5m / 15m のとき、daemon は開場中に 1 時間に 1 回 (起動の 10 分後が最初。始められなかった回は 10 分後) bridge の `/ohlcv` へ UTC の 1 日窓で要求し、履歴に**無い足だけ**を足します。履歴の足が 12 本以上ある直近の UTC 日から現在 (30 分前) まで古い順に取り (最初の窓は既にある足と 12 本以上重なる必要があり、足りなければ 1 本も足しません)、最近 21 日は 1 回に 1 日ずつ見直して穴を埋めます。1 回は最長 10 分、要求は 5 秒以上あけて 1 本ずつ (timeout 5 秒) で、timeout・接続失敗・409・503・2 秒を超えた応答ではその回を終えます。審査などで書込みが busy なら、取得済みの応答を持ったまま 30 秒ごとに最長 5 分、書込みだけやり直します。既にある行と値が違う足は直さず、`afx status` に日と本数が出ます (見つけてから 21 日まで。直すのは手動の `afx history sync --day <日>` です)。参照銘柄の自動取得は、取引 pair の写しと同じく `backtest.history_sync.auto_enabled` で止まります。
- **bridge の応答が要求した終端まで届いていなければ、読み直してから保存します** (自動・手動・`afx history import` 共通)。MT5 が手元の古い控えを返すと、応答の最後の足が途中の値になるためです。間を置いて読み直し、終端まで届けばそれを採ります。届かなくても、最後の足が 2 回続けて同じなら採り (市場が閉じている窓もこれで通ります)、3 回でも揃わなければその範囲は保存せず `response_unstable` で失敗にします。自動の取得は次の回、手動は次の同期でやり直します。
- **手動が要るのは、初回・60 日を超える遅れ・21 日より古い穴・食い違いの照合 (`--day`) です。** 履歴が 1 本も無い銘柄と、最後の足が 60 日より古い銘柄は自動では要求せず、手動の `afx history sync` / `afx history import` で取得します。`ohlcv_cache` の保持期間 (`datafeed.cache_retention_days`、example は 90 日) より古い穴、保留のまま保持期間を過ぎた区間、履歴が無い初回の導入も、手動で取り込みます。写しが動いていても、手動の同期は bridge から取り直して照合し、gap を片付ける唯一の経路です (8 日以上前の食い違いは `--day` で照合します)。
- `afx ctl history sync` はまだありません。
- `datafeed.mt5.history_executor_url` を設定しても、履歴取得専用の別 bridge (3b) は未実装で使われません。`afx status` に「3b は未実装・未対応」とだけ出ます (URL は表示しません)。

## 1c. 動かしたままの手動操作の注意

- **取得中の待ち。** `afx history sync`・`afx history import --source mt5` は、ほかの取得 (別の手動操作・参照銘柄の自動取得・見取り図の価格の取得) が進行中だと最長 22 分待ちます (待ち始めに 1 行出ます)。取れなければ `history_fetch_busy` (rc 1) で終わるので、終わってから打ち直します。参照銘柄の自動取得と見取り図の価格の取得は待たず、ほかの取得が動いている間は 10 分後に回ります (参照銘柄の状態には `fetch_in_progress` と出ます)。
- **bridge の失敗。** timeout・接続失敗・503・`not_ready` (daemon が「使用中」でデータ取得が ready でないとき) は、そのコマンド全体を終えます。`sync` は再開点があるので打ち直せば続きから進みます。import は 0 件で、最初からやり直します。
- **重い書込み。** 審査などが履歴を読んでいる間は、書込みの順番を最長 10 分待ちます。取れなければ `database_busy` で 0 件です。書込み中に lease を持てるのは約 8 秒で、超えると `partial` (`lease_budget`) で放します。`database_busy` や `lease_budget` の `partial` になっても、同じコマンドを**打ち直せば続きから**進みます (済んだ行は unchanged になり、残りが入ります)。自動ではやり直しません。
- **取込の上限。** 1 回の取込は 25 万行までで、超えると取得の前に何も書かずに断られます。期間を分けます。数えるのは閉場中も含めた期間の長さで、1 回に入るのは 1 分足で約 5 か月半、5 分足で約 2 年 4 か月、15 分足で約 7 年です。例: 5 分足を 1 年ごとに `--from 2024-01-01 --to 2025-01-01`、`--from 2025-01-01 --to 2026-01-01` と分けます (`--to` の時刻は含まないので、次の `--from` に同じ日を書けば抜けも重なりも出ません)。
- **置換の控え。** `replace-with-incoming` は、置換の直前に DB の控え (`agentic.db.bak-history-replace-...`) を作ります。控えは**直前の復元点ではありません** (控えの後に入った足や取引の記録は含まれません)。同じ日に食い違いが何本もあるときは、1 本置換するたびに履歴の世代が変わり、残りは `epoch_changed` で断られます。`afx history sync --day <日>` をもう一度実行してから次を置換します。置換を戻すときは、控えではなく、衝突の記録 (`afx history conflicts show <id>` の `existing_json`) の元の値から 1 行を戻します。控えは DB が壊れたときの保険です。
- 置換は、配備の操作 (submit・承認・rollback など) の最中は待ち、途中で落ちた切替が残っていれば `deploy_unfinished` で断られます (再開が済んでから打ち直します)。

## 1b. 旧コードへ戻す (rollback)

1. 新コードのうちに `backtest.history_sync.auto_enabled: false` を書いて daemon を再起動する (取引 pair の自動の写しと参照銘柄の自動取得が止まる。写した行は残してよい。自動の写しが入っていない版では何も変えない)。
2. 旧コードの settings は未知のキーを拒むので、旧コードへ戻す前に `config/settings.yaml` から `backtest.history_sync` と `datafeed.mt5.history_executor_url` の行を取り除き、`schema_version` を 5 へ戻す。評価区間の追加キーが入っているなら、それも戻す版の許可集合に合わせて取り除く (まださらに古い版へ戻すなら、その版に対応する marker にする)。旧コードの parser で検証してから起動する。
3. DB の新しい表 (`history_sync_*`・`history_revisions`) は残す。旧コードの `init_db` は未知の表を消さず、履歴・衝突の記録・revision は削除しない。
4. 旧コードへ戻した後は同期 worker が無いので、無効化の設定は要りません。旧版には `afx history sync` が無いので、そのコマンドが残るとは案内しません。

## 2. 終了コードと結果の読み方

| rc | 結果 | 意味 |
|---:|---|---|
| 0 | `ok` | 範囲の処理が完了し、衝突はない |
| 1 | `partial` / `failed` | 取得・DB などの失敗。`partial` は一部の batch だけ確定済み、`failed` は確定 0 件 |
| 2 | 引数不正 | 何も書いていない |
| 3 | `completed_with_conflicts` | 完走した。既存値と違う入力は既存値を残したまま `history_conflicts` に記録した |
| 4 | `conflict_circuit_open` | 遮断器が作動した。その系列は履歴・衝突記録とも 0 件 |

複数の系列があるときの rc は、技術失敗 (1) が遮断 (4) より、遮断が衝突 (3) より優先されます。

### Dukascopy の rc の変化と取得の原子性

- 衝突を含んで完走したとき、Dukascopy の rc は従来の **0 から 3** に変わりました (MT5 と同じ共通の経路です)。rc を見て 0 を成功と決めているスクリプトは、3 を「完走・衝突あり」として扱うよう直します。
- 取得・復号・検証のどこかが失敗したとき、その系列は **0 件** になります (旧: 取得できた hour までを部分的に確定)。1 系列の全時間を取得・検証し終えてから書くためです。失敗は `reason=throttled` (429/503) や `fetch_failed` などの固定語で表示されます。

### Dukascopy の spread

1 分足の spread は、その分の tick の最小値です (MT5 の足と同じ意味)。前の版で取り込んだ行は平均値のままで、同じ範囲を取り直しても最小値には置き換わりません (4 本値と出来高が同じ行は変更なし扱いで、spread は比べず書き換えません)。

## 3. 失敗したとき: 再実行

- `failed`: 何も書いていません。元の `--from` から取り直す。
- `partial`: 確定済みの batch は残っています。`remaining=[...)` が未処理の範囲ですが、**元の同じ範囲を最初から再実行**します。確定済みの行は unchanged、既知の衝突は再観測として数えるため、重複して入りません。
- `time_rule_unverified`: bridge が時刻規則を検査できていません (閉場中の 503 など)。開場中にもう一度実行する。
- `database_busy`: 別の履歴 writer (time repair など) が動いている。終わってから再実行する。
- `stage_expired`: 取得してから書き始めるまでが長すぎた。再実行する。

遮断 (rc 4) の再実行は別です。次節を読んでからにします。

## 4. 遮断器の閾値の読み方

遮断の表示は次の行で出ます。

```
conflict_circuit_open source=... symbol=... interval=... N_overlap=<n> N_test=<n> C_new=<n> C_known=<n> new_ratio=<%> threshold=1% (...) omitted=<n> persisted=false
```

- `N_overlap`: 既存と重なった本数 (`unchanged + C_new + C_known`)。
- `N_test`: 遮断の分母。**`unchanged + C_new`**。既知の異値 (`C_known`) は入れません。
- `C_new`: 新規に見つかった異値。既知の異値を再観測しただけのものは `C_known` で、件数遮断にも割合にも数えません。
- 遮断の規則: **`C_new > 20` または (`C_new >= 2` かつ `C_new` が `N_test` の 1% を超える)**。1% ちょうどは通ります。`C_new` が 1 件だけの孤立した衝突は割合に掛けず、記録して続行します。`N_test=0` の割合は「算出不能」と出ます。
- `persisted=false` は、この系列の履歴にも衝突記録にも書いていないという意味です。表示は先頭 5 件で、残りは `omitted`。
- 遮断は強制続行できません。閾値は設計値で、実分布から推定した統計閾値ではありません。

遮断を見たら、系統的なずれ (時刻規則・取得元の差・broker 側の改訂) を疑います。bridge から同じ範囲を取り直して値を比べ、原因を確かめます。遮断を避けるために範囲を分けて再実行しても、日窓ごとに分母を薄めることはできません。

## 5. 実測 (合成 fixture、本番 DB は使わない)

合成 DB (一時 directory、WAL、1 分足の 1 系列に 10 万行を投入済み) で、共通 core の分類と batch 確定を測りました。同じ測定を 3 回行い、ばらつきは 1 ms 未満でした。他の作業が同じ機械で動いている状態の値で、scheduler の並走・実ディスクの fsync・最大構成 (複数 pair × 足) は含みません。受入の性能試験 (scheduler writer との並走) の代わりにはなりません。

| 操作 | 値 |
|---|---|
| 5,000 行の新規追記 (write lock の保持時間 = BEGIN から commit まで) | 約 9 ms |
| 5,000 行の重複 (全て unchanged) を確定 | 約 13 ms |
| 5,000 行の重複、うち 20 件が異値の確定 (衝突記録の upsert を含む) | 約 13 ms |
| 5,000 行の分類 (既存との照合、write lock なし) | 約 27〜37 ms |
| 120 行の重複が全て異値の分類 (遮断) | 約 2 ms |

分類の結果の例: 5,000 行の重複で `N_overlap=5000 N_test=5000 C_new=0` (通過)。5,000 行の重複のうち 20 件が異値だと `C_new=20 N_test=5000` (件数 20 は超えず、割合 0.4% で通過)。直近 120 本の全てが異値だと `N_test=120 C_new=120` で遮断されます。

batch の目標は 50 ms 以内です。測定値はその範囲に収まりましたが、実機 (本番 DB の規模、daemon の書込みとの並走) では別に測ります。結果は人間専用の配備記録に残し、未測の最大時間を「短い」とだけ書かないでください。

## 6. 公開する変更の要約

- 衝突は上書きせず記録し、非衝突行の確定を続ける (MT5・Dukascopy 共通)。
- Dukascopy は衝突を含む完走で rc 3、取得失敗は当該系列 0 件。
- 系統的なずれは遮断器で系列ごとに 0 件、rc 4。
- 部分確定したら元の範囲を最初から再実行する。

## MT5 履歴の spread の補完

使用中の DB に対する補完は daemon の停止中に行います。長い期間は、DB の複製に対して行えば止めずに済みます。
版 6 以降の評価を作る前に、取引対象と参照銘柄を含む MT5 履歴の各銘柄・足幅・期間について `afx history import --source mt5 --fill-spread --symbol USDJPY --from 2025-01-01 --to 2025-02-01 --interval 5m` のように実行します。5 値が一致して既存の spread が空の足だけを補完し、値がある足はそのままです。通常の取得と同じ遮断・確定方式を使い、途中で止まっても同じ範囲を再実行できます。Dukascopy には使えず、版 6 以降の評価結果が 1 件でもある DB では拒否します。

完了時に補完件数、空の件数と区間、衝突と取得失敗を確認します。配備時は、daemon を動かしたまま DB の複製で全対象を補完し、停止中に複製から写して、取引対象の評価期間の空 (bridge が空を返した足を除く)、新しい衝突、取得失敗がないことを確かめます。失敗時の戻し方は spread 設計書の配備手順に従います。
