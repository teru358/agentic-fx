# MT5 Bridge

MetaTrader5 端末へ HTTP でアクセスするための薄い FastAPI サービス。agentic-fx (afx) は価格 (quote・OHLCV) をこの bridge から取得する。

`MetaTrader5` Python パッケージは Windows 専用なので、bridge は **MT5 端末が動いている Windows (または Wine) 環境**で動かす。afx は別マシンでも同じマシンでもよい。

この文書は「bridge を配置して afx とつなげるまで」を扱う。Wine や MT5 端末そのものの導入は範囲外。

## 提供する endpoint

価格・口座の読み取り (API キー未設定でも使える):

| endpoint | 内容 |
|---|---|
| `GET /health` | 生存確認 (認証なし) |
| `GET /account` `GET /positions` `GET /symbols` | 口座・建玉・シンボル |
| `GET /quote/{symbol}` `GET /ohlcv/{symbol}` | 価格 |
| `GET /server-time` | サーバ時刻オフセットの確認 |
| `GET /admin/status` | halt・DRY_RUN の状態 |

発注系 (**API キーが必須**。キー未設定だと `DRY_RUN` に関係なく 403 `発注系は API キーが必要`):

| endpoint | 内容 |
|---|---|
| `POST /order` | 新規発注 |
| `POST /positions/{ticket}/modify` | SL/TP 変更 |
| `POST /positions/{ticket}/close` | クローズ |
| `POST /admin/halt` `POST /admin/resume` | 発注の停止・再開 |

afx の価格取得だけが目的なら、API キーなしでも動く (発注系が拒否されるだけ)。

## DRY_RUN

`.env` の `DRY_RUN` (既定 `true`) が発注の実体を決める。

- `true`: 発注系は約定のシミュレーションを返すだけで、MT5 へは発注しない。
- `false`: 実発注する。API キーの設定を必ず確認すること。

`/admin/halt` の `mode=hard` はフラグファイルを作り、以降 `DRY_RUN=true` 相当で起動する。再開はフラグファイルを削除し `.env` の `DRY_RUN` を戻す。

## 待受と API キー

- `BRIDGE_HOST` の既定は `127.0.0.1` (自機内のみ)。afx が同じマシンならこのままでよい。
- afx が別マシンのときだけ、届く最小の範囲のアドレスに変える (`0.0.0.0` は同じネットワークの全員に届く)。
- `BRIDGE_HOST=localhost` は `127.0.0.1` に読み替えて待ち受ける (hosts の設定次第で `localhost` が LAN の IP を指す環境があるため)。`::1` で待ちたい場合は `::1` と明示する。IP リテラル以外のホスト名はループバック扱いにならず、`BRIDGE_API_KEY` が必須。
- `127.0.0.1` / `::1` 以外で待ち受けるには `BRIDGE_API_KEY` が必須。空のままだと bridge は理由を示して起動を拒否する。
- `BRIDGE_API_KEY` が空のあいだは、待受先の指定方法 (`uvicorn server:app --host 0.0.0.0` のような別経路の起動を含む) に関係なく、接続元が自機 (ループバックの IP) でない要求は `/health` を含む全 endpoint で 403 になる。afx が `http://localhost:8812` で接続する構成はそのまま通る。
- bridge は `X-Forwarded-For` などの proxy header を読まない (uvicorn は `proxy_headers=False` で起動する)。接続元の判定は TCP 接続の相手だけで行うので、リバースプロキシの背後には置かないこと。proxy を使う構成は別設計が必要。
- `/docs`・`/redoc`・`/openapi.json` は提供しない。
- 起動は `uv run python server.py` を使う。
- API キーを設定すると、全 endpoint (`/health` 以外。キーを設定済みなら `/health` は接続元を問わず開いている) が `X-Bridge-Api-Key` ヘッダを要求する。
- この bridge には認可や rate limit の仕組みは無い。インターネットには公開しないこと。

## 計測 header と履歴専用 slot

全ての応答 (成功、エラー、401・403、未知の path を含む) に、body・detail・status を変えない受動計測の header が付く (protocol v1)。

