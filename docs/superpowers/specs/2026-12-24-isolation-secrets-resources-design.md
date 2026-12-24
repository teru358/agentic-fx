# 隔離・秘密・資源の不具合を直す

順番は `docs/roadmap.md` の順 4。5 つのチケットを扱う。節ごとに独立していて、別々に了承・実装できる。

| 節 | チケット | 直すと |
|---|---|---|
| 1 | `gate-pytest-dev-writable-and-ldso-exec` | 生成された plugin の test は、本番の plugin 実行と同じ厳しさの中でしか動かない |
| 2 | `improve-handler-unexpected-exception-text-reaches-agent` | 親の内部のエラー文が agent に届かない |
| 3 | `rd-x-secret-redaction` | 接続先と鍵が、`http://` の無い形や文字列の入力でも伏せられる |
| 4 | `backtest-rpc-timeout-does-not-stop-parent-work` | 時間切れや mission の終了で、バックテストも止まる |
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

1. **Landlock**: `build_allowlist` を使う。足すのは候補 dir の読取だけ (pytest が dir を列挙する)。書ける場所は 1 つも無い。実行の許可も与えない。通信・シグナル・thread への適用は plugin worker と同じ `plan_for_abi`。
2. **seccomp**: gate 用の別表 `GATE_TABLE` と別の profile 名 `gate/1`。`ALLOW6_TABLE` に `getcwd`・`chdir`・`access`・`getppid` を足し、表に無い syscall は即死でなく EPERM にする。
   番号表の外と x32 は今と同じく即死。`ALLOW6_TABLE` 自体は変えない (plugin worker の証跡と fingerprint が動くため)。
   EPERM にするのは、拒否の理由が test の失敗として読めるから。即死だと pytest の出力ごと消える。止まる操作の範囲は同じ。
3. 継承した seccomp の検査と、匿名の session keyring も plugin worker と同じ関数で行う。
4. **pytest の起動**: `-p no:tmpdir -p no:faulthandler -p no:cacheprovider --capture=sys --noconftest`、`-c /dev/null`、対象は `test_plugin.py` の 1 file。bytecode は書かない。作業 dir (`afx-gate-*`) は作らない。
5. pytest と pandas は隔離の前に読まず、plugin と test は必ず隔離の後に読む。
6. 隔離を掛けられないときは今と同じ `RuntimeError` (`sandbox_unavailable`)。弱い隔離に落とさない。

`restrict_to` は改善 worker だけが使う形になる。`landlock.py` にある「gate は `/dev` を dir 単位で許す」の説明も直す。

### 環境の変化を候補のせいにしない

Python や numpy の更新で新しい syscall が要るようになると、正しい候補まで落ちる。
daemon の起動後、最初の gate の前に 1 回だけ、同梱の見本 (通る test 1 本と、失敗する assert 1 本) を同じ隔離で回す。期待どおりでなければ `RuntimeError` にし、候補の失敗にしない。
成功した結果だけを process の中で覚え、失敗は次の gate で測り直す。

### `tmp_path` をやめる

候補の test から `tmp_path`・`capfd` は使えなくなる。今は使える (test が固定している)。
既存の plugin の test 496 本のうち、使っているものは 0 本。plugin は入力の表から値を計算するだけで、file を書く理由が無い。
agent が自分で回す `run_plugin_tests` にも `-p no:tmpdir --capture=sys` を付け、gate と同じ失敗が先に見えるようにする。

### 互換の確認

試作で、保管分を含む全 plugin の test (内容の重複を除き 473 組) を回した。配備中の 115 本はすべて通った。現行の gate との突き合わせは変更履歴の下に記す。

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
| 戦略でない候補 | `started:false`、`error: not_a_strategy` と今の hint (今は `RuntimeError`) |
| 履歴なし | `no_history_for_symbol`。`message` は pair 名から組み立てる。hint は今のまま |
| 参照の履歴なし | 例外に銘柄と時間足を持たせ、そこから組み立てる。文面は今と同じ |
| pair の宣言なし | 専用の例外 `PairNotDeclaredError` で判別する (今は文面の部分一致) |
| 指標が解決できない | 今のまま (固定の alias・reason・候補名だけ) |
| 許可しない RPC (`verify-backend`) | `RpcPublicError` で今の文面を返す |

子の中で起きた例外 (`tools/registry.py`) は対象外。子は隔離の中の file しか読めず、伏せ字も通っている。

確かめ方: RPC の名前 × 例外の出る段 × 例外の種類 (path・URL・鍵を含む文面) の表で、agent に届く frame の `error` が決めた語彙だけであることを見る。

## 3. 伏せ字の抜け

`_safe_error.py` を直す。

1. `one_line_error` は、文字列の入力も `safe_text` に通す。`src` の呼び出し元はすべて例外か、既に `safe_text` を通した文字列を渡しており、表示が変わる箇所は無い。
2. `safe_text` に次の形を足す。どれも実際の例外文から取った (自機の空き port へつなぎ、httpx・urllib・asyncio・requests・aiohttp・curl_cffi の文面を集めた)。

