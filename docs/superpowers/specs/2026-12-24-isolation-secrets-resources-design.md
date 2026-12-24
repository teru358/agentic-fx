# 隔離・秘密・資源の不具合を直す

順番は `docs/roadmap.md` の順 4。5 つのチケットを扱う。節ごとに独立していて、別々に了承・実装できる。

| 節 | チケット | 直すと |
|---|---|---|
| 1 | `gate-pytest-dev-writable-and-ldso-exec` | 生成された plugin の test から、file の書込み・通信・他の process・別の実行ファイルに手が届かない |
| 2 | `improve-handler-unexpected-exception-text-reaches-agent` | 親の内部のエラー文が agent に届かない |
| 3 | `rd-x-secret-redaction` | 接続先と鍵が、`http://` の無い形や文字列の入力でも伏せられる |
| 4 | `backtest-rpc-timeout-does-not-stop-parent-work` | RPC の時間切れや mission の終了で、バックテストも止まる |
| 5 | `backtest-tmp-state-leaks-and-tmp-quota` | バックテストが `/tmp` に残骸を残さない |

利用者から見て変わる操作は無い。設定も増えない。

## 1. plugin の test の隔離

### 今できてしまうこと (2026-12-24 に実測)

同じ `plugin.py` を、本番の plugin worker は厳しい隔離で動かし、その前の検査 (gate の pytest) は緩い隔離で動かしている。

| 操作 | gate | plugin worker |
|---|---|---|
| `/dev/shm` への書込み | できる | できない |
| 通信の socket を作る | できる | できない |
| 親 (afx) へのシグナル | 送れる (signal 0 で確認) | 送れない |
| `/usr/lib` の実行ファイルを `ld.so` 経由で起動 | できる | できない |
| 作業領域に書き写した実行ファイルを `ld.so` 経由で起動 | できる | できない |
| `/etc` 全体の読取 | できる | できない |

`ld.so` の 2 行は、同じ規則を掛けプロセス数の上限を外した子で確かめた (上限に当たっている間は fork が失敗する)。
import の構文検査は `import subprocess` を拒むが、`pd.io.common.os` のように許可済みの module から `os` に届く書き方は通る。
通信とシグナルはチケットに書かれていないが、同じ穴なのでここで塞ぐ。

### 直し方

gate の worker に、plugin worker と同じ部品を掛ける。

1. **Landlock**: `build_allowlist` を使う。足すのは、候補 dir の列挙 (`READ_DIR` だけ、pytest が要る) と `test_plugin.py` の読取。候補の中で読めるのは 3 file だけになる。
   残っていた `__pycache__` の古い bytecode は読めず、必ず source から動く (dir ごと読取を許すと古い bytecode が動くことを試作で確認)。書ける場所は 1 つも無い。実行の許可も与えない。通信・シグナル・thread への適用は plugin worker と同じ `plan_for_abi`。
2. **seccomp**: gate 用の別表 `GATE_TABLE` と別の profile 名 `gate/1`。`ALLOW6_TABLE` に `getcwd`・`chdir`・`access`・`getppid` を足し、表に無い syscall は即死でなく EPERM にする。
   番号表の外と x32 は今と同じく即死。`ALLOW6_TABLE` 自体は変えない (plugin worker の証跡と fingerprint が動くため)。
   EPERM にするのは、拒否の理由が test の失敗として読めるから。即死だと pytest の出力ごと消える。表に無い syscall はどちらでも実行されない。
   足した 4 つは自分の process の状態を読む・変えるだけ。plugin 本体が `allow/6` で動くことは、この後の評価の段が本物の plugin worker で確かめる (今と同じ)。
3. 継承した seccomp の検査と、匿名の session keyring も plugin worker と同じ関数で行う。
4. **pytest の起動**: `-p no:tmpdir -p no:faulthandler -p no:cacheprovider -p no:logging --capture=sys --noconftest`、`-c /dev/null`、対象は `test_plugin.py` の 1 file。bytecode は書かない。作業 dir (`afx-gate-*`) は作らない。
5. pytest と pandas は隔離の前に読まず、plugin と test は必ず隔離の後に読む。
6. 隔離を掛けられないときは弱い隔離に落とさず、`run_gate_pytest` が `RuntimeError` を上げる。今は子の初期化の失敗が「test の不合格」になる。
   `worker_ready` を送るのは、隔離の後に pytest・numpy・pandas を読み終えてからにする (今は隔離の直後)。読込の失敗も環境側に入る。
   `worker_ready` が届かずに終わったら `RuntimeError` とし、3 つの呼び出し元 (改善・切替・承認) は既存の環境側の扱いに入る。監査は既に `sandbox_unavailable` に写している。