| header | 意味 |
|---|---|
| `X-Bridge-Metrics-Version` | protocol の版 (`1`) |
| `X-Bridge-Boot-Id` | process 起動ごとの opaque 値。口座に由来しない。process が再起動すると変わる |
| `X-Bridge-Lock-State` | `measured` (MT5 の lock を 1 回以上取った) / `not_locked` / `unavailable` (計測できなかった。0 と読まない) |
| `X-Bridge-Lock-Wait-Ms` `-Hold-Ms` `-Acquisitions` | 1 要求内の全取得の合計待ち・合計占有・回数 |
| `X-Bridge-Lock-Wait-Max-Ms` `-Hold-Max-Ms` | 1 回の取得の最大の待ち・占有 |
| `X-Bridge-Error-Code` | 失敗応答の固定 code (`symbol_unavailable` `history_copy_failed` `route_not_found` `time_rule_mismatch` など)。detail の文字列は従来のまま |

履歴専用 slot: `/ohlcv` の要求が `X-Bridge-History-Request-Id` (英数字と `._-`、128 文字まで) を持つとき、bridge は単一の slot に登録する。

- native の取得の前に登録し、全 native 呼出しと lock の解放が終わった後だけ `completed` にする。HTTP が切れても追跡は続く。
- slot は次の履歴要求まで保持する。header の無い要求は上書きしない。
- 完了前に別の ID の履歴要求が来ると、native を実行せず 409 で拒否する。同じ ID の再送も実行しない (409)。
- ID は要求ごとに新しく作る。同じ ID の再送は完了後も 409 になる (再試行にも新しい ID を使う)。
- `waiting` は「登録済みで未完、まだ MT5 の lock を持っていない」状態。lock を持った後が `holding`。
- 状態は lock を取らずに読まれ、認証済みの既存応答 (API キー設定時は正しいキーを提示した要求) の header に載る: `X-Bridge-History-Request-Id` / `-State` (`waiting` `holding` `completed` `none`) / `-Wait-Ms` `-Hold-Ms` (`completed` のときだけ)。認証に失敗した応答には載せない。

boot id と slot は process の中に持つので、bridge は 1 process で動かす (`uv run python server.py`)。app を object で渡す起動のため、uvicorn は複数 worker を拒否する。

## 配備 (upgrade)

時刻規則を持つ版へ上げるときの手順。MT5 ターミナルは止めない (再ログインに OTP が要るため)。

1. Wine 上の bridge 実行 Python に `tzdata==2026.6` を入れる。同じ interpreter で `ZoneInfo("America/New_York")` を引き、夏の日付 (例 7 月) で `-04:00`、冬の日付 (例 1 月) で `-05:00` になることを確認する。
2. 新しいコードと lock を配備する。
3. bridge だけを再起動する (MT5 ターミナルは触らない)。
4. 開場中に、認証付きで `/server-time` を呼ぶ。`time_rule_state` が `"ok"`、`offset_source` が `"rule"`、`measured_age_sec` が 300 以下であること。閉場中や tick が動かない間は `unverified` のままになるので、開場中にもう一度呼ぶ。
5. `/health` で `mt5_connected` が `true` であることを確認する。
6. ここまで通ってから afx を再起動する。`time_rule_state` が `ok` になる前は history import を実行しない。

`bridge.log` に既に記録された行は書き換えない。更新後に記録される行から UTC 表記になり、切替の前後で表記が変わる。

## セットアップ