| 形 | 例 | 出力 |
|---|---|---|
| `名前:port` に `/` か `?` が続く | `bridge:8812/path?key=V` | `<url>` |
| `名前.名前:port` (file の行番号を除く) | `api.example.com:443 ssl:default` | `<host> ssl:default` |
| IPv4・角括弧の IPv6・`localhost` (port の有無を問わない) | `192.0.2.1:9` | `<host>` |
| `host='…'` | `HTTPConnectionPool(host='…', port=443)` | `host='<host>'` |
| `Connect call failed ('…', N)` | asyncio | `('<host>', N)` |
| `connect to … port N` | curl | `connect to <host> port N` |
| `with url: …` | requests | `with url: <url>` |
| 鍵の名前 + `=` か `:` | `password: V`、`"api_key": "V"`、`Authorization: Bearer V` | 値を `***` |

鍵の名前は `api_key`・`apikey`・`token`・`secret`・`password`・`passwd`・`authorization` とし、前に語が付く形 (`access_token`) も含める。

伏せないものも test で固定する: 時刻 `12:30`・`2026-12-24T10:00:00+09:00`、比率 `3:1`、`plugin.py:358`、`symbol:US500`、`max_bars:200`、版 `6.18.0`、`USD/JPY`。
迷う形は伏せる側に倒す (利用者の裁定 2026-11-22)。

`ops/redactor.py` は使わない。あちらは承認の画面で非信頼の全文を伏せるもので、file の path・hash・長い数字まで消す。障害の記録に使うと原因が読めなくなる。

## 4. 時間切れでバックテストを止める

### 今

- RPC が 600 秒を超えると agent には時間切れを返すが、親の thread と plugin worker は最後まで走る (実測で最長 55.9 秒)。
- RPC の途中で mission が終わる (時間切れ・停止) と、親は RPC の応答待ちが終わるのを最大 605 秒待つ。その間、改善の枠が空かない。

### 直し方

- `run_replay` に `should_stop` を足し、1 分足 1 本ごとに見る。真なら `ReplayAbandoned` を上げる。`run_in_sample` は引数を渡すだけ。
- 改善の handler は、既にある「自分の RPC は見捨てられた」印 (`RPC_ABANDONED_ATTR`) を渡す。印を立てるのは今と同じく時間切れのとき。
- **mission の終わりにも印を立てる**。改善の RPC の応答待ちは mission の終わりで起き、thread に印を付け、thread の終了を最大 15 秒待つ。待っても残ったら警告を 1 行書いて進む。
  取引判断の経路は変えない。RAG の応答漏れは今も致命として扱われており、その規則に触れない。
- 止まるまでの上限は、plugin の 1 回の計算の待ち (既定 10 秒) と後始末。1 本の計算の途中では割り込まない。15 秒はここから取る。
- worker は今の `finally` の `close()` で止まる。
- 記録: `backtest_cpu` の `result` に `abandoned` を足す。候補の失敗には数えない。`docs/operations/backtest-failure-readable.md` に 1 行足す。

対象にしないもの:
- 人が端末で回す `afx backtest` の再生 (`backtest/cli.py` の 2 箇所)。人が Ctrl-C で止められる。
- `analyze_corr`。plugin worker を持たず、読取だけで終わる。mission の終わりに枠を待たせる問題は、上の応答待ちの変更で一緒に消える。
- 承認と提出の gate の中の再生。RPC ではなく、途中で止めると承認が不確定になる。

確かめ方: 実際の plugin worker を使い、短い時間切れの後 15 秒以内に thread と worker の process が消えること。mission の終わりでも同じ。止めた後に台帳・保管 dir に何も増えないこと。

## 5. 一時ファイル

- `run_replay` の状態の dir を `TemporaryDirectory(prefix="afx-replay-")` で包む。例外・中断でも消える。
- 置き場は `/tmp` のまま。起票時は状態の本体を書いていたが、今の再生は DD を記録だけにしているので、書くのは空の lock file だけ (残骸 400 個のうち 376 個が空の lock file のみ、24 個は空)。`/tmp` の空きにほぼ依存しない。
- 強制終了では 1 回につき空の dir が 1 つ残る。起動時の掃除は作らない。
- 1 節で gate の作業 dir が無くなるので、改善の提出の経路で `/tmp` に書くものはさらに減る。
- mission の作業 dir は動かさない。認証の写しを置くので、disk でなく tmpfs がよい。`data/` の下は隔離の規則で許可できない。空きが無ければ今と同じく失敗として記録する。
- 既に残っている約 3,200 個は、実装の後に利用者に確認してから消す。

## 6. 実装の分け方

| task | 節 | 主な file |
|---|---|---|
| A | 1 | `core/landlock.py` `core/seccomp.py` `plugin/gate_pytest*.py` `tools/improve_staging_tools.py` |
| B | 2・4・5 | `runners/worker_runner.py` `loops/improve_loop.py` `backtest/{runner,holdout}.py` `plugin/strategy_adapter.py` |
| C | 3 | `_safe_error.py` |

2・4・5 は同じ関数に触れるので 1 本にする。3 本は並列に進められる。設定・DB・画面の変更は無い。配備は code の差し替えと再起動だけ。

## 変更履歴

| 日付 | 版 | 変更 | 理由 |
|---|---|---|---|
| 2026-12-24 | C0 | 初版 | roadmap の順 4 |
