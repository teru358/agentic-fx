# bot の回復と kill switch 通知の運用

設計の正: `docs/superpowers/specs/archive/2026-11-14-ops-alert-delivery-design.md`。

## 1. bot の終了と systemd の挙動

`afx-ops@bot` は gateway・配送・poll の進捗を自分で監視します。10 分進まなければ固定語を stderr に 1 行出して終了します。bot 専用の drop-in が、終了コードごとに systemd の再起動を分けます。

| 終了コード | 意味 | systemd |
|---|---|---|
| 79 | 一時 (Discord の一時障害、配送・poll の停止、state の I/O、停止処理の超過、想定外) | 再起動する。待ちは 30 秒から段階的に伸び、最大 10 分 |
| 80 | event loop が 10 分止まった | 同上 |
| 3 | daemon に届かない | 同上 |
| 78 | 恒久 (token 不正、Discord の login 拒否、state / payload / event の内容不正、配送先の拒否) | 再起動しない。failed のまま止まる |
| 71 | 起動・設定・secret・隔離の失敗 | 再起動しない |
| 2 / 4 / 69 / 70 | unit の引数、鍵、未実装、import の失敗 | 再起動しない |
| 0、SIGTERM / SIGHUP | 正常停止 | 再起動しない |

- start-limit は bot では無効です。一時障害が続いても failed に倒れず、間隔だけが伸びます。web と notify の再起動方針は変わりません。
- 恒久 (78 / 71 など) で止まったときは、人が原因を直してから明示的に再起動します。原因は `journalctl --user -u afx-ops@bot` の固定語と `afx ops bot status` で確かめます。71 は設定不正のほか、secret の一時的な読取り失敗や隔離の環境失敗も含みます。直した後も明示 restart が要ります。
- failed から戻すときは `systemctl --user reset-failed afx-ops@bot` の後に start します。開発機 (systemd 259) では reset-failed で再起動の段階も初期値に戻ることを観測しましたが、他の版では確かめていません。版を変えたときは `systemctl --user show afx-ops@bot -p NRestarts` を reset-failed の前後で見て確かめてください。
- 再起動の待ちが段階的に伸びるのは、自動再起動が続く間です。手動の restart や READY で段階が初期化されるかは systemd の版で変わり得るので、断定しません。長期の障害では、最悪の回復は検知の 10 分と再起動待ちの最大 10 分の合計までを見込みます。
- bot の recovery drop-in は systemd 254 以上を前提とします。`afx ops bot enable` は稼働中の user manager の版を照会し、254 未満か、版を取得できなければ `systemd_too_old` で拒否します。
- bot の unit は `Requisite=afx.service` です。afx が止まっている間は bot も立ち上がりません。afx を戻した後は、`afx ops bot status` と `systemctl --user is-active afx-ops@bot` で bot が active に戻ったことを確かめます。戻らなければ start します。

## 2. health の見方

bot は state dir の `gateway.snapshot` に最新の状態を置き、daemon が `/v1/status` の `bot_health` として読みます。`afx status`、`afx ops bot status`、web に同じ値が出ます。

| 値 | 意味 |
|---|---|
| healthy | gateway が接続済みで、配送と poll に停止が無い |
| unhealthy / stalled | gateway の不通、または配送・poll の停止。10 分続けば bot が終了して再起動する |
| stale | snapshot が 2 分より古い。bot が止まっているか、更新できていない |
| unknown | snapshot が無い・読めない・不正。旧版の bot でも出る |
| not_configured | bot を使わない構成 |
| permanent-failure | bot が恒久の失敗を記録して終了した。最後に記録できた終了判断で、systemd の現在の状態そのものではない |

- gateway が不健全な間は、Discord 上の承認 interaction が使えません。承認は `afx ctl` から行ってください。
- 起動前の失敗 (rc 71、import の失敗) と snapshot 自体を書けない失敗は最終値を残せません。stale / unknown / 古い値になり得るので、journal も見ます。
- 導入時は、bot と daemon の両 unit の実効 `XDG_STATE_HOME` と HOME から同じ state dir が解決されることを確かめます。bot を動かし、`afx ops bot status` の観測時刻が更新されれば一致しています。ずれていても別の場所を探しに行かないため、古い有効な値が表示され得ます。