7. 合格の条件に `worker_ready` と `pytest_exit == 0` を足す (今は終了コード 0 だけ)。
8. 出力は読みながら末尾 64 KiB だけ持つ。合計 8 MiB を超えたら止めて不合格にする。今は出力の全量を親がメモリに溜める。

test の合否は、候補自身が同じ process の中で偽装できる。これは今も同じで、この変更では塞がらない。
gate の test は「作った本人の自己確認」であり、安全の根拠は隔離・本物の worker での評価・人の承認に置く。この位置づけを `gate_pytest.py` の docstring に書く。

`restrict_to` は改善 worker だけが使う形になる。`landlock.py` にある「gate は `/dev` を dir 単位で許す」の説明も直す。

### 環境の変化を候補のせいにしない

Python や numpy の更新で新しい syscall が要るようになると、正しい候補まで落ちる。
daemon の起動後、最初の gate の前に 1 回だけ、見本の候補を同じ隔離で回す。
見本は候補と同じく package の外の一時 dir に 3 file で置く。中身は pandas・numpy の代表計算の test 1 本、わざと失敗する assert 1 本、拒否されるべき操作 (`/dev/shm` への書込み・socket・fork・親へのシグナル) がすべて拒否されることを見る test 1 本。
`2 passed, 1 failed`・`worker_ready`・`pytest_exit=1` がそろわなければ `RuntimeError` にし、候補の失敗にしない。
成功した結果だけを process の中で覚え、失敗は次の gate で測り直す。

### `tmp_path` をやめる

候補の test から `tmp_path`・`capfd` は使えなくなる。今は使える (test が固定している)。
既存の plugin の test 496 本のうち、使っているものは 0 本。plugin は入力の表から値を計算するだけで、file を書く理由が無い。
使えない fixture (`tmp_path`・`tmpdir`・`capfd`・`capfdbinary`) は、理由を書いた失敗を返す小さな pytest plugin を 1 つ作って置き換える。gate と、agent が自分で回す `run_plugin_tests` の両方に付け、同じ失敗が先に見えるようにする。

### 互換の確認

試作で、保管分を含む全 plugin の test (内容の重複を除き 473 組) を回した。現行の gate (`run_gate_pytest`) と終了コードが 473 組すべて一致し、配備中の 115 本はすべて通った。

## 2. 想定外の例外の文面

### 今

親が RPC の処理中に例外を出すと、`worker_runner.py` の `_rpc_worker` が `str(e)` をそのまま子へ返す。子はそれを agent に見せる。
親は DB・設定・履歴の全体に触れるので、内部の path や値が載り得る。

### 直し方

- **境界 1 箇所で写す**: `_rpc_worker` は、`RpcPublicError` ならその文面を、それ以外の例外なら固定文 `rpc_failed` を返す。原文は技術ログだけに残す。
  改善では activity に `rpc_failed` を 1 行書く (RPC の名前と、伏せ字を通した例外)。
- この境界は取引判断の RAG 検索も通る。そちらも固定文になる。判断の材料として例外文に価値は無い。
- 文面を見せてよい経路は、例外文を使わず handler が組み立てる。

| 経路 | 応答 |
|---|---|
| 候補を読めない (`loader_rejected`) | 親の側では理由を付けず固定文。評価を始めていないので `started:false` を付け、予算を戻す。理由には file を開いた例外の文面が入り得る。同じ検査を先に子が自分の隔離の中で行うので、agent は直すための理由をそちらで受け取る |
| 戦略でない候補 | 親子の wrapper が先に返す今の応答のまま。その奥の handler の `RuntimeError` は `RpcPublicError` にする |
| 履歴なし | `no_history_for_symbol`。`message` は pair 名から組み立てる。hint は今のまま |
| 参照の履歴なし | 例外に銘柄と時間足を持たせ、そこから組み立てる。文面は今と同じ |
| pair の宣言なし | 専用の例外 `PairNotDeclaredError` で判別する (今は文面の部分一致) |
| 指標が解決できない | 今のまま (固定の alias・reason・候補名だけ) |
| 許可しない RPC (`verify-backend`) | `RpcPublicError` で今の文面を返す |

子の中で起きた例外 (`tools/registry.py`) は対象外。子は隔離の中の file しか読めず、伏せ字も通っている。

予算と失敗の連続の数え方は変えない: 未開始は候補の予算を戻す、RPC の例外と時間切れは戻さず連続失敗に数える、台帳には載せない。

確かめ方: RPC の名前 × 例外の出る段 × 例外の種類 (path・URL・鍵を含む文面) の表で、agent に届く frame 全体 (`error` と、成功 frame の `result` の中のすべての文字列) に原文が出ないことを見る。

## 3. 伏せ字の抜け