前提: MT5 端末が起動しログイン済み (デモ/本番どちらでもよい)、Python 3.11+、[uv](https://docs.astral.sh/uv/)。

1. このリポジトリの `mt5_bridge/` ディレクトリを MT5 端末のある環境に置く。
2. `.env.example` を `.env` にコピーし、`MT5_LOGIN` / `MT5_PASSWORD` / `MT5_SERVER` を書く。afx が別マシンなら `BRIDGE_HOST` と `BRIDGE_API_KEY` も設定する。同じマシンなら既定のままでよい (API キーは任意だが、勧める)。
3. 依存を入れて起動する。

   ```
   uv sync
   uv run python server.py
   ```

   成功すると `DRY_RUN=True | api_key=... | host=...` と `MT5 connection established` のログが出る。
4. afx を動かすマシンから `curl <URL>/health` で `"mt5_connected": true` を確認する (既定の URL は `http://localhost:8812`)。

   ```json
   {"status":"ok","mt5_connected":true,"dry_run":true,"server":"...","login":12345678}
   ```
5. bridge に API キーを設定したなら、afx 側のリポジトリ直下の `.env` に `MT5_BRIDGE_API_KEY=<同じ値>` を書く。
6. afx の `config/settings.yaml` で価格源を MT5 にする。bridge の URL は `datafeed` 配下の `mt5.bridge_url`:

   ```yaml
   datafeed:
     mt5: {enabled: true, bridge_url: "http://localhost:8812"}
   ```

   他の価格源 (`yfinance`、`twelvedata`) は `enabled: false` にする。
7. `afx init` を再実行して接続試験を記録する。
8. 戦略の採用審査に使う履歴を取り込む。

   ```
   uv run afx history import --source mt5 --symbol USDJPY --from <開始日> --to <終了日> --interval 5m
   ```

   MT5 の 1m 足は約 3 か月分しか遡れないので、基底足は `5m` を勧める。

## 時刻規則と検査

MT5 が返す時刻 (`tick.time` / `position.time` / `deal.time` / `rates["time"]`) はブローカーの**サーバ時間帯**のエポック秒で、UTC ではない (例: UTC+3 のブローカーもある)。`copy_rates_range` の `date_from` / `date_to` も同じ時間帯で解釈される。

bridge は `America/New_York` の DST 規則と「サーバ時刻 = NY 壁時計 + 7 時間」から、要求範囲と返却された各足を個別に UTC へ換算する。実測 offset は換算には使わない。

- 時刻付き endpoint が開場中に呼ばれたとき、60 秒以上間隔を空けて probe symbol と要求 symbol の tick を検査する。±12 時間、30 分丸め、残差 120 秒のガードを通った値だけを受理する。どの銘柄も同じに扱い、2 つ採れたら新しい方を使う。規則より遅れた値は、休止した銘柄の古い tick でも出るので、同じ銘柄の tick が動いて、なお同じだけ遅れているのを 50 分以内にもう一度見たときだけ受理する (それまで市場データは、最後の受理から 300 秒で `unverified` になって止まる)。probe symbol (`SERVER_TIME_SYMBOL`) は、要求が無くても測るための銘柄で、判定の上で特別ではない。主に使う銘柄に合わせて変えてよい。
- 受理値が規則と違えば `mismatch`。規則と一致する受理が 3 回連続するまで市場データは戻らない。起動直後、受理から 300 秒超、閉場中は `unverified`。
- `GET /quote/{symbol}` と `GET /ohlcv/{symbol}` は `ok` のときだけ返す。`mismatch` は 503 `time_rule_mismatch`、`unverified` は 503 `time_rule_unverified`。口座・建玉・決済照合は止めない。
- 測定値はメモリにだけ置く。`logs/server_offset.json` と環境変数 `SERVER_OFFSET_PATH` は使わない (残っていても読まない)。
- 起動時に 2026 年の夏・冬の `America/New_York` offset を自己検査する。Windows では `tzdata` が必須依存として入る。自己検査に失敗した bridge は起動しない。

`GET /server-time` で確認できる:

```json
{
  "server_offset_sec": 10800,
  "offset_source": "rule",
  "measured_offset_sec": 10800,
  "measured_age_sec": 12,
  "offset_matches_rule": true,
  "match_streak": 1,
  "time_rule_state": "ok"
}
```

`/health` にも `time_rule_state` と `measured_at` が出る。`/health` は検査を起動しないため、市場データの利用可否は `/server-time` の `time_rule_state` で確認する。

## 常駐化 (任意)

手動起動のままでもよい。常駐させるなら、実行環境の流儀 (Windows のタスクスケジューラ・NSSM、Linux の systemd user unit など) で `uv run python server.py` を `mt5_bridge/` を作業ディレクトリにして起動する。

## ログ

`logs/bridge.log` にローテーション付きで出力される (5MB × 6 世代)。ファイルに入るのは bridge 自身のログ (MT5 接続・切断・起動メッセージ等)。HTTP アクセスログは標準出力にだけ出る。

### 要求ごとの構造化記録

`logs/bridge-metrics/YYYY-MM-DD.jsonl` (UTC の日付) に、1 要求 1 行の JSON を書く (応答の body・detail・status・header は変えない)。要求の処理は有界 queue に積むだけで、書込みは daemon thread の writer が行い、要求は待たない。queue が詰まったら行を捨て、次に書けた行の `dropped_before` に欠落数を載せる。記録の失敗は応答に影響しない。

| 欄 | 内容 |
|---|---|
| `ts` | UTC の時刻 (要求ごとに 1 回だけ取る) |
| `caller` | request header `X-Afx-Caller` を固定集合 `tick` `mission` `cli` `history` と照合した値。他の値・欠落は `unknown` |
| `route` | endpoint の形 (`/quote/{symbol}` `/positions/{ticket}/modify` など)。生の path・query は書かない。未知の path は `/other` |
| `status` | HTTP status |
| `error_code` | 失敗応答の固定 code。固定の集合に無い値は `unknown`、無ければ `null` |
| `lock_state` `wait_ms` `hold_ms` `wait_max_ms` `hold_max_ms` `acquisitions` | MT5 lock の状態と、1 要求内の待ち・占有の合計・最大・取得回数 (`unavailable` のときは数値なし) |
| `history_state` | 履歴専用 slot の状態 (`none` `waiting` `holding` `completed`)。認証に失敗した応答では `null`。ID は書かない |

URL・API キー・生の header・boot id の生値・価格・履歴の ID は書かない。POSIX では dir を `0700`、file を `0600` で作り、既存の権限が緩ければ開くときに直す。symlink と通常でない file は開かない。POSIX 専用の仕組みが無い OS (Wine 上の Windows Python) では通常の追記 open で書く。

保持: 日付入りの file へ追記するだけで改名しない。writer が日付の変わり目に、14 日を超えた `YYYY-MM-DD.jsonl` の通常 file だけを消す (他の名前・dir・symlink は残す)。停止は期限付きで、MT5 の切断を先に行う。集計は daemon 側の記録と合わせて `scripts/bridge_metrics_report.py --bridge-dir <この dir> --client-dir <logs/bridge-metrics>` で出す (client 側は daemon の `client-YYYY-MM-DD.jsonl` と CLI の `client-cli-YYYY-MM-DD.jsonl` に分かれ、`--client-dir` を省くと `<root>/logs/bridge-metrics` の両方を読む)。

## トラブルシュート

| 症状 | 原因 / 対処 |
|---|---|
| 起動時に `BRIDGE_API_KEY が必要です` | `BRIDGE_HOST` が自機以外から届く値になっている。キーを設定するか `127.0.0.1` に戻す |
| 全 endpoint が 403 `API キー未設定の bridge は自機内からの接続のみ受け付ける` | キー未設定のまま別マシンから接続している。`BRIDGE_API_KEY` を設定するか、afx を同じマシンで動かす |
| 発注系が 403 `発注系は API キーが必要` | `BRIDGE_API_KEY` が空。設定し、リクエストに `X-Bridge-Api-Key` を付ける |
| `ImportError: MetaTrader5 package is Windows-only` | Linux/Mac のネイティブ Python で動かしている。MT5 端末のある Windows (Wine 含む) の Python で実行する |
| `MT5 initialize() failed: (-10004, ...)` | MT5 端末が起動していない、または別ユーザーで起動している |
| `MT5 login failed: (-6, ...)` | 認証情報の誤り。MT5 端末で手動ログインが通ることを先に確認する |
| `mt5_connected: false` が続く | MT5 端末の自動売買ボタンと AlgoTrading の許可を確認する |
| 別マシンから接続できない | `BRIDGE_HOST` (と API キー) の設定、ファイアウォールで TCP 8812 の許可を確認する |
| quote・OHLCV が 503 `time_rule_unverified` | 起動直後、閉場中、または直近の受理から 300 秒を超えた。開場後の新しい tick を待つ |
| quote・OHLCV が 503 `time_rule_mismatch` | MT5 の実測 offset が規則と異なる。broker の DST / server 設定を確認し、規則一致の受理が 3 回続くまで待つ |

## セキュリティ

- `.env` は git で無視される。認証情報をコミットしない。
- 既定の待受は 127.0.0.1。広げるなら API キーを設定し、届く範囲を最小にする。
- 実発注 (`DRY_RUN=false`) にする前に API キーが設定されていることを確認する。