## 3. `alternate_push=none` の意味

- `alternate_push=none`: 別 cursor の notify (`afx-ops@notify`) が enable 完了状態にありません。bot が止まると、kill switch の作動や承認待ちの通知を受け取る別経路がありません。`afx status` と `afx ops bot status` に固定の警告が出ます。
- `alternate_push=configured`: notify が enable 完了状態にあります。endpoint の値や種別は出ません。

この値は notify が設定されたことだけを表します。Discord と障害領域が独立していること、現在の到達性、配送の成功は保証しません。独立性は利用者が確認してください。notify は任意で、未設定でも daemon と bot は動きます。警告は bot の health を unhealthy にはしません。

## 4. kill switch の通知と reset

この節は paper 以外の broker (将来の live) の手順です。paper では DD が記録のみで、reset は要りません (§6)。

- drawdown でラッチすると、通常は次の scheduler tick の末尾で `guard_state_changed` (latched) の event が出ます。event になるまでの通常の遅れは、最大でおよそ 1 分に tick の処理時間を足した程度です。ラッチ自体の判定時点は変わりません。
- event になることと、届くことは別です。ops lane が取れない、DB が一時的に使えないといったときは、event 化が次の起動か tick に延びます。journal に固定語 `guard_notice_deferred` が出て、`afx status` の `guard_notice_pending` が立ちます。次の tick で自動的に再試行するので、通常は待つだけで足ります。続くときは DB と daemon の状態を確かめます。event が出た後の配送も、Discord や notify の障害で遅れたり止まったりします。届かないときは `afx ops bot status` と bot の health を確かめます。
- reset の event と、起動時に解除途中の印をラッチ側で確定した世代の event も同じ経路で出ます。解除済みで event が無い世代 (導入前の世代) には後から通知しません。導入後の最初の起動で `guard_notice_backfill_skipped` が journal に出ることがありますが、閉じた世代を飛ばした正常な動作です。
- reset は `afx ctl --as approver killswitch reset <世代>` です (対話 shell には reset がありません)。成功すると次の固定文を 1 回出します。

```text
DD が閾値以上のままなら、次の新規判断で kill switch が再びラッチします。
```

- reset は HWM を付け直しません。DD が閾値以上のままなら、次の新規判断で再びラッチし、新しい世代の通知が出ます。固定文に数値は付かず、API の応答や event にも DD の数値は載りません。
- reset の途中で止まって印が残ったときは、ラッチしたままです (人が確認する操作は無い)。サービスを再起動すると、起動時に機械がラッチ側で確定して印を消します。ファイルが未ラッチだったときは世代が 1 つ進み、ラッチ済みなら変わりません。再起動後に `afx ctl status` で世代を確かめて reset してください。再起動の間は建玉の保護も止まります。読取・保存・印の削除に失敗する間は起動しません。確定した事実は activity `kill_switch_marker_settled` に残ります。
- bot や notify を止めても、kill switch の state と世代は変わりません。status、web、journal で確認できます。

## 5. rollback

順序が重要です。

1. 先に bot の recovery drop-in を戻す (`afx ops bot disable` で drop-in も外れる)。旧版の bot は新しい終了コードの意味を知らず、`StartLimitIntervalSec=0` だけが残ると、決定的な不正を無期限に再起動し得ます。
2. その後で afx-ops を戻す。
3. daemon を戻すと、自動ラッチの event 補完が止まります。既存の event と state は削除しません。
4. event の行、bot と notify の cursor は削除・巻き戻しをしません。`gateway.snapshot` は参照されない file として残して構いません。

## 6. paper の DD は記録のみ (止めない)