`_safe_error.py` を直す。

1. `one_line_error` は、文字列の入力も `safe_text` に通す。`src` の呼び出し元はすべて例外か、既に `safe_text` を通した文字列を渡しており、表示が変わる箇所は無い。
2. `safe_text` に次の形を足す。どれも実際の例外文から取った (自機の空き port へつなぎ、httpx・urllib・asyncio・requests・aiohttp・curl_cffi の文面を集めた)。

| 形 | 例 | 出力 |
|---|---|---|
| `名前:port` に `/` か `?` が続く。前の `user:pass@` も含めて取る | `u:p@bridge:8812/path?key=V` | `<url>` |
| `host 名前:port` (接続の文脈) | `Cannot connect to host bridge:8812 ssl:default` | `host <host> ssl:default` |
| `名前.名前:port` (file の行番号を除く) | `api.example.com:443 ssl:default` | `<host> ssl:default` |
| IPv4・角括弧の IPv6・`localhost` (port の有無を問わない) | `192.0.2.1:9` | `<host>` |
| `host='…'` | `HTTPConnectionPool(host='…', port=443)` | `host='<host>'` |
| `Connect call failed ('…', N)` | asyncio | `('<host>', N)` |
| `connect to … port N` | curl | `connect to <host> port N` |
| `with url: …` | requests | `with url: <url>` |
| 鍵の名前 + `=` か `:` | `password: V`、`"api_key": "V"`、`Authorization: Bearer V` | 値を `***` |

鍵の値は、引用符があれば閉じるまで (escape された引用符を含む)、無ければ空白まで。`Authorization` は行末まで取る。
鍵の名前は `api_key`・`api-key`・`apikey`・`token`・`secret`・`password`・`passwd`・`authorization` とし、前に語が付く形 (`access_token`) も含める。

伏せないものも test で固定する: 時刻 `12:30`・`2026-12-24T10:00:00+09:00`、比率 `3:1`、`plugin.py:358`、`symbol:US500`、`max_bars:200`、版 `6.18.0`、`USD/JPY`。
迷う形は伏せる側に倒す (利用者の裁定 2026-11-22)。文脈の無い `bridge:8812` だけの形は、`max_bars:200` と区別できないので残る。

伏せた後の文字列で分岐している箇所が 1 つある (`_select_observation` の `duplicate`・`family_redirect:`)。判定は元の文字列で行い、保存する文だけを伏せる。

`ops/redactor.py` は使わない。あちらは承認の画面で非信頼の全文を伏せるもので、file の path・hash・長い数字まで消す。障害の記録に使うと原因が読めなくなる。

## 4. 時間切れでバックテストを止める

### 今

- RPC が 600 秒を超えると agent には時間切れを返すが、親の thread と plugin worker は最後まで走る (実測で最長 55.9 秒)。
- RPC の途中で mission が終わる (時間切れ・停止) と、親は RPC の応答待ちが終わるのを最大 605 秒待つ。その間、改善の枠が空かない。

### 直し方

- `run_in_sample → _run_scope → run_replay` に省略できる `should_stop` を通す。見るのは、履歴を読む前と後、1 分足 1 本ごと、集計の前、記録の前。真なら `ReplayAbandoned` を上げる。worker は今の `finally` の `close()` で止まる。
- **印は RPC 1 回ごとの状態にする**。今の「thread に付けた属性」を、`実行中 → 受理` か `実行中 → 放棄` のどちらか 1 回だけ移る小さな object に置き換える。handler が終わるときと、待つ側が諦めるときの、先に移したほうが勝つ。
  - 諦める側が負けたら (ちょうど終わっていたら)、結果を普通に受け取る。
  - 放棄が勝ったら、handler の thread が自分の結果を捨て、書いた保管 file も自分で消す。
  - 受理が勝っても、保管 file は台帳への記録が成功するまで RPC の object が持つ。記録に失敗したら消す (成功の応答を返す今の契約は変えない)。
- **mission の終わりでも放棄に移す**。待っている RPC を放棄にし、列に残った RPC は始めない。対象は改善の RPC だけ。取引判断の経路は変えない (RAG の応答漏れは今も致命として扱われており、その規則に触れない)。
- **改善の RPC は同時に 1 本だけ動かす**。時間切れの後も前の thread が残っている間は、次の RPC を始めずに固定の `previous_rpc_still_running` を返す (`started:false`、予算は戻す)。台帳の予約とは別に数える。
- **改善の枠は thread が終わってから返す**。先に返すと、残った処理と次の mission が重なる。待つ時間に上限は置かない。15 秒と、RPC の時間切れの長さを過ぎたときに警告を 1 行ずつ書く。
  上限を置かないのは、1 つ 1 つの段 (起動・計算・close) にそれぞれ時間切れがあり、必ず終わるから。履歴の読取と集計は自機の DB と計算だけ。止まるのは改善の枠だけで、取引判断と建玉の保護は別の thread で動く。