paper (`PaperBroker` の daemon) では、DD が閾値 (`risk.drawdown_kill_pct`) に届いても取引を止めません。資金が仮想なので、届いた地点を記録して仮想 HWM を付け直します。live (paper 以外の broker) は従来どおりで、ラッチ・reset の手順は 1〜5 節のとおりです。paper では `afx ctl killswitch reset` は何も変えずに断られ、手動の HWM の付け直しの入口はありません。断るときの固定文は次です。replay (backtest) も従来どおりラッチ規則で動きます。設定キーでこの方針を切り替えることはできません。

```text
paper の DD kill switch は記録のみです。取引は止まらず、解除や HWM の付け直しの操作は要りません (何も変えていません)
```

`afx ctl` の事前確認で断るときは末尾が「(変更の要求は送っていません)」になります。

### 動作

- 新しい MTM を保存した tick で DD が閾値以上なら、作動 (trip) 1 件・HWM の付け直し (cut) 1 回を、MTM と同じ transaction で確定します (MTM・cut・作動の台帳は一緒に確定するか、一緒に残りません)。通知は確定の後の sweep が作るので、台帳はあるが通知がまだ無い短い間があり、通知の作成に失敗しても後で再試行されます。人の操作は要りません。cut の後は DD を 0 から測り直し、再び届けば次の作動になります。
- 新規の open・指値の約定は止めません。日次損失・総リスク・equity が 0 以下・口座不明・予約の維持失敗・指標前の回避帯・exits は従来どおり働きます。
- 通知は「paper の DD 作動を記録しました (作動 #id)」で、DD の数値は載せません。`#id` は作動の台帳の id で、回数ではありません。live で新規の約定を止めていた地点で HWM を付け直した、という意味で、live のラッチの時点 (open の判定) とは同じでありません。
- 記録は 2 つの追記専用の表です。作動の台帳 (`paper_dd_trips`) と、cut の行 (account の記録の source が `auto_dd_cut`)。手動の付け直しの台帳とは別で、互いに書き換えません。

### 見方

- `afx ctl status` と web の Status: kill switch は「記録のみ (paper)」、直近の作動、累積 cut (自動の回数と各回率の合計・手動の回数と合計)、口座記録の状態を出します。`afx ctl killswitch reset` の案内は出しません (解除する物がありません)。`afx status` は state の生の値 (`kill_switch=clear` など) を出す別の表示です。
- web の Performance: 「作動の水準」「余裕」は「次の作動の水準」「次の作動まで」になります。作動の地点は ◆ の印 (kill switch の ✕ とは別)。最大 DD は、入出金を除いた equity の実高値から測った値と、記録上の HWM 基準の値を別のラベルで並べます (HWM を付け直すので、後者は実際の下落より小さく出ます)。
- 旧 daemon (この方針より前) の応答には該当の field が無く、画面は従来の表示に戻ります。backtest の再生も paper と同じく DD で止めず記録のみにします (結果の `replay_rules` が 2 以上、作動回数は `dd_trips`、作動の時刻は保存しません)。旧規則の結果 (止めて翌日解除、`kill_switch_latches`) は読めますが、規則が違うので同じ欄の数としては比べません。

### 累積 cut の警告

累積は、自動の作動と手動の付け直しの各回率の合計です。比較先は今の閾値の 3 倍で、厳密に超えたときだけ警告します (ちょうど 3 倍は警告なし)。作動のたびに activity (`paper_dd_cumulative_cut_warning`)・status・web に出します。各回率はほぼ閾値以上なので、3〜4 回目以降は常に警告が出ます。これは意図どおりで、止めません。MCP の `afx_health` では `account.cumulative_cuts` にだけ出て、`current_faults` (今の障害) には入りません。台帳が読めない・壊れた行があるときは `paper_dd_cuts_unreadable` が障害として出ます。閾値を変えると判定も変わります。

### 口座記録の故障 (DD 記録を含む)

MTM と作動の記録が確定できないときの状態です。DD に関係なく、口座記録の失敗 (DB の busy・書込み失敗・事後条件・非有限の会計値・未確定の transaction の残存) が対象で、次のように振る舞います。

- 起動直後は「確認待ち」で、新規の open と指値の約定を保留します。有効な MTM と作動判定が正常に commit できたら自動で解除します。閉場中の起動は、開場後の最初の MTM まで保留が続きます。
- 故障の間も、新規の open と指値の約定を止めます。通常の記録故障 (rollback できた失敗) では close・cancel・exits は続けます。ただし未確定の transaction が接続に残って rollback できない場合は、この接続を使う処理 (exits・強制決済・期限切れの取消を含む) もその間は止まります (汚れた接続で書いて未確定の書込みを確定させないため)。次の tick の入口で rollback を試し、片付けば戻ります。有効な MTM と作動判定が commit できたら (閾値未満で作動が無くても) 戻ります。
- 状態・開始時刻・回数 (プロセス単位) は status と web に出ます。故障・回復の遷移は activity (`paper_dd_record_failed` / `paper_dd_record_restored`) と通知 (`service_health_changed`) に出ます。
- 故障が 10 分続くと、既存の陳腐化の規則で全 pending が取り消されます (DD ではなく系の故障による取消)。
- 故障の間に価格が戻った作動は記録されません (限界)。
- 回数と状態はメモリだけで、再起動すれば必ず確認待ちから始まります。

### 移行直後

旧版でラッチ中・解除途中の印が残っていても、起動時に収束させます (世代と発動時刻は残します)。旧ラッチ期の HWM は連鎖するので、DD が閾値以上のまま配備すると、最初の MTM で作動・cut・通知が起き、旧ラッチに latched の event があれば解除の通知も出ます。このため移行直後に通知が 2 件届くことがあります。

### 既存の HWM が非有限のとき

直前の行の HWM が NaN・±inf だと、以後の有限な MTM も「非有限の会計値」として拒否され続け、口座記録の故障が続きます。次の有限な MTM で自然に回復する状況ではありません。通常の DD 操作による修復の入口はありません (paper の手動の付け直しは無く、afx に会計の修復操作はありません)。次の順で扱います。

1. 検出: status の口座記録が「故障」で回数が増え続け、activity の `paper_dd_record_failed` は故障へ遷移した最初の 1 回だけ出ます (連続の失敗では再発行されません)。継続は status の失敗回数の増加と、activity の `mark_to_market_error` で確かめます。最新の行を読み取り専用で確かめます (例: `sqlite3 -readonly data/agentic.db "SELECT id, ts, equity, hwm, source FROM account_snapshots ORDER BY ts DESC, id DESC LIMIT 5"`)。HWM が数でない (`NaN`・`Inf`) ことを確認します。
2. 退避: daemon を止め、DB の `.backup`・`app_state.json`・設定を、配備前の状態として別の場所にコピーします。行の削除・UPDATE で直さないでください (HWM の連鎖と監査を壊します)。
3. 承認された会計修復: 原因 (どの行・どの経路で非有限になったか) と影響を記録した上で、利用者が承認した個別の会計作業として行います。daemon を止め、既存の行は残したまま、cashflow 0 で有限な HWM の訂正 snapshot (source `paper`) を追記します。架空の入出金を作らず、通常の修復では手動の台帳を作りません。承認の無い書込みはしません。
4. 再検証: 起動後、最新の行が有限であること、次の有効な MTM が commit され、口座記録の故障から抜けて status の口座記録が「正常」に戻ること、新規の open と指値の約定が再開することを確かめます。

### 戻し方

- 旧版へ戻すと、cut で下げた HWM が旧版にも引き継がれます (HWM は直前の行から連鎖します)。解除済みの state も残るので、旧い高い HWM に基づく停止は戻りません。行を削除して戻さないでください (HWM の連鎖と監査を壊します)。
- 旧版の web は、未知の source の行を不明な下降として出すことがあります。
- 退避 (DB の `.backup`・`app_state.json`・設定) から戻すのは、配備前の状態へ丸ごと戻したいときだけです。状態ファイルだけが無くなった・壊れたときは §7 です。非有限の HWM の修復では、訂正 snapshot の追記の代わりに取れる別の選択肢です。

## 7. 状態ファイルの復旧

状態ファイルは `data/state/app_state.json` です。稼働中に無くなるか読めなくなると、次の tick (通常 1 分以内) から次のようになります。

- 新規発注・指値の約定・取引判断の起動を止めます。指値の注文は取り消しません。建玉の SL/TP・強制決済・期限切れ・取消は続けます。振り返り・ask・改善ループも続けます。
- `afx ctl status`・shell・起動画面の kill switch の行が「不明 (状態ファイルがありません)」か「不明 (状態ファイルが読めません)」になり、web も「不明」と理由を出します。通知 (`service_health_changed`、`component_code=app_state`) が故障と回復で 1 回ずつ出ます。
- 読めるようになると次の tick で自動で再開します。止まっていた間の判断足は、最新の 1 本だけ起動します。

### 手順 (paper 限定)

**稼働中なら daemon は止めません** (止めると建玉の保護も止まり、戻すまで起動できません)。起動できずに止まっているときも同じ手順で、最後に起動します。live (paper 以外の broker) では使わないでください。作り直しでラッチが消え、止まっているべき取引が再開します。

コマンドは、導入した dir (`config/` と `data/` がある所) で、daemon を動かす利用者として実行します。`data/state/` ごと無くなっていれば、先に `mkdir -p data/state` で作ります。`data/agentic.db` も無くなっている・壊れているときは、この手順を使いません (次の「DB も失われたとき」)。

1. 壊れたファイルが残っていれば別名へ移します。原因を調べるために消さずに残します。

```sh
mv data/state/app_state.json data/state/app_state.broken
```

2. 正しい退避があれば、それを `data/state/app_state.restore` という名前で置きます。無ければ次の中身で作ります (paper で意味を持つのは初期化済みの印だけです)。daemon を動かす利用者が読めるようにします。

```json
{"initialized": true, "kill_switch_latched": false}
```

3. 同じ dir の中で名前を変えます。途中まで書いたファイルを読ませないためです。`app_state.json.*.tmp` という名前は、保存処理が残骸として消すので使いません。

```sh
mv data/state/app_state.restore data/state/app_state.json
```

4. 1 分ほど待って `afx ctl status` を見ます。kill switch が「記録のみ (paper)」に戻れば完了です。戻らなければ、`data/state/` の権限とディスクを確かめます。

### DB も失われたとき

記録と建玉の台帳も失われています。**稼働中に DB を差し替えないでください。** daemon は元の DB を開いたままなので、戻した DB や WAL と食い違います。

1. daemon を止めます (`systemctl --user stop afx`)。止めている間は建玉の保護も止まります。
2. 残っている `data/agentic.db`・`data/agentic.db-wal`・`data/agentic.db-shm`・`data/state/app_state.json` を別の dir へ移して残します。`data/` のほかのファイルは動かしません。
3. 同じ時点に取った DB (`.backup`)・`app_state.json` の組を退避から戻します。別の時点のものを混ぜません。
4. 起動し、`afx ctl status` と建玉を確かめます。退避より後の記録は戻りません。

退避が無ければ復旧の手順はありません。

### 注意

- **壊れたファイルのまま `afx init` を実行しないでください。** 途中で失敗して導入中の印が残り、その後は正しいファイルを戻しても起動しません。
- 導入していない環境で「状態ファイルがありません」と出たときは、復旧ではなく `uv run afx init` です。
- 古い退避にラッチが入っていると、「旧ラッチの残り」の表示や作動の通知が出ることがあります。paper の取引には効かず、次の起動で片付きます。`initialized: false` の退避は次の起動で断られます。
- tick と tick の間に消えて戻った場合は通知しません。
- daemon 停止中の `afx status` は、導入の確認記録があるのに状態ファイルが無いとき `kill_switch=unavailable` と警告を出し、rc 1 です。