- 止まるまでの時間は、その時の worker の段階で決まる。計算中なら 1 回の計算の待ち (既定 10 秒) と close (応答待ちと終了待ちで最大 20 秒)、起動中なら起動待ち (30 秒) が加わる。既定の設定ではふつう数秒、長くて 1 分前後の見込み (設定でこれらの時間を延ばせば延びる)。今は mission の終わりで最大 605 秒。
- 記録: `backtest_cpu` の `result` に `abandoned` を足す。agent への応答・予算・連続失敗の数え方は今の時間切れと同じ。`docs/operations/backtest-failure-readable.md` に 1 行足す。

対象にしないもの:
- 人が端末で回す `afx backtest` の再生 (`backtest/cli.py` の 2 箇所)。人が Ctrl-C で止められる。
- `analyze_corr` の途中での中断。plugin worker を持たず、読取と計算だけで終わる。mission の終わりには、終わるのを待ってから枠を返す。
- daemon の停止。停止の知らせは改善 mission に届いておらず、mission の終わりを待つ。順 7 の `graceful-stop-waits-mission` で扱う。
- 承認と提出の gate の中の再生。RPC ではなく、途中で止めると承認が不確定になる。

確かめ方: 実際の plugin worker を使い、短い時間切れと mission の終わりのそれぞれで、thread と worker の process が消え、台帳と保管 dir に何も増えないこと。受理と放棄の競合、台帳の記録の失敗、前の RPC が残る間の次の RPC は、sleep でなく barrier で順を作って確かめる。

## 5. 一時ファイル

- `run_replay` の状態の dir を `TemporaryDirectory(prefix="afx-replay-")` で包む。通常の終了・例外・中断で消える。
- 置き場は `/tmp` のまま。起票時は状態の本体を書いていたが、今の再生は DD を記録だけにしているので、書くのは空の lock file だけ (残骸 400 個のうち 376 個が空の lock file のみ、24 個は空)。ただし dir と file を作れないほど `/tmp` が埋まれば今と同じく失敗する。plugin worker の stderr の一時 file も `/tmp` に残る依存で、これは変えない。
- 強制終了 (SIGKILL・電源断) では、小さな dir が 1 回につき 1 つ残り得る。起動時の掃除は作らない。
- 1 節で gate の作業 dir が無くなるので、改善の提出の経路で `/tmp` に書くものはさらに減る。
- mission の作業 dir は動かさない。認証の写しを置くので、disk でなく tmpfs がよい。`data/` の下は隔離の規則で許可できない。空きが無ければ今と同じく失敗として記録する。
- 既に残っている約 3,200 個は、実装の後に利用者に確認してから消す。

## 6. 実装の分け方

| task | 節 | 主な file |
|---|---|---|
| A | 1 | `core/landlock.py` `core/seccomp.py` `plugin/gate_pytest*.py` `plugin/{switch,approval}.py` `tools/improve_staging_tools.py` |
| B | 2・4・5 | `runners/worker_runner.py` `loops/improve_loop.py` `backtest/{runner,holdout}.py` `plugin/strategy_adapter.py` `tools/improve_rpc_tools.py` |
| C | 3 | `_safe_error.py` と `_select_observation` (`loops/improve_loop.py` の別の関数) |

2・4・5 は同じ関数に触れるので 1 本にする。3 本は並列に進められる。設定・DB・画面の変更は無い。配備は code の差し替えと再起動だけ。

## 変更履歴

| 日付 | 版 | 変更 | 理由 |
|---|---|---|---|
| 2026-12-24 | C0 | 初版 | roadmap の順 4 |
| 2026-12-24 | C1 | 候補 dir は列挙だけにする。初期化の失敗を環境側に分ける。出力量の上限、見本の中身、放棄を 1 回だけの状態遷移に、枠は thread の終了後に返す、伏せ字の形を追加 | codex sol のレビュー (0/12/3)。採用しなかったもの: 候補による合否の偽装は同じ process では塞げないので位置づけだけ明記。daemon の停止の伝播は順 7 で扱う。再生の状態をメモリ上に置く案は、状態の保存の実装が 2 つになるので採らない |
| 2026-12-24 | C2 | `worker_ready` を読込の後に送る。保管 file は台帳の記録まで RPC が持つ。改善の RPC は同時に 1 本。枠の待ちに上限を置かない。使えない fixture を共通の plugin で断る。未開始の応答をそろえる | codex sol の閉鎖確認 (0/4/2)、全件採用。C2 自体の再レビューはしていない |
