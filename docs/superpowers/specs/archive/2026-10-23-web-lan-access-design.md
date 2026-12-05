# 同梱 web の公開範囲設計

**版:** v0.11
**対象:** チケット `web-lan-access-bind-allow-auth`
**位置づけ:** afx-ops spec v1.6 の web 公開範囲を置き換える amendment spec である。

## 0. 目的、範囲、決定

同梱 web は現在 `127.0.0.1` 固定で待ち受ける。
サーバー上の afx を別 PC から確認するには、利用者が nginx 又は SSH 転送を別途用意する必要がある。
本設計は読み取り専用という境界を保ったまま、具体的な LAN IPv4 での待受、接続元の制限、Basic 認証を製品内に用意する。

ユーザー裁定の原文は「ある程度のセキュリティは用意し、運用は利用者の自己責任。localhost のみ / LAN 内 / ホワイトリスト / 簡易認証 の運用形を提供する。」である。
この裁定は 2026-10-23 に行われた。
本 spec は旧 spec `2026-10-09-afx-ops-design.md` の §12 裁定 1 を置換する。

| 項目 | 決定 |
|---|---|
| 設定軸 | `bind`、`allow`、`auth` の 3 軸を独立した明示設定として扱う。 |
| 既定 | `bind = "127.0.0.1"`、`allow` 省略、`auth = "none"` とする。 |
| LAN 待受 | 本機の up 状態の interface に実在する具体的な数値 IPv4 だけを許す。 |
| LAN の接続元 | 非 loopback では `allow` を必須にする。無制限は省略でなく `allow = ["0.0.0.0/0"]` と明示する。 |
| 認証 | `auth = "none" | "basic"` とする。`basic` は `user` と secret `web.password` を使う。 |
| 拒否順 | `allow → 有界 parse → Host → auth → route / daemon` とする。 |
| 既存の安全境界 | GET / HEAD の読み取り専用 route、`ops-web` principal、隔離後の新規 INET socket 拒否を維持する。 |
| 設定変更 | 有効化済みの web の設定変更は `afx ops web reconfigure` (別名 `reconf`) で行う。afx、鍵、enable の stage には触れず、ops-web だけを止めて新しい設定で起動し直す (§5.4)。 |
| enable 時の既存設定 | `afx ops web enable` は既存設定が揃っていても要約 1 行を表示する。対話では「このまま / 変更する」を 1 問だけ聞き、非対話では要約の表示だけとする (§5.2)。 |
| command の形 | `afx ops <feature> <verb>` とする。web は `afx ops web enable`、`afx ops web disable`、`afx ops web reconfigure`、`afx ops web status` である。`reconf` は `reconfigure` の別名である。 |
| 実装の分割 | T1 は bind、allow、Host、probe、config、writer に加え、`auth = "none"` の secret dir / 未知 entry / 残骸 password 検査を実装する。T2 は `auth = "basic"` の password 読取りと比較、rate limit、ウィザード、無制限 LAN、status、運用文書を実装する。T3 は Basic user と password の UX、interface JSON v2、8〜32 byte password 境界、両 package の reader / writer / status / 文書を同じ merge で更新する。 |

T1 / T2 の完了境界は次のとおりである。T1 の完了に T2 のウィザード観測を要求しない。

| 観測点 | T1 完了条件 | T2 完了時の追加条件 |
|---|---|---|
| interface 候補 | `afx_ops.interfaces`、`afx-ops interfaces`、probe、production が同じ fixture と順序を使う。 | 本体ウィザードが bounded `afx-ops interfaces` の結果だけを使う。 |
| AC-1 / AC-25 | config、command、probe、production の観測まで。 | ウィザードの UI transcript と候補一致を加える。 |
| mutation | T1 集合のみ。interface 候補の wizard divergence mutation は含めない。 | `M-T2-IFACE-DIVERGE` と T2 集合を加える。 |

前提は Linux と iproute2 の `ip` command (`-j` の JSON 出力に対応する版) である。
非 loopback の待受候補と実在確認は §5.1 の bounded `ip -j addr show up` だけから得る。
`ip` が無い、又は出力が §5.1 の契約に合わない環境では非 loopback の bind を `interface_lookup_failed` で拒否する。loopback の待受は列挙しないため影響を受けない。

範囲外は次のとおりである。

- `0.0.0.0` への bind。
- IPv6 の bind、allow、接続元。
- TLS 終端と証明書管理。
- reverse proxy と proxy header。
- firewall の設定と検証。
- cookie session、login route、logout route。

本 spec は command を新形 `afx ops <feature> <verb>` だけで書く。
旧形 `afx ops enable web`、`afx ops disable web`、`afx ops status web` を 1 版だけ案内つきの別名として残し、次版で削除する扱いは、CLI 整理 spec `docs/superpowers/specs/archive/2026-10-23-cli-surface-design.md` の項目 (7) (廃止名の shim) に委ねる。
bot と notify の command も同じ形とし、その移行も同 spec に委ねる。

## 1. 用語

| 用語 | 定義 |
|---|---|
| loopback | IPv4 loopback 範囲 `127.0.0.0/8` である。既定値は `127.0.0.1` である。 |
| 非 loopback | loopback と `0.0.0.0` を除く数値 IPv4 である。待受には本機の up 状態の interface に実在するアドレスだけを使える。 |
| bind | listener が待ち受ける単一のローカル IPv4 である。接続元の制限ではない。 |
| allow | TCP peer の IPv4 を照合する IPv4 network の集合である。HTTP header は照合に使わない。 |
| unrestricted | `allow = ["0.0.0.0/0"]` を明示した状態である。`allow` の省略又は空 list を意味しない。 |
| auth | HTTP Basic 認証を使うかを表す列挙値である。secret file の有無から推測しない。 |
| web principal | daemon API の `ops-web` principal である。読み取り scope だけを持つ。 |

代表する運用形は次の 5 つである。
loopback では §2.3 の範囲で allow 又は auth を追加してもよい。

| 運用形 | `bind` | `allow` | `auth` |
|---|---|---|---|
| localhost | `127.0.0.1` | 省略 | `none` |
| LAN 無制限 | 本機の具体的な非 loopback IPv4 | `["0.0.0.0/0"]` | `none` |
| ホワイトリスト | 本機の具体的な非 loopback IPv4 | 1 件以上の限定 IPv4 / CIDR | `none` |
| 簡易認証 | 本機の具体的な非 loopback IPv4 | `["0.0.0.0/0"]` | `basic` |
| 両方 | 本機の具体的な非 loopback IPv4 | 1 件以上の限定 IPv4 / CIDR | `basic` |

## 2. 設定

### 2.1 `ops.toml` の grammar

web feature 固有の `ops.toml` は既存の `port` に加えて、同じ top-level に `bind`、`allow`、`auth` を持つ。
個別の設定 file と `[web]` table は増やさない。
web の `ops.toml` の既知 key は下表の 7 個だけである。利用者が決めるのは `port`、`bind`、`allow`、`auth`、`user` の 5 個であり、残る 2 個は writer が所有する。

| key | 型と既定 | grammar |
|---|---|---|
| `port` | integer、既存 key | production では `1..65535` とする。`0` は引き続き拒否する。 |
| `bind` | string、既定 `127.0.0.1` | 十進 dotted-quad の数値 IPv4 だけを許す。hostname、IPv6、IPv4-mapped IPv6、`0.0.0.0`、余分な空白、先頭ゼロを含む表記を拒否する。非 loopback は本機の up 状態の interface に実在する unicast address だけを許し、scope は `global` 又は `link` とする。 |
| `allow` | string の list、loopback では省略可 | 各要素は canonical な数値 IPv4 又は canonical な IPv4 CIDR とする。単一 IPv4 は内部で `/32` として扱う。host bit を持つ CIDR、空文字、空 list、重複 network、IPv6、IPv4-mapped IPv6、余分な空白を拒否する。`0.0.0.0/0` は singleton list `allow = ["0.0.0.0/0"]` の場合だけ受理し、他の network と混在する list は `config_invalid` で拒否する。非 loopback では key 自体を必須にする。無制限はこの singleton の明示値だけで表す。 |
| `auth` | string、既定 `none` | `none` 又は `basic` だけを許す。大文字小文字の別表記は許さない。 |
| `user` | string、省略時 `afx` | `re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", user)` に一致する 1〜32 byte の ASCII だけを許す。`:`、大文字、先頭が英小文字以外、空文字、改行を含む値、33 byte 以上を拒否する。 |
| `instance_root`、`key_dir` | string、writer 所有の共通 key、必須 | 全 feature で必須の共通 key である (`afx-ops/afx_ops/config.py:24`)。利用者の目標値ではなく instance の同一性を表す。writer が instance から決定的に注入し (`src/agentic_fx/ops_setup/feature_config.py:276`)、`--config-file` と対話のどちらの入力からも受け取らない。値は絶対 path の string とし、自 instance の値と一致しなければならない。本体 reader は不一致を拒否し (`src/agentic_fx/ops_setup/feature_config.py:182`)、afx-ops reader は絶対 path と鍵 dir の配置を検査する (`afx-ops/afx_ops/config.py:270`)。 |

`bind` と CIDR は `ipaddress.IPv4Address` / `IPv4Network(..., strict=True)` と再文字列化した結果が入力と一致する形を canonical とする。
単一 IPv4 の allow 要素は CIDR でないため、そのまま受理して内部で `/32` に正規化する。
writer は list の順序を保ち、読み直したときに同じ意味の値を返す。`user` は `auth = "basic"` のときだけ書き、値が `afx` でも省略せず書く。`auth = "none"` では `user` を書かない。

`port` は待受 port と Host 検査の port の両方に使う。
`bind` の省略は旧い port-only 設定を安全な localhost 設定として読めるようにする。
`auth` の省略も旧い設定を `none` として読めるようにする。
`user` の省略は旧い設定を `afx` として読めるようにする。
非 loopback では `allow` の省略を既定化しない。

### 2.2 password secret

設定収集が返す `FeaturePlan` は、許可する secret 名の集合と、その起動で必須な secret 名の集合を別 field に持つ。
web で許可する名前は常に `{"web.password"}` に固定し、必須集合は grammar と組み合わせを検証済みの `auth` からだけ導く。
`auth = "basic"` なら必須集合を `{"web.password"}`、`auth = "none"` なら空集合とする。
secret の有無から `auth` 又は必須集合を推測しない。

`auth = "none"` では secret dir の不在を許可する。
secret dir が存在する場合は owner 所有の mode `0700` を検査し、その検査済み dir fd から `web.password` の有無を確認する。
`web.password` 以外の entry は許可せず `secret_invalid` とする。
crash で残った writer の一時 file も同じ扱いとし、production と probe は除去しない。除去は §5.2 の前処理 (0) だけが行う。
`web.password` は owner 所有の通常 file、mode `0600` ちょうど、size 8〜32 byte とし、`O_NOFOLLOW` で開く。起動では検査と読取りの 2 回開いてよいが、どちらも同じ検査を通し、使う bytes は検査した bytes である。
symlink、他 uid、mode 違反、非通常 file、size 違反、read 失敗を `secret_invalid` で拒否する。
検査済み dir fd と password fd は listener の pre-bind、不要 fd 整理、Landlock 適用のいずれよりも前に閉じる。
secret dir は隔離後の Landlock 規則へ加えない。

`auth = "none"` で安全な `web.password` が存在する場合は、固定 reason `secret_unexpected` で起動と probe を拒否する。
残骸 file を黙って無視すると、利用者が認証済みだと思ったまま無認証で公開する事故が起こるためである。
secret の存在だけで `auth` を `basic` に変えることもしない。

password は 8〜32 byte の visible ASCII (`0x21..0x7e`) とし、`:` を許可する。
space、tab、改行、他の C0 / DEL、非 ASCII、8 byte 未満、32 byte 超を拒否する。
生成値は CSPRNG の random 16 byte を padding なし base64url で表した 22 byte とする。

T2 以前に作成された 33〜128 byte の `web.password` は T3 後には `secret_invalid` となる。`afx ops web reconfigure` は対話・非対話とも不安全な既存 secret (size 違反を含む) で無変更停止し、`--secret-action install` でも置き換えない。回復手順は 1 つだけ: 停止している間に `web.password` を手で削除し、その後 reconfigure (対話なら再設定、非対話なら `--secret-action install --password-file <path>`) で 8〜32 byte の password を入れる。所有者、mode、型、symlink、byte grammar 又は size が不安全な既存 secret は自動修復しない。

### 2.3 grammar と組み合わせの妥当性

判定は 2 層に分け、上から順に最初に一致した 1 結果だけを返す。第 1 層の grammar を通過した入力だけを第 2 層へ渡し、fixture generator に表外の override を持たせない。

第 1 層は config dir と `ops.toml` の filesystem 上の安全性、TOML、全 key の単独 grammar である。

| 順位 | 入力 class | 主な違反例 | 最終結果 |
|---:|---|---|---|
| G1 | config dir 不在 | 必要な config dir がない。 | `config_dir_missing` |
| G2 | config dir / `ops.toml` 不安全 | config dir が owner、mode、symlink、型の既存契約に違反する。又は `ops.toml` が symlink、regular file 以外 (directory を含む)、実効 uid 以外の所有、`st_mode & 0o022 != 0` (group / other writable、例 `0664`、`0666`) である。`0644` と `0600` は安全とする。 | `config_dir_invalid` |
| G3 | TOML / top-level | UTF-8 不正、parse 不能、top-level の型違反がある。 | `config_invalid` |
| G3a | 共通 key | `instance_root` 又は `key_dir` の欠落、string 以外、非絶対 path、自 instance の値との不一致がある。 | `config_invalid` |
| G3b | 未知 key | §2.1 の 7 key 以外の key がある。 | `config_invalid` |
| G4 | `port` | integer 以外、boolean、0、又は `1..65535` の範囲外である。 | `config_invalid` |
| G5 | `bind` | string 以外、hostname、IPv6、IPv4-mapped IPv6、`0.0.0.0`、先頭空白を含む余分な空白、先頭ゼロ、非 canonical 表記である。 | `config_invalid` |
| G6 | `allow` | list 以外、要素が string 以外、空 list / 空文字、IPv6、IPv4-mapped IPv6、空白、重複、host bit 付き / 非 canonical CIDR、`0.0.0.0/0` と他 network の混在である。 | `config_invalid` |
| G7 | `auth` | string 以外、`none` / `basic` 以外、`Basic` など大小文字の異なる表記である。 | `config_invalid` |
| G8 | `user` | string 以外、空文字、先頭が英小文字以外、英小文字・数字・`_`・`-` 以外、`:`、大文字、改行を含む値、33 byte 以上である。判定は `re.fullmatch` とする。 | `config_invalid` |

現行の reader は `ops.toml` の symlink、非 regular、他 uid、`0o022` 違反を `ConfigError` として扱う (`afx-ops/afx_ops/config.py:79`、`afx-ops/afx_ops/config.py:85`)。本 spec ではこれらを G2 に分類し、production、probe、status の全入口で `config_dir_invalid` に統一する。TOML の中身を読む前に止まるため、`config_invalid` には写さない。

第 2 層は grammar 通過後の組み合わせである。軸は `artifact ∈ {T1,T2}`、`bind ∈ {loopback,nonloop-local,nonloop-absent,lookup-failed}`、`allow ∈ {省略,限定,unrestricted}`、`auth ∈ {none,basic}`、`secret ∈ {無し,安全,不安全}` である。
`nonloop-local` は列挙成功かつ bind が存在する状態、`nonloop-absent` は列挙成功かつ bind が存在しない状態、`lookup-failed` は §5.1 の列挙規則で局所性を決定できない状態を表す。
`unrestricted` は `0.0.0.0/0` だけの singleton である。`secret = 無し` は secret dir 不在又は安全な空 dir、`安全` は安全な dir に grammar を満たす `web.password` が 1 個だけある状態、`不安全` は dir、password、未知 entry のいずれかが安全性検査に違反する状態である。
先行行を除外して読むため行同士は重ならず、2 × 4 × 3 × 2 × 3 の全直積は必ずただ 1 個の最終結果へ到達する。

| 段 | artifact | bind | allow | auth | secret | 最終結果 |
|---:|---|---|---|---|---|---|
| C1 | 任意 | nonloop-local / nonloop-absent / lookup-failed | 省略 | 任意 | 任意 | `allow_required` |
| C2 | T1 | 任意 | unrestricted | 任意 | 任意 | `unrestricted_not_supported` |
| C3 | T1 | 任意 | 省略又は限定 | `basic` | 任意 | `auth_not_supported` |
| C4 | 任意 | lookup-failed | 限定又は unrestricted | 任意 | 任意 | `interface_lookup_failed` |
| C5 | 任意 | nonloop-absent | 限定又は unrestricted | 任意 | 任意 | `bind_not_local` |
| C6 | T1 / T2 | loopback | 省略又は限定、T2 では unrestricted も含む | `none` | 不安全 | `secret_invalid` |
| C6 | T1 / T2 | nonloop-local | 限定、T2 では unrestricted も含む | `none` | 不安全 | `secret_invalid` |
| C6 | T2 | loopback | 省略、限定又は unrestricted | `basic` | 不安全 | `secret_invalid` |
| C6 | T2 | nonloop-local | 限定又は unrestricted | `basic` | 不安全 | `secret_invalid` |
| C7 | T2 | loopback | 省略、限定又は unrestricted | `basic` | 無し | `secret_missing` |
| C7 | T2 | nonloop-local | 限定又は unrestricted | `basic` | 無し | `secret_missing` |
| C7 | T1 / T2 | loopback | 省略又は限定、T2 では unrestricted も含む | `none` | 安全 | `secret_unexpected` |
| C7 | T1 / T2 | nonloop-local | 限定、T2 では unrestricted も含む | `none` | 安全 | `secret_unexpected` |
| C8 | T1 / T2 | loopback | 省略又は限定、T2 では unrestricted も含む | `none` | 無し | 許可 |
| C8 | T1 / T2 | nonloop-local | 限定、T2 では unrestricted も含む | `none` | 無し | 許可 |
| C8 | T2 | loopback | 省略、限定又は unrestricted | `basic` | 安全 | 許可 |
| C8 | T2 | nonloop-local | 限定又は unrestricted | `basic` | 安全 | 許可 |

G3a と G3b は G3 を分けた行であり、G4 以降の番号は変えない。
AC-12 の期待値 fixture は G1〜G8 (G3a、G3b を含む) の各違反 class と C1〜C8 の全直積を両表から機械生成する。generator は共通 key を自 instance の固定値として持つ。この固定値は表の一部であり override ではない。G3a の fixture だけが共通 key を変える。`auth = "Basic"`、`user = "Afx"`、`user = "afx:user"`、`user = "afx\n"`、先頭空白付き bind、共通 key の欠落 / 非絶対 path / 別 instance、未知 key、port 型違反、allow 内 IPv6、空 allow、mixed-unrestricted、password payload 7 / 8 / 32 / 33 byte（それぞれ unsafe / safe / safe / unsafe）の secret 行、`ops.toml` の symlink / 他 uid / directory / mode `0644` (受理) / `0664` / `0666` を必須 fixture とする。

loopback で allow を省略した場合、内部 allow は `127.0.0.0/8` とする。

allow と auth は loopback でも任意に強化できる。
非 loopback では allow と auth のどちらか一方だけを必須にするのではなく、allow を常に必須にする。
auth は allow の代わりではない。

### 2.4 固定 reason

外部へ返す web 固有 reason と rc は次の集合に固定する。
設定値、IP、CIDR、path、header、secret、例外文は reason の後ろへ付けない。

| reason | rc | 条件 |
|---|---:|---|
| `config_invalid` | 71 | TOML、型、共通 key (`instance_root`、`key_dir`)、未知 key、`port`、`bind`、`allow`、`auth`、`user`、`write` (真偽値) の grammar が不正である。`0.0.0.0/0` と他 network の混在を含む。 |
| `allow_required` | 71 | 非 loopback で `allow` key が無い。 |
| `unrestricted_not_supported` | 71 | T1 単独版で `allow = ["0.0.0.0/0"]` を使おうとした。 |
| `auth_not_supported` | 71 | T1 単独版で `auth = "basic"` を使おうとした。 |
| `write_requires_auth` | 71 | `write = true` だが `auth` が `basic` でない。 |
| `write_requires_loopback` | 71 | `write = true` だが bind が loopback でない (TLS は未実装)。 |
| `interface_lookup_failed` | 71 | §5.1 の bounded `ip -j addr show up` が起動不能、timeout、stdout 上限超過、非 0 rc、signal 終了、UTF-8 / JSON / schema 違反のいずれかとなり、bind の局所性を判定できない。 |
| `bind_not_local` | 71 | 数値 IPv4 としては正しい非 loopback bind が、本機の up 状態の interface の global / link unicast IPv4 に存在しない。 |
| `secret_invalid` | 71 | 存在する secret dir 又は `web.password` の owner、mode、型、symlink、size、byte grammar、open / read 検査に失敗したか、許可外の secret 名が存在する。 |
| `secret_missing` | 71 | `auth = "basic"` だが安全な `web.password` が無い。secret dir 不在も含む。 |
| `secret_unexpected` | 71 | `auth = "none"` で安全な `web.password` が存在する。 |
| `listener_invalid` | 71 | production 起動の bind / listen 又は listener 自己検査に失敗した。 |
| `probe_bind_failed` | 73 | probe の実 bind / listen 又は `getsockname()` 一致に失敗した。 |
| `accept_exhausted` | 72 | `EMFILE` / `ENFILE` が accept syscall 成功を挟まず 200 回連続したため listener を閉じる。既存契約を維持する。 |
| `accept_failed` | 74 | 接続単位の errno 集合 (§3.1)、`EAGAIN` / `EWOULDBLOCK` / `EINTR` / `EMFILE` / `ENFILE` 以外の errno が accept syscall から返ったため、reader を解除し listener を閉じて終了する。rc は `accept_exhausted` (72) と分け、journal と終了 code の両方で区別できる。 |

複数の不正が同時にある場合は、次の決定木で最初に該当した reason だけを返す。

1. 既存契約の config dir 不在を `config_dir_missing`、config dir 又は `ops.toml` の filesystem 上の不安全 (§2.3 G2) を `config_dir_invalid` とする。
2. TOML、共通 key、未知 key と各 key の単独 grammar 違反 (G3〜G8) を `config_invalid` とする。
2b. `write = true` で `auth` が `basic` でなければ `write_requires_auth`、bind が loopback でなければ `write_requires_loopback` とする (この順)。
3. 非 loopback の allow key 欠落を `allow_required` とする。
4. T1 では unrestricted、basic の順に capability を検査し、それぞれ `unrestricted_not_supported`、`auth_not_supported` とする。
5. §5.1 の bounded interface 列挙自体の失敗を `interface_lookup_failed`、列挙成功後の不在を `bind_not_local` とする。loopback は列挙しない。
6. 存在する secret dir / entry の安全性と password grammar を先に検査し、違反を `secret_invalid` とする。その後に検証済み `auth` に対する欠落を `secret_missing`、余剰を `secret_unexpected` とする。
7. production listener の作成 / 自己検査を `listener_invalid`、probe の実 bind / listen / 自己検査を `probe_bind_failed` とする。

起動と probe は 1〜6 を同じ関数と順序で評価するため、同じ入力には同じ固定 reason を返す。probe だけが最後の実 bind 失敗を `probe_bind_failed` とする。

T1 専用の capability 2 reason は T2 で到達不能になる。
既存の `config_dir_missing`、`config_dir_invalid`、`startup_internal_error` は rc 71 を維持する。`config_dir_invalid` の意味は §2.3 G2 のとおり `ops.toml` の filesystem 上の不安全まで広げる。
web の secret 検査には汎用の `secrets_failed` を返さず、上表の 3 reason を使う。

## 3. 接続の処理順

### 3.1 allow

`AcceptLoop.accept_ready()` は readiness callback 1 回につき accept syscall を最大 64 回だけ試行し、残りは次の event-loop tick へ譲る。成功接続数ではなく syscall 試行数を予算にする。
readiness 開始時に accept queue 上で許可接続より前に `Q` 件あり、その間の accept syscall が全て成功するなら、その許可接続は最大 `ceil((Q + 1) / 64)` 回の readiness callback で runtime callback へ渡す。
accept 処理と同時に ready になった deadline callback は次の event-loop tick までに実行できなければならない。
accept 直後に accepted socket の `getpeername()` を呼ぶ。
返った peer が 2 要素の IPv4 tuple であることを確認する。
peer IPv4 を正規化済み allow network と照合する。
loopback で allow key を省略した場合は内部 allow `127.0.0.0/8` と照合する。

照合に外れた接続は応答を送らずに close する。
`getpeername()` の失敗又は想定外の形も応答を送らずに close する。
この経路では要求 byte を読まない。
この経路では `_Slot`、aiohttp protocol、transport、worker future を生成しない。
この経路では daemon 呼出しを 0 回にする。

allow を通った接続だけを既存の接続枠上限へ渡す。
現在の枠上限は 16 接続である (`afx-ops/afx_ops/web/runtime.py:33`)。
allow 外の接続はこの 16 枠を消費しない。

accept callback の契約は `(socket, canonical_peer_ipv4)` とする。
runtime は canonical peer IPv4 を `_Slot` の生成時に不変値として保存する。
auth と rate limit はこの値だけを使い、socket、proxy header、Host その他の HTTP header から peer を再導出しない。

peer reject と peer lookup failure はそれぞれ専用 counter だけを増やす。
callback error は `EMFILE` / `ENFILE` の連続回数に含めず、listener を誤って停止させない。

accept errno の扱いは次に固定する。接続単位の errno 集合 (`ECONNABORTED` / `EPROTO` / `ENETDOWN` / `ENOPROTOOPT` / `EHOSTDOWN` / `ENONET` / `EHOSTUNREACH` / `EOPNOTSUPP` / `ENETUNREACH`。accept(2) が再試行を勧めるもの) と一時的な資源不足 (`ENOBUFS` / `ENOMEM`) は接続を生成せず、listener を閉じずに続行するが 1 試行と数える。`EAGAIN` / `EWOULDBLOCK` は 1 試行と数えて callback を正常終了する。`EINTR` は 1 試行と数え、残り予算がある場合だけ再試行する。`EMFILE` / `ENFILE` は以下の backoff へ進む。その他の errno は reader を同期的に解除し、listener を閉じ、`afx-ops: accept_failed` の 1 行だけを出して rc 74 で process を終了する。errno や例外文は出さない。

既存の fd 枯渇契約も維持する。
accept syscall が `EMFILE` 又は `ENFILE` を返したら reader を同期的に解除し、50 ms 後に 1 回だけ再登録する。
accept syscall の成功時点で、後続の peer lookup、allow 判定又は runtime callback の成否にかかわらず fd 枯渇の連続回数を 0 に戻す。
成功を 1 本も挟まず `EMFILE` / `ENFILE` が 200 回連続した場合は reader を解除したまま listener を閉じ、固定 reason `accept_exhausted` を 1 行だけ出して rc 72 で process を終了する。

64 回目の accept syscall が成功した場合は、まず連続回数を reset し、その接続の引渡し又は close を完了してから callback を返す。64 回連続の接続単位の errno でも callback を返し、65 回目の accept syscall は同じ callback で発行しない。これにより同時に ready になった 30 秒 deadline callback は次 tick までに進行できる。
次 tick の callback が直ちに `EMFILE` / `ENFILE` になった場合は、その callback で reader を解除してから 50 ms timer を登録する。64 試行上限による次 tick への譲渡自体は reader を解除・再登録しない。backoff に入った場合だけ timer 満了時に再登録する。
したがって 64 試行境界と fd 枯渇が連続しても、reader は二重登録されず、成功した 64 回目による reset と次の resource error の 1 回目がこの順で観測される。

### 3.2 parse と Host

allow 通過後は既存の request line 2048 byte、header 8192 byte、body 65536 byte、header 64 件、接続 30 秒の上限で parse する。
GET と HEAD だけを route へ進める。
body、Transfer-Encoding、不正な Content-Length、既存の拒否対象は従来どおり拒否する。

全 bind で `Host` header をちょうど 1 個要求する。
非 loopback の値は設定 IPv4 と一致し、loopback の値は設定 IPv4 又は ASCII case-insensitive の `localhost` と一致しなければならない。
port は設定 port と一致する `:<port>` を要求し、設定 port が 80 の場合だけ省略を許す。
数値 IPv4 の表記は設定 `bind` と byte-for-byte で一致させる。
Host の grammar は wire 全体ではなく、HTTP parser が返す field-value に対して適用する。header name と `:` の後及び行末の外側 OWS は parser が除去するため、その wire 表記の完全一致は要求しない。
parser 後の field-value 内の空白、他の hostname、別 port、複数 Host を許さない。
欠落、重複、値違いは GET / HEAD とも 400 とし、daemon を呼ばない。

### 3.3 Basic 認証

Host を通過した後、route 解決と daemon 呼出しより前に認証する。
`auth = "none"` では Authorization を認証には使わない。
`auth = "basic"` では Authorization をちょうど 1 個要求する。
scheme は ASCII case-insensitive の `Basic` とする。
Authorization の wire field-value は `Basic`、ちょうど 1 個の SP (`0x20`)、token の順だけを許す。tab、2 個以上の SP、scheme 又は token の前後の OWS を拒否するため、protocol 層はこの field-value を OWS 正規化前の bytes として認証器へ渡す。
token は最大 88 ASCII byte とし、RFC 4648 の標準 Base64 alphabet と padding を strict mode で decode する。decode 後に標準 Base64 で再 encode した bytes が元の token と一致する場合だけ canonical とする。非 canonical pad bit、余分な padding、URL-safe alphabet を拒否する。
decode 後の credential は最大 65 byte とする。
credential は byte 列 `b"<user>:" + password`（`<user>` は検証済み設定の ASCII bytes）と完全一致しなければならない。
password 内の `:` はそのまま password の一部であり、最初の `:` より後を再分割しない。

rate limit 中でない各試行は、正解 `b"<user>:" + password` 全体と decoded credential 全体をそれぞれ SHA-256 の 32 byte digest にする。
Authorization header が無い要求は、rate limit 中でなければ 401 を返すが認証試行ではない (hash も `compare_digest()` も 0 回、失敗に数えない)。rate limit 中なら header の有無にかかわらず 429 を先に返す (§3.4)。
header がある要求は、重複、scheme 違い、壊れた Base64、区切り無しでも固定の dummy 入力から 32 byte digest を作り、dummy と比較して `hmac.compare_digest()` を 32 byte 対 32 byte でちょうど 1 回行う。
decoded 上限超過も同じ固定 dummy 経路へ入れる。
password 又は credential の可変長 bytes を直接 `compare_digest()` に渡さない。

欠落、重複、scheme 違い、壊れた Base64、decoded 上限超過、username 違い、password 違いは同じ認証失敗として扱う。
通常の認証失敗は 401 を返す。
401 は `WWW-Authenticate: Basic realm="afx"` を必ず持つ。
外部応答、journal、counter の key から失敗形を区別できないようにする。

HEAD の 401 と 429 は本文を持たない。
その `Content-Length` は同じ条件の GET error 本文の長さと一致させる。
この規則は既存の全 error 応答の HEAD 契約 (`afx-ops/afx_ops/web/request.py:217`) を維持する。

### 3.4 rate limit

認証失敗だけを monotonic clock の rolling 60 秒窓へ記録する。
送信元 IPv4 ごとの上限は 5 回である。
process 全体の上限は 100 回である。
最初の 5 回又は 100 回は比較後に 401 を返す。
同じ窓の 6 回目又は全体の 101 回目からは、認証比較をせず 429 を返す。
最古の失敗から 60.000 秒以上経過した時点で、その失敗を窓から除く。
成功しても窓内の失敗履歴を消さない。
Authorization が 1 本も無い要求は 401 と `WWW-Authenticate` を返すが、失敗には数えない (ブラウザの最初の challenge や監視 curl で正規の利用者が締め出されないため)。窓が既に上限なら、その要求にも 429 を返す。Authorization がある要求の形の誤り (壊れた形、重複、誤った password) は数える。

各試行では送信元表を lookup する前に、global queue と全実 IPv4 entry の期限切れ時刻を prune し、空になった実 IPv4 entry を回収する。
各送信元 queue の保持長は最大 5、global queue は最大 100 とする。
429 にした試行はどの queue にも加えない。
global queue が既に上限なら送信元 entry の lookup / allocation より先に 429 とし、新しい entry を作らない。この分岐では既存 entry も評価しない。

429 は整数秒の `Retry-After` を持つ。
global 先行 429 の値は global queue の最古の失敗が期限切れになるまでの秒数だけから計算する。
global が満杯でない場合の送信元 429 は、その送信元 entry の最古の失敗が期限切れになるまでの秒数だけから計算する。
いずれも切り上げた整数で、最小 1、最大 60 とする。同じ送信元の窓も同時に超過していても、global 先行分岐では送信元側との最大値を取らない。

送信元表は実 IPv4 ごとに最大 100 entry とし、overflow bucket は設けない。
各 entry は 60 秒窓の失敗時刻だけを持つ。
entry を作るのは認証比較後に失敗を global queue へ追加する経路だけであるため、非空 entry 数は global queue の失敗数以下となり、100 を超えない。global が満杯なら前段で返すため、101 個目の entry を作らない。
失敗時刻が全て期限切れになった実 IPv4 entry は削除できる。
表の entry 数、各送信元の保持数、全体の保持数は固定上限を超えない。

429 でも daemon 呼出しは 0 回である。
rate limit の key に `X-Forwarded-For`、`Forwarded`、Host その他の header を使わない。

### 3.5 route と記録

allow、parse、Host、auth を全て通った要求だけを既存の route 解決へ渡す。
web principal は引き続き読み取り専用である。
認証失敗を daemon activity 又は event に書かない。

method 不許可の 405 は POST 等の GET / HEAD 以外で観測する。HEAD 自体は許可 method なので 405 へは到達しない。
protocol、request adapter、route dispatch 又は renderer 自身の想定外例外は 500 とする。ただし reply が dict でも必須 key の欠落・型違いで renderer が `KeyError` / `TypeError` / `AttributeError` / `IndexError` / `ValueError` で落ちる場合は schema 不正 response として 502 とする。
daemon client の transport 例外 / timeout、daemon の非 200 reply、code 付き reply、又は期待 schema でない backend reply は 502 とする。
この境界より前に確定した 400 / 401 / 404 / 413 / 429 は内部例外へ読み替えない。
HEAD で到達し得る error status は 400 / 401 / 404 / 413 / 429 / 500 / 502 とし、いずれも同条件の GET と同じ Content-Length、body 0 とする。

peer / auth の security event counter と journal は次の 4 種だけに固定する。

| counter | journal 文 |
|---|---|
| `web_peer_rejected_total` | `afx-ops: web_peer_rejected` |
| `web_peer_lookup_failed_total` | `afx-ops: web_peer_lookup_failed` |
| `web_auth_failed_total` | `afx-ops: web_auth_failed` |
| `web_auth_limited_total` | `afx-ops: web_auth_limited` |

この 4 種の journal は各種につき process lifetime の先頭 10 件だけを出し、11 件目以後は counter だけを増やす。
accept loop の運用 event は security event と別に、次の集合へ固定する。

| counter | 増分 | journal 文と sampling |
|---|---|---|
| `accept_resource_error_total` | `EMFILE` / `ENFILE` ごとに 1 | `afx-ops: accept_backoff`。連続 episode の先頭だけ、かつ process lifetime で最大 10 行。errno は付けない。 |
| `accept_callback_failed_total` | runtime callback の例外ごとに 1 | `afx-ops: accept_callback_failed`。process lifetime の先頭 10 件だけ。例外型・例外文は付けない。 |
| `accept_exhausted_total` | 連続 200 回到達時に 1 | `afx-ops: accept_exhausted` を sampling 枠と独立にちょうど 1 行出して rc 72 で終了する。 |
| `accept_failed_total` | 想定外の accept errno ごとに 1 | `afx-ops: accept_failed` をちょうど 1 行出し、reader 解除と listener close 後に rc 74 で終了する。 |

全 journal 文に IP、port、Host、Authorization、username、password、secret、回数、errno、例外型、例外文を足さない。
aiohttp の access log は引き続き無効にする (`afx-ops/afx_ops/web/runtime.py:54`)。

## 4. 隔離との関係

隔離前の `prebind_listener()` は固定 `127.0.0.1` ではなく、検証済み `bind` と `port` を受け取る。
listener は引き続き隔離前に `socket(AF_INET)`、bind、listen を完了する。
この時点では accept しない。

`check_listener()` は `getsockname()` の address が設定の `bind` と一致することを検査する。
port も設定値と一致することを検査する。
`SO_TYPE`、`SO_ACCEPTCONN`、close-on-exec の検査は維持する (`afx-ops/afx_ops/isolation/accept_loop.py:56`)。

隔離後に処理を開始する順序は変えない。
隔離前に backlog へ入った接続も、Landlock、seccomp、`PR_SET_DUMPABLE=0`、fd 自己検査、server 認証、READY 完了後に初めて accept する。

web の seccomp は新規 `socket(AF_INET, ...)` と `socket(AF_INET6, ...)` を `EACCES` で拒否する (`afx-ops/afx_ops/isolation/profiles.py:113`)。
既存の pre-bind listener に対する trace 固定の `accept4` だけを許す (`afx-ops/afx_ops/isolation/profiles.py:220`)。
この契約は LAN bind 後も緩めない。

Landlock は socket の bind address、accept、peer address を仲介しない。
Landlock は pathname UDS の connect も仲介しないという現行契約を維持する。
したがって LAN 公開の境界は pre-bind、allow、Host、auth、seccomp の組み合わせで作る。

設定収集、secret dir / file の検査と password の読み込みを完了して `FeaturePlan` を固定した後、secret 関連 fd を全て閉じてから listener を pre-bind する。
interface 列挙の `ip` 子 process は設定収集の中で終了と回収 (`waitpid`) を完了し、その pipe fd を pre-bind より前に閉じる。
fd 整理と隔離の自己検査時点で保持を許す fd は `{0, 1, 2, listener, notify}` だけとし、secret dir fd、password fd、config fd、interface 列挙の pipe fd を残さず、未回収の子 process も残さない。
`READY=1` の送信後は既存契約どおり notify fd も閉じる。

## 5. probe と enable / ウィザード

### 5.1 probe

`afx-ops probe web` は state dir と stage file を作らない。
stdout は成功時も失敗時も空とする。
stderr は失敗時に `afx-ops: <固定 reason>` の 1 行だけとする。
secret、設定値、IP、CIDR、path、例外文を出さない。

interface 列挙は 1 実装を `afx-ops/afx_ops/interfaces.py` に置き、probe、production 起動時の局所性検査、`afx-ops interfaces` が共用する。本体ウィザードは package を直接 import せず、後述の `afx-ops interfaces` bounded subprocess 契約だけを通じて同じ結果を使う。
列挙は iproute2 の `ip -j addr show up` を bounded subprocess として 1 回だけ実行して得る。interface ごとに address を 1 個だけ返す `SIOCGIFADDR` では secondary address を列挙できないため、ioctl 方式は採らない。
executable は固定の絶対 path 候補 `/usr/sbin/ip`、`/sbin/ip`、`/usr/bin/ip`、`/bin/ip` の順で最初に見つかった regular file とし、`PATH` は使わない。候補が全て無い場合は列挙失敗とする。
argv はちょうど `(<resolved-ip>, "-j", "addr", "show", "up")` の配列とし、shell を介さない。stdin は閉じ、stderr は捨て、cwd は `/`、env は `LC_ALL=C` だけとする。
timeout は 5 秒、stdout は 65536 byte を上限とし、超過した時点で読取りを打ち切る。timeout と上限超過では子 process を kill し、いずれの終了経路でも `waitpid` で回収してから pipe fd を閉じる。
起動不能、timeout、stdout 上限超過、非 0 rc、signal 終了、UTF-8 不正、JSON 不正、下記 schema 違反は全て列挙失敗とし、部分結果を使わず固定 reason `interface_lookup_failed` で停止する。手入力 fallback と別実装 (ioctl、netlink) への切替えは設けない。

`ip -j` の出力 schema は次のとおり検査する。top-level は JSON array とする。各要素は object で、1 以上の整数 `ifindex`、空でない文字列 `ifname`、array `addr_info` を持つ。`addr_info` の各要素は object とし、`family` が文字列 `inet` の要素だけを検査する。その要素は canonical な数値 IPv4 の文字列 `local` と、0〜32 の整数 `prefixlen` を持たなければならない。`family` が `inet` 以外又は欠落した要素は無視する。上記以外の key は無視する。`ifname` は probe、production、`afx-ops interfaces` の共通実装で必須とする。端末への表示では `[a-zA-Z0-9_.-]` 以外の各文字を `?` に置換するが、局所性検査と JSON の値そのものは変えない。
`ip` の出力は iproute2 の版で key が増減するため、`afx-ops interfaces` の自前 schema と違って未知 key を拒否しない。必須 key の欠落と型違反だけを列挙失敗にする。1 個の `ifindex` に複数の `inet` 要素があれば、secondary address を含めて全てを候補へ入れる。

scope は `ip` の `scope` 文字列に依存せず address 範囲から判定する。`169.254.0.0/16` は `link`、`127.0.0.0/8` は `loopback`、それ以外の unicast IPv4 は `global` とし、loopback、multicast、unspecified、broadcast は候補にしない。
候補は `(scope の順 global, link, ifindex, address)` で安定 sort し、重複 address は最小 ifindex の 1 件に正規化する。

`afx-ops interfaces` は本体と afx-ops の独立 package 境界を保つ列挙専用 command とする。絶対 path の executable を使い、argv はちょうど `(<resolved-afx-ops>, "interfaces")`、stdin は閉じ、secret を argv、env、stdin に渡さず、config / state / secret dir を読まず書かない。本体側は 10 秒で timeout し、stdout は 65536 byte を上限として超過時点で打ち切る。内側の `ip` の timeout 5 秒より長くするのは、`ip` の timeout が先に `interface_lookup_failed` の固定出力へ写されるようにするためである。どちらの timeout でも結果は `interface_lookup_failed` になる。成功契約は rc 0、stderr 空、stdout が UTF-8 の改行 1 個で終わる次の versioned JSON object 1 個である。

```json
{"interfaces":[{"address":"192.168.1.10","ifindex":2,"ifname":"enp6s0","scope":"global"}],"version":2}
```

top-level key は `interfaces` と `version` だけ、entry key は `address`、`ifindex`、`ifname`、`scope` だけとする。`version` は整数 2、`ifindex` は 1 以上の整数、`ifname` は空でない文字列、`address` は canonical な非 loopback unicast IPv4、`scope` は `global` 又は `link` とし、entry は前記の安定 sort 済みで address 重複を許さない。列挙失敗時は rc 71、stdout 空、stderr `afx-ops: interface_lookup_failed\n` だけとする。本体は nonzero rc、signal、timeout、stdout 上限超過、stderr 契約違反、UTF-8 / JSON / schema / sort 違反を全て固定 reason `interface_lookup_failed` に写像し、子 process の出力や例外文を追加しない。この subprocess は probe と同じ有界呼出し helper を使う。

probe は §2.4 の決定木と同じ順序で次を検査する。

1. config dir と `ops.toml` の filesystem 上の安全性 (§2.3 G2) を検査し、TOML を読み、`port`、`bind`、`allow`、`auth`、`user` の全単独 grammar を検査する。
2. 非 loopback の allow key 必須条件を検査する。
3. T1 artifact では unrestricted、basic の順に capability を検査する。T2 ではこの段を通過する。
4. 非 loopback bind が上記共通列挙結果の global / link unicast IPv4 として実在することを検査する。production 起動時の実在確認も同じ module と同じ subprocess 契約を使う。列挙不能は `interface_lookup_failed`、列挙成功後の不在は `bind_not_local` とする。
5. secret dir が存在すれば owner / mode を検査し、検査済み dir fd から許可外 entry の不在と `web.password` の owner、通常 file、mode `0600`、size、byte grammar を検査する。unsafe は auth にかかわらず `secret_invalid` とする。
6. 検証済み auth に従い、`basic` の欠落を `secret_missing`、`none` の安全な残骸を `secret_unexpected` とする。`none` の secret dir 不在は許可する。
7. 指定 address と port へ実際に bind + listen する。
8. `getsockname()` が指定 address と port に一致することを検査して close する。

probe は listener を accept しない。
probe は password の正否をネットワーク経由で試さない。
実 bind / listen 又は `getsockname()` 不一致は `probe_bind_failed` とする。

### 5.2 enable / 対話ウィザード

有効化済みの web の設定変更は §5.4 の `afx ops web reconfigure` で行う。`afx ops web disable` → `afx ops web enable --ask` の 2 command も引き続き使える。disable 後の enable は後述の前処理を終えてから既存の enable 契約どおり新しい `staged` から始まり、principal が enroll 済みでも afx を停止して再起動するため、ペーパー運用は数十秒停止し得る。「enroll 済みなら止めない」fast-path は本 spec の目標に含めない。

`afx ops web enable` は `--ask`、`--non-interactive`、`--config-file <path>`、`--password-file <path>`、`--secret-action remove|keep|install|absent` を受け付ける。`--non-interactive` は stdin / stdout の TTY 判定より常に優先する。

`--ask` は未設定又は terminal `disable/disabled` から始める新規 enable だけで受理し、既存値があれば各 prompt の角括弧内の初期値として表示しつつ、port、公開範囲、bind、allow、auth、user、必要な secret 操作を省略せず再質問する。terminal `enable/enabled` での `--ask` は config、secret、stage、unit を一切変更せず rc 1、固定 reason `already_enabled` とし、固定案内 `設定の変更は afx ops web reconfigure` を出す。未終端 enable / disable 中は従来どおり rc 1、固定 reason `invalid_state` で無変更とする。

CLI の許容組み合わせを次に固定する。表外の組み合わせ、同じ option の重複、値を欠く option は rc 2 `setup_input_required` で、config / secret / stage を書かない。

| mode | 必須 | 許可 | 禁止 |
|---|---|---|---|
| 初回の対話 enable | なし | 完全な既存設定。無ければ不足項目だけを質問する。 | `--config-file`、`--password-file`、`--secret-action` |
| `--ask` | TTY | 既存値を角括弧内の初期値として全項目を質問する。 | `--non-interactive`、`--config-file`、`--password-file`、`--secret-action` |
| 初回の非対話 enable | `--non-interactive --config-file <path> --secret-action <value>` | 下表が要求するときだけ `--password-file <path>` | `--ask` |
| 対話 reconfigure (§5.4) | TTY | 既存値を角括弧内の初期値として全項目を質問する。 | `--ask`、`--config-file`、`--password-file`、`--secret-action` |
| 非対話 reconfigure (§5.4) | `--non-interactive --config-file <path> --secret-action <value>` | 下表が要求するときだけ `--password-file <path>` | `--ask` |

上表の option grammar を通過した後の入口は、stage、TTY、flag の組で次に固定する。stage の判定を TTY の判定と probe より先に行う。現行の `interactive_enable` は stage を見る前に設定収集と probe を行う (`src/agentic_fx/ops_setup/interactive.py:145`、`:166`) ため、この順序を改める (§6)。「TTY 有」は stdin と stdout の両方が TTY である状態を表す。「完全な設定」は既存の `ops.toml` と secret が §2 の grammar と組み合わせを満たし、質問なしで前処理へ進める状態を表す。
reconfigure の列の flag は §5.4 の flag を表す。reconfigure の `--ask` は上表の option grammar で rc 2 `setup_input_required` となり入口表へ到達しないため、該当欄を「—」とする。

| stage | TTY | flag | `afx ops web enable` | `afx ops web reconfigure` |
|---|---|---|---|---|
| 未設定又は terminal `disable/disabled` | 有 | 無し | 完全な設定なら要約 1 行を表示し、「このまま / 変更する」を 1 問だけ聞く。「このまま」は前処理へ進み、「変更する」は `--ask` と同じ全項目を質問する。不足があれば要約を出さず、不足項目だけを質問する。 | rc 1 `not_enabled` で無変更とする。 |
| 未設定又は terminal `disable/disabled` | 無 | 無し | 完全な設定なら要約 1 行だけを表示し、質問せずに前処理へ進む。不足があれば rc 2 `setup_input_required` で無変更とする。 | rc 1 `not_enabled` で無変更とする。 |
| 未設定又は terminal `disable/disabled` | 有 | `--ask` | 既存値を角括弧内の初期値として全項目を質問する。 | — |
| 未設定又は terminal `disable/disabled` | 無 | `--ask` | rc 2 `setup_input_required` で無変更とする。 | — |
| 未設定又は terminal `disable/disabled` | 有 / 無 | `--non-interactive` | 入力 file と action だけで前処理へ進み、目標設定の要約 1 行だけを表示する。TTY は見ない。 | rc 1 `not_enabled` で無変更とする。 |
| 未終端 enable | 有 / 無 | 無し | 既存の `staged` から状態機械を再開する。config と secret は書かない。 | rc 1 `invalid_state` で無変更とする。 |
| 未終端 enable | 有 / 無 | `--ask` | rc 1 `invalid_state` で無変更とする。 | — |
| 未終端 enable | 有 / 無 | `--non-interactive` | rc 1 `invalid_state` で無変更とする。 | rc 1 `invalid_state` で無変更とする。 |
| 未終端 disable | 有 / 無 | 無し又は `--non-interactive` | rc 1 `invalid_state` で無変更とする (既存契約)。 | rc 1 `invalid_state` で無変更とする。 |
| 未終端 disable | 有 / 無 | `--ask` | rc 1 `invalid_state` で無変更とする (既存契約)。 | — |
| terminal `enable/enabled` | 有 | 無し | probe も質問もしない。既存の実物照合へ進み、本節末尾の設定検査に従う。 | §5.4 の入口照合を通った後、既存値を角括弧内の初期値として全項目を質問する。 |
| terminal `enable/enabled` | 無 | 無し | probe も質問もしない。既存の実物照合へ進み、本節末尾の設定検査に従う。 | rc 2 `setup_input_required` で無変更とする。 |
| terminal `enable/enabled` | 有 / 無 | `--ask` | rc 1 `already_enabled` で無変更とし、固定案内 `設定の変更は afx ops web reconfigure` を出す。 | — |
| terminal `enable/enabled` | 有 / 無 | `--non-interactive` | rc 1 `already_enabled` で無変更とし、固定案内 `設定の変更は afx ops web reconfigure` を出す。 | §5.4 の入口照合を通った後、入力 file と action だけで進む。TTY は見ない。 |

非対話入力は現在値から目標を推測しない。`--config-file` は目標の web 5 key (`port`、`bind`、`allow`、`auth`、`user`) だけを持つ TOML であり、§2 の grammar と組み合わせを満たさなければならない。共通 key (`instance_root`、`key_dir`) は writer が instance から注入するため、入力には書かせない。入力に共通 key があれば `setup_input_invalid` で無変更とする。`--secret-action` の許容組み合わせは次のとおりである。

| 目標 auth | 検査済み live secret | action | password file | 結果 |
|---|---|---|---|---|
| `basic` | 安全な `web.password` | `keep` | 禁止 | 既存 password を保持する。 |
| `basic` | 無し又は安全 | `install` | 必須 | 入力 password を atomic 保存する。安全な既存 file があれば置換する。 |
| `none` | 安全な `web.password` | `remove` | 禁止 | unlink → secret directory fsync を実行する。 |
| `none` | 無し | `absent` | 禁止 | secret を変更しない。 |
| 任意 | 不安全 | 任意 | 任意 | `secret_invalid` で無変更停止し、自動修復しない。 |

表外の action、必要な password file の欠落、不要な password file、`keep` / `remove` / `absent` と `--password-file` の併用は rc 2 `setup_input_required` で無変更とする。これにより port-only 設定と安全な残骸 password の非対話回復は `--secret-action remove` で明示できる。
対話では、安全な既存 password を持つ Basic の「維持」が `keep`、再設定が `install`、none を選んで既存 password を明示削除する経路が `remove`、none で secret が無い経路が `absent` に対応する。既存 password が無い Basic は維持の問いを出さず、再設定の収集を行う。不安全 secret は両経路とも `secret_invalid` で停止する。

`--config-file` は `O_RDONLY|O_CLOEXEC|O_NOFOLLOW` で 1 回だけ open し、実効 uid 所有の regular file、`st_mode & 0o022 == 0` (group / other writable でない)、size 1〜65536 byte であることを fd の `fstat()` で検査する。mode `0644` と `0600` は受理し、`0664`、`0666`、`0660` は拒否する。同じ fd から最大 65537 byte の有界 read を 1 回だけ行い、読取り前後の device / inode / size / owner / mode が変化した場合と、短い read、上限超過、symlink、非 regular、他 owner、group / other writable、UTF-8 / TOML 違反を `setup_input_invalid` で拒否する。path は再 open せず、読取り中に path が差し替えられても開いた fd の同一内容だけを採用する。診断へ path や内容を出さない。

`--password-file` は `O_RDONLY|O_CLOEXEC|O_NOFOLLOW` で 1 回だけ open し、実効 uid 所有の regular file、mode `0600` ちょうどであることを fd の `fstat()` で検査する。同じ fd から最大 34 byte の有界 read を 1 回だけ行い、読取り前後の device / inode / size / owner / mode が変化した場合と、短い read、symlink、非 regular、他 owner、mode 違反を `secret_invalid` で拒否する。raw file は visible ASCII 8〜32 byte、又はその末尾に LF 1 byte だけを加えた 9〜33 byte とする。末尾 LF がちょうど 1 個なら除去してから 8〜32 byte の `0x21..0x7e` を検査する。CRLF、LF 2 個、途中の改行、space、tab、他の C0 / DEL、非 ASCII を拒否する。path は再 open せず、読取り中の path 差替えは採用しない。mode `0600` ちょうどの要求は `st_mode & 0o022 == 0` を含むため、`--config-file` と同じく group / other writable な file (`0664`、`0666` を含む) を拒否する。読んだ内容は後述の前処理 (a) で live の `web.password` へ書き切り、path は stage、記録、再実行のどこにも残さない。

対話時の質問順は次に固定する。

1. enable で既存の設定が完全な場合は、最初に要約 1 行を表示し、「このまま / 変更する」を 1 問だけ聞く。「このまま」は 2〜9 を飛ばして 10 へ進む。「変更する」は `--ask` と同じく既存値を角括弧内の初期値として 2〜9 を全て質問する。設定が完全でない場合は要約を出さず 2 へ進む。reconfigure はこの 1 問を出さず、常に 2〜9 を全て質問する。
2. `port [8788]:` の形で port を尋ねる。
3. `公開範囲 [1] 自機のみ [2] LAN [1]:` の形で尋ねる。
   自機のみを選んだ場合も `認証 [1] なし [2] Basic 認証 [1]:` を尋ねる (既存の設定が Basic ならその番号が初期値)。Basic を選べば 6 と 8 の資格情報の質問へ進み、なしを選べば 9 に従う。書込みが有効な web の reconfigure では認証を Basic に固定し、`なし` を出さず、Basic の資格情報 (維持 / 再設定) だけを尋ねる。LAN の質問 (4〜8) は変えない。非対話の `--config-file` の入力は変えない。
4. LAN なら、`この PC のどの IP アドレスで待ち受けるかを選んでください（他の PC はこのアドレスにアクセスします）。` と 1 行を表示してから待受 address を候補から選ばせる。候補は `192.168.1.30 (enp6s0)` の形で interface 名を添え、選択済み又は 1 候補の値は角括弧内に示す。
5. LAN なら `アクセス制限 [1] 許可 IP [2] Basic 認証 [3] 両方 [4] なし (到達できる全 IPv4) [1]:` を尋ねる。
6. Basic 認証を選んだ時点で、検査済みの安全な既存 `web.password` がある場合だけ、直ちに `現在の Basic 認証を [1] 維持する [2] 再設定する` を尋ねる。維持は user と password を不変にし、表示せず、非対話 `--secret-action keep` と同義とする。再設定、又は既存 password が無い場合は 8 で username と secret を収集する。
7. 許可 IP 又は両方なら allow の IPv4 / CIDR を入力させる。既存値は角括弧内に示す。
8. Basic 認証又は両方で 6 が再設定又は password 無しとなった場合は、`ユーザー名 [<既存の user、無ければ afx>]:`、続けて `パスワード (空 Enter で自動生成):` を尋ねる。空 Enter は新たな 22 文字の生成値を使う。手入力なら直後に `もう一度:` を尋ね、異なれば password の質問へ戻る。user と password の grammar 外入力、不一致はいずれも再質問し、合計の失敗が 3 回目なら以後書かず rc 1 `setup_aborted` とする。password の値又は伏字を初期値として表示しない。 ユーザー名の文法違反、password の文法違反、再確認の不一致のそれぞれで、`afx ops: setup_input_invalid` の次の行に理由の固定文 (ユーザー名の規則 / パスワードの規則 / 一致しない) と `あと N 回入力できます。` を stderr に出す (3 回目は出さずに `setup_aborted`)。
9. 目標が `auth = "none"` で安全な既存 `web.password` がある場合は `secret_action=remove` を提示し、利用者が `none` を明示的に再選択した場合だけ削除する。
10. 後述の前処理 (a) secret、(b) config の順に live へ atomic 保存し、probe を実行する。enable では probe が成功した後に初めて (c) enable の `staged` record を作る。reconfigure は (c) を行わず、§5.4 の手順に従う。

要約は次の固定形の 1 行とする。

```text
web: 待受 <bind>:<port> / 公開 <範囲> / 認証 none
web: 待受 <bind>:<port> / 公開 <範囲> / 認証 basic (<user>)
```

`<範囲>` は bind が loopback なら allow にかかわらず `自機のみ` とする。
非 loopback では、`0.0.0.0/0` 以外の allow なら `許可範囲 <N> 件`、`allow = ["0.0.0.0/0"]` なら `到達できる全 IPv4` とする。N は allow の要素数であり、単一 IPv4 も CIDR も 1 件と数える。
例は `web: 待受 192.168.1.10:8788 / 公開 許可範囲 3 件 / 認証 basic (afx)` である。
要約 1 行だけを stderr に固定する。1 問の確認 prompt と §5.2 の質問 2〜9 の表示は既存の `ConsoleIO.ask()` の出力先 (stdout) を変えない。stdout に機械可読の契約を持つのは既存の `web: <stage>` と §5.4 の `web: reconfigured` の 2 行だけであり、先頭語 `web:` で始まる要約を stdout に出さないことで、この 2 行と混ざらないようにする。prompt の文は `web:` で始めない。
要約に allow の個別要素、password の値、secret の有無と path を出さない。
1 問の固定文は `この設定で有効化します。[1] このまま [2] 変更する` とする。
空回答は「このまま」とする。EOF 又は明示取消しは何も書かずに rc 1 `setup_aborted` とする。
非対話 (TTY 無・flag 無しの完全な設定と `--non-interactive`) は要約 1 行を表示するだけで質問しない。`--non-interactive` の要約は `--config-file` の目標設定から作る。
`afx init` は web の設定を `interactive_enable` に委ねる (`src/agentic_fx/setup/wizard.py:2226`、`src/agentic_fx/setup/post_start.py:101`)。
そのため `afx init` の再実行でも、web が未設定又は terminal `disable/disabled` で設定が完全なら、要約と 1 問が出る。terminal `enable/enabled` なら上の入口表どおり質問しない。

LAN の候補列挙は §5.1 の `afx-ops interfaces` bounded subprocess だけを使い、その afx-ops 内部の共通実装 (bounded `ip -j addr show up`) が返す global と link の非 loopback unicast IPv4 を候補にする。本体から `afx_ops.interfaces` を import しない。
候補は `(scope の順 global, link, ifindex, address)` で安定 sort する。
1 候補ならそれを角括弧内に示し、複数候補なら利用者の明示選択を必須にする。
候補が無ければ `bind_not_local`、列挙 command が固定失敗を返すか bounded subprocess 契約に違反したら `interface_lookup_failed` で停止する。対話 / 非対話とも手入力 fallback は設けない。

「アクセス制限」の選択肢は次の 4 個に固定する。

| 選択肢 | 初期選択 | 書く設定 |
|---|---|---|
| 許可 IP | `[1]` | `allow` に非空の限定 list、`auth = "none"` |
| Basic 認証 |  | `allow = ["0.0.0.0/0"]`、`auth = "basic"` |
| 両方 |  | `allow` に非空の限定 list、`auth = "basic"` |
| なし (到達できる全 IPv4) |  | `allow = ["0.0.0.0/0"]`、`auth = "none"` |

「許可 IP」と「両方」は非空の allow 入力まで完了条件にする。空回答を unrestricted 又は取消しと解釈せず再質問する。
「なし (到達できる全 IPv4)」では、確認前に固定の 1 行 `LAN、VPN、port-forward 等を含め、このアドレスへ到達できる全 IPv4 source が戦略の diff を読めます` を表示し、その後で `yes` の明示入力を要求する。`yes` 以外、未確認、EOF、取消しでは設定を書かない。

生成 password は CSPRNG の random 16 byte を padding なし base64url にする。端末へ表示するのは、前処理 (a) で live の `web.password` への rename と directory fsync が完了した後の 1 回だけとし、その表示行には `ユーザー名: <user>` を添える。再実行では再表示しない。ログ、stage、ウィザードの記録へ残さない。
`web.password` は同じ directory 内の一時 file へ mode `0600` で書き、file fsync、atomic rename、directory fsync の順で保存する。`ops.toml` も同じ directory の一時 file への完全な write、file fsync、atomic rename、directory fsync で保存する。一時 file 名は現行 writer と同じ `.<name>.<32 hex>.tmp` の形とする (`src/agentic_fx/ops_setup/feature_config.py:252`)。

初回 enable は既存設定と secret の組み合わせが完全なら候補 UI を出さず、要約と 1 問だけを出す。「変更する」と `--ask` だけが全項目を再質問する。
`auth = "none"` と安全な残骸 `web.password` の組み合わせは自動削除も自動 basic 化もしない。対話では auth の選択へ戻し、利用者が `none` と remove を明示した場合だけ unlink → secret directory fsync を行う。EOF、取消し、又は明示選択なしでは何も削除しない。

probe 失敗時の再質問は次に固定し、無関係な値を再質問しない。

| reason / 内部分類 | 動作 |
|---|---|
| `config_invalid` / `allow_required` | 該当設定だけを再質問する。 |
| `bind_not_local` | 列挙済み候補から bind を再質問する。 |
| `probe_bind_failed` | port、次に bind を再質問する。port 占有を bind 選択だけで繰り返さない。 |
| `secret_missing`、又はこの run で入力した password の byte grammar 違反 | auth と secret を再質問する。入力段の grammar 外入力は 3 回の上限に数える。 |
| 既存 secret dir / file の owner、mode、symlink、型、未知 entry、size、byte grammar 違反 | 固定 reason `secret_invalid` で何も変更せず直ちに停止する。所有者・mode・型を利用者が直すか、停止中に対象を退避してから同じ enable を再実行する固定手順だけを案内し、path や内容は出さない。旧 33〜128 byte password は削除してから reconfigure で再設定するか、`--non-interactive --secret-action install --password-file <path>` を使う。 |
| `secret_unexpected` | auth を再質問する。none を維持する場合は明示 remove を、basic を再選択する場合は user と password を再質問する。 |
| `interface_lookup_failed` | 再試行又は手入力で迂回せず、その試行を直ちに終了する。 |

probe は初回を含め最大 3 回とする。3 回目も失敗した場合は最後の固定 reason を返す。全質問で EOF 又は明示取消しを受けた場合は以後書き込まず rc 1 `setup_aborted` とする。

enable の前処理は状態機械の外で完結させ、`staged` を作る前に config と secret の material を確定する。staging file と stage の phase は増やさない。
前処理は stage が未設定又は terminal `disable/disabled` の fresh enable でだけ行う。この間 web は起動していないため、中間状態が公開されることはない。
前処理は既存の setup lock (`data/ops/setup.lock`、`src/agentic_fx/ops_setup/setup_lease.py:18`) を保持したまま行い、2 個の enable が前処理を交互に進めることはない。
順序は次に固定する。

1. 前処理 (0): stage 判定の直後、live の config と secret を検査又は質問に使う前に、secret dir と config dir の検査済み dir fd 上で、名前が `.web.password.<32 hex>.tmp` 又は `.ops.toml.<32 hex>.tmp` に完全一致し、実効 uid 所有の regular file である entry だけを `unlinkat` で除去し、directory fsync を行う。同じ名前の symlink、他 uid、非 regular は除去せず、secret dir なら `secret_invalid`、config dir なら `config_dir_invalid` で無変更停止する。
2. 前処理 (a): 目標の secret を live の secret dir に反映する。`install` と生成・入力 password は一時 file → file fsync → rename → directory fsync で mode `0600` の `web.password` を書く。`remove` は unlink → directory fsync とする。`keep` と `absent` は何もしない。生成 password の表示はこの (a) の directory fsync の完了後に 1 回だけ行う。
3. 前処理 (b): 目標の `ops.toml` を一時 file → file fsync → rename → directory fsync で書く。内容が live と byte 一致なら書かない (`src/agentic_fx/ops_setup/feature_config.py:249`)。
4. probe を実行する。失敗時は §5.2 の再質問表に従い、変わった項目だけ (a) と (b) をやり直す。3 回失敗、EOF、取消しでは、完了済みの (a) と (b) を巻き戻さずに終了し、stage は作らない。
5. 前処理 (c): probe 成功後に初めて enable の `staged` record を durable 保存し、既存の状態機械に入る。`staged` 以後の再開は config と secret を書かず、live の実物を検査して進む。

各点で crash した場合の live の状態と再実行の動作は次に固定する。stage は (c) まで作らないため、(c) 前の再実行は全て未設定又は terminal `disable/disabled` からの fresh enable となり、`--ask` も受理する。

| crash 点 | live の状態 | 再実行の動作 |
|---|---|---|
| (0) 又は (a) の rename 前 | 旧 secret と旧 config のまま。secret の一時 file が残り得る。 | (0) が一時 file を除去し、最初から実行する。 |
| (a) の rename 後、directory fsync 又は表示の前 | 新 secret 又は旧 secret と、旧 config。生成 password は表示されていない。 | 次行の「(a) 後 (b) 前」と同じとする。password を見ていない利用者は再実行時に「再設定」を選び、空 Enter で再生成するか手入力する。 |
| (a) 後 (b) 前、`none → basic` | `auth = "none"` と安全な `web.password` の組であり、production と probe は `secret_unexpected`。 | 対話の再実行は auth を再質問し、none を維持して明示 remove するか、basic を再選択して user と password を再質問する。非対話は同じ `--config-file`、`--secret-action install`、`--password-file` で再実行でき、live の安全な secret は install の受理条件を満たす。 |
| (a) 後 (b) 前、`basic → none` | `auth = "basic"` と secret 無しの組であり、production と probe は `secret_missing`。 | 対話の再実行は不足項目として auth と secret を質問する。非対話は現在値から推測しないため、利用者が live の状態に合う `--secret-action absent` を明示して再実行する。 |
| (a) 後 (b) 前、password 置換又は `none + 安全な残骸 → none` | 旧 config と新しい secret 状態の組は整合する。 | 完全な設定として要約と 1 問 (「このまま」) を経て進み得る。置換した password を見ていない場合は「変更する」又は `--ask` で「再設定」を選び、空 Enter により再生成する。 |
| (b) の rename 前 | 新しい secret 状態と旧 config。config の一時 file が残り得る。 | (0) が一時 file を除去し、上記「(a) 後 (b) 前」の該当行と同じとする。 |
| (b) 後 (c) 前 | 完全な目標の config と secret。 | flag 無しの再実行は完全な設定として要約を表示し、対話では 1 問の「このまま」を経て probe → (c) へ進む。生成 password は再表示しない。 |
| (c) 後 | 未終端 enable の `staged`。 | flag 無しの enable だけが既存の状態機械を再開する。`--ask` と `--non-interactive` は `invalid_state` で無変更とする。 |

`--password-file` の内容は (a) で書き切るため、再実行は path を再 open しない。非対話の再実行では利用者が同じ又は新しい入力 file を明示的に渡す。
unsafe な手置き secret は (0) の一時 file 以外を自動修復しない。

terminal `enable/enabled` の flag 無し enable は、probe も質問もせずに既存の実物照合 (`src/agentic_fx/ops_setup/stages.py:353`) へ進む。
実物照合が「afx が稼働中で ops-web が inactive」を見て `installed` へ戻そうとする場合は、その前に副作用の無い設定検査を行う。
設定検査は §5.3 の status と同じ本体側の reader で、§2.3 の G1〜G8 と C1〜C8 を評価する。非 loopback の局所性は §5.1 の `afx-ops interfaces` で判定し、port の bind は行わない。
設定検査の結果が許可 (C8) でなければ、afx と ops-web に stop、start、`ensure_active` を送らず、stage file にも書かない。rc 1 `invalid_state` と固定案内 `afx ops web reconfigure を再実行する` を返す。
この拒否は既存の `_verify_resumed` の失敗記録 (`src/agentic_fx/ops_setup/stages.py:372`、`:377`) を通さない。
中断した reconfigure が残した中間の組 (`secret_unexpected` / `secret_missing`) と grammar 違反は、この設定検査で止まる。そのため flag 無しの enable が afx を止める経路 (`src/agentic_fx/ops_setup/stages.py:278`) に入らない。
設定検査の結果が許可なら、既存契約どおり `installed` から afx と ops-web を起動する。
afx が稼働中でない場合と ops-web が active の場合は設定検査をせず、既存契約どおり無変更で `web: enabled` を出す。

### 5.3 status

`afx ops web status` は既存の stage / unit 行に続けて公開範囲を 1 行だけ出す。
検証済み設定を読める場合の形式は `web-access: bind=<IPv4>:<port> allow=<restricted|unrestricted|loopback-default> auth=none write=<on|off>` 又は `web-access: bind=<IPv4>:<port> allow=<restricted|unrestricted|loopback-default> auth=basic user=<user> write=<on|off>` に固定する。
`restricted` は `0.0.0.0/0` 以外の allow がある状態、`unrestricted` は明示値 `0.0.0.0/0`、`loopback-default` は loopback bind かつ allow 省略を表す。
この行に allow の個別 IP、password、secret の存在又は path を出さない。`user` は秘密ではないため Basic 時だけ出す。

設定を安全に解釈できない場合は `web-access: unavailable reason=<固定 reason>` とし、bind、port、allow、auth、path を一切出さない。status は先に stage を読み、stage 不在又は terminal `disable/disabled` なら config dir と `ops.toml` の有無や内容にかかわらず reader を呼ばずに `not_configured` とする。それ以外の stage では必ず共有 reader を呼び、その最終 reason をそのまま出す。したがって `config_dir_missing` (G1) が出るのは stage が未設定でも disabled でもないときだけであり、同じ filesystem 状態でも stage によって `not_configured` と `config_dir_missing` に分かれる。これは AC-12 の fixture に stage 条件 (terminal `enable/enabled`) を固定することで一意にする。reason は、この `not_configured` と、§5.2 と同じ共有 reader が §2.3 の G 層と C1〜C7 表で返す最終 reason 1 個 (§2.4 の集合、`config_dir_invalid`、`config_invalid`、`allow_required`、`secret_invalid`、`secret_missing`、`secret_unexpected` などの config / secret 系) に限る。status は §5.2 末尾の設定検査と同じく、非 loopback の局所性を §5.1 の `afx-ops interfaces` で判定する (`interface_lookup_failed`、`bind_not_local` を出し得る) が、port の bind と listen はしないので、§2.4 の `probe_bind_failed`、`listener_invalid`、`accept_*` と `startup_internal_error` を出さない。status が secret を見るのは reader と同じ存在と安全性の検査だけであり、password の値を読まず、表示もしない。

| 状態 | status 行 |
|---|---|
| stage 不在又は terminal `disable/disabled` (config dir と `ops.toml` の状態を問わない) | `web-access: unavailable reason=not_configured` |
| 上記以外の stage で config dir 不在 (G1) | `web-access: unavailable reason=config_dir_missing` |
| config dir は安全だが `ops.toml` 不在、TOML 又は key grammar が不正 (G3〜G8。`ops.toml` 不在は現行 reader と同じく `config_invalid`) | `web-access: unavailable reason=config_invalid` 等、G 層の最終 reason |
| config dir 又は `ops.toml` の owner、mode、symlink、型が不安全 (G2) | `web-access: unavailable reason=config_dir_invalid` |
| grammar は通るが組が不正 (C1〜C7、例: 非 loopback で allow 欠落、`auth = "basic"` で安全な password 無し) | `web-access: unavailable reason=allow_required` / `secret_missing` 等、C 表の最終 reason |
| terminal `enable/enabled` かつ設定が正常 (C8) | 上記の `bind=... allow=... auth=...` 形式 |

reason の集合と優先順は AC-12 の 4 入口対照で status も同じ fixture から検証する。AC-12 の fixture は stage を terminal `enable/enabled` に固定し、stage 不在 / disabled の `not_configured` は AC-30 だけで観測する。status の reason は reader の結果をそのまま出すので、status 固有の reason 名や status 専用の分岐を持たない。

未終端 enable / disable の既存 stage / unit 表示は旧契約を維持する。公開範囲行は live config を安全に検証できる場合だけ通常形式にし、検証できなければ unavailable 形式にする。

### 5.4 reconfigure

`afx ops web reconfigure` は有効化済みの web の設定を変える。
`afx ops web reconf` は同じ command の別名であり、option、入口、出力、rc、systemd の呼出し列、file の書込み列が全て同じである。
reconfigure が書き換えるのは web の `ops.toml` と `web.password` だけであり、unit の操作は ops-web の unit への stop、`reset-failed`、start だけである。
afx の unit には stop、start、restart、`ensure_active` を一切送らない。
鍵 dir、enable の stage file、enroll marker には書かない。afx の instance flock は取得しない。
reconfigure は durable な段を作らない。途中で止まった場合は、同じ reconfigure の再実行だけで完結する。

保持すべき write は、設定全体の検証とは別に、生の `ops.toml` が TOML として読めて `write` が真偽値ならその値 (key が無ければ false) とする。書込みの鍵 (`ops-web-write`) が active・preparing なのに保持すべき write が false、又は決められない (TOML として読めない、`write` が真偽値でない) ときは、false と推測せず `write_state_undecided` で何も変えずに止める。案内は手で直すことを前提に、対象の `ops.toml` の path、書込みの有無を決める key (`write = true` | `write = false`)、TOML の構文・未知の key・型を直すことを書き、推奨の手順を「設定を構文と schema の上で有効に戻す → `afx ops web enable --write` で整合を回復する → 必要なら `--no-write`」とする。判定不能でも書込みの鍵が未登録・revoked なら、write を false (読取専用) として扱って修復する。書込みの鍵が未登録・revoked の読取専用の構成は、他の key が grammar 違反でも reconfigure で修復できる (grammar 違反の値は初期値に使わず質問する)。disable の後の再 enable (fresh) の入口も、同じ規則で保持すべき write を決めてから Session を作り、cleanup と secret の保存より前に判定する: 書込みの鍵が active・preparing で write が true と読めなければ `write_state_undecided`、`write = true` で書込みの鍵が active でなければ (照合できなければ `principal_key_mismatch`) `invalid_state` で何も変えずに拒否し、通れば目標に `write = true` を保つ (対話の「変更する」・`--ask`・非対話の config file でも落とさない)。書込みの鍵 dir や設定がまだ無い最初の enable は false として進める。`afx ops web enable --no-write` は、設定が既に write=false でも書込みの鍵が active・preparing なら revoke まで進めて整合を回復する。`write = true` で鍵が active なら write を保って修復する。config dir や ops.toml の filesystem の安全性の違反は、従来の reason (`config_dir_missing` / `config_dir_invalid`) で無変更に拒否する。

整合の不変条件は 1 つの判定 (`check_write_key_consistency`) で守る。整合は「`write = false` (key 無しも false) で書込みの鍵が未登録・revoked」又は「`write = true` で書込みの鍵が active かつ鍵 file が manifest と一致」。web の stage・設定・secret を書き換える操作と、web の操作を成功で終える早期 return は、書く前にこの判定を通す: enable の fresh・再開・enabled の再照合、reconfigure。disable は止める側の操作なので例外とし、整合・鍵 dir・ops.toml の読取りの失敗では拒否せず、web を止めて disabled にし、判定が不整合 (読取りの失敗で整合を確かめられないときを含む) なら警告 1 行で知らせる。書込みの鍵が未登録・revoked なら ops.toml が読めなくても読取専用として整合とみなし、警告しない (一度も enable していない・disabled の早期成功も同じ)。止めても権限は広がらず、次の enable が判定で止める。切替が途中の間の拒否 (`write_switch_pending`) は disable にも残る。対話 enable の入口の照合は、同じ判定を入力の準備・cleanup・secret の保存より前に呼ぶ前倒しである。不整合は stage に failure も書かず拒否する。例外は整合を回復すること自体が目的の `enable --write` / `--no-write` とその再開で、これらも「無変更で成功」の前に同じ判定を通す (`--write` は構成の検査と鍵の active・実体一致を確かめてから成功し、不整合なら停止・鍵・設定・再起動の切替へ進む。write の鍵の実体不一致は rotate が要るので何も変えず `principal_key_mismatch`)。書込みの鍵が preparing のときは write の値によらず `write_key_preparing` とし、案内は `enable --write` (又は `--no-write`) の再実行で記録された鍵の操作を完了させること (write = true を消す案内は出さない)。web が有効でない (一度も enable していない・disabled) 間の `--write` / `--no-write` は、不整合のときだけ、停止・instance lock の下で鍵と ops.toml を目標へ揃える (stage file は作らず、afx が動いていたなら最後に起こす。web は有効にならない)。整合しているときは `not_enabled`。enable・disable の途中 (未終端) の不整合には `afx keys` と ops.toml の手での修復を案内する。enable が確かめる principal は、保持すべき write が true なら `ops-web-write`、false なら `ops-web` である。

option は次の 2 形だけを受け付ける。

- 対話: flag 無し。stdin と stdout の両方が TTY でなければならない。完全な既存設定でも §5.2 の質問 2〜9 を全て質問し、要約の 1 問は出さない。既存値は §2.3 第 1 層の grammar を通る key だけを角括弧内の初期値として表示する。
- 非対話: `--non-interactive --config-file <path> --secret-action <value>`、必要なときだけ `--password-file <path>`。input file の open 規則、`--secret-action` の組み合わせ表、目標を現在値から推測しない規則は §5.2 の enable と同じとする。

`--ask`、表外の組み合わせ、同じ option の重複、値を欠く option は rc 2 `setup_input_required` で無変更とする。

入口は次の順に判定し、各段の失敗では何も書かない。

1. option grammar を検査する。
2. 既存の setup lock (`data/ops/setup.lock`) を取得し、reconfigure の終了まで保持する。取得できなければ rc 1 `setup_busy` とし、lock file 自体が不安全なら既存の `setup_lock_unsafe` とする (`src/agentic_fx/ops_setup/interactive.py:111`)。enable、disable、別の reconfigure、`afx init` は同じ lock を取る (disable は §6 の §6.1 行で lock を取るよう改める)。そのため、これらと交互に進まない。
3. stage を読む。stage 不在又は terminal `disable/disabled` は rc 1 `not_enabled`、未終端 enable / disable は rc 1 `invalid_state` とする。terminal `enable/enabled` だけが次へ進む。
4. 他 feature の未終端操作と enroll marker を、enable と同じ規則 (`_unfinished`、`_check_marker_owner`、`src/agentic_fx/ops_setup/stages.py:218`、`:399`) で検査する。他 feature の未終端操作は rc 1 `invalid_state` とし、固定案内 `afx ops <feature> <enable|disable> を再実行して完了させてから再実行する` を持ち主の feature 名と操作名で出す。他 feature の marker は既存の `marker_foreign`、持ち主不明の marker は既存の `marker_corrupt` とし、案内は既存どおり持ち主の enable の再実行又は手での削除へ向ける。web 自身の marker は rc 1 `invalid_state` とし、固定案内 `afx ops web enable で状態を回復してから再実行する` を出す。web の enable は自 feature の marker を回収できるため、この案内は堂々巡りにならない。
5. 起動コマンドを `resolve_ops_exec` (`src/agentic_fx/ops_setup/units.py:164`) で解決する。解決できなければ rc 1 固定 reason `ops_exec_not_found` とする。unit 資材の照合は解決後の起動コマンドで描画した内容と比べるため、この段を照合より前に置く。enable の `_resolve_exec` は stage へ failure を書く (`src/agentic_fx/ops_setup/stages.py:286`) ため使わない。

`resolve_ops_exec` は PATH 上の `afx-ops` を優先するため、本体と afx-ops は同じ checkout の版を使う。版ずれは fail closed とし、新しい本体が書く `user` を旧 afx-ops が未知 key として拒む場合は `config_invalid`、新しい本体が要求する interface JSON version 2 に旧 afx-ops の version 1 出力が合わない場合は `interface_lookup_failed` と読む。
6. 入口照合を読み取りだけで行う。照合項目は次の 3 点である。
   - 保持すべき write に応じた principal の鍵が manifest と一致する (write=true なら `ops-web-write`、false なら `ops-web`)。digest 不一致、鍵 file 欠落、鍵 file 不正 (`src/agentic_fx/ops_setup/stages.py:39` の 3 code) は既存の固定 reason `principal_key_mismatch` とし、固定案内 `afx を止めて afx keys rotate <照合した principal> を実行し、afx を起動してから afx ops web reconfigure を再実行する` を出す (`<照合した principal>` は `ops-web` 又は `ops-web-write`)。enable は digest の不一致を直さず、`afx keys` は afx の停止中だけ実行できる (`src/agentic_fx/ops/keys.py:560`) ためである。`enrolled_key_matches` が False を返す場合 (未登録、preparing、revoked、`src/agentic_fx/ops/keys.py:353`) と鍵 dir 自体の異常は rc 1 `invalid_state` とする。
   - unit 資材の template と drop-in の file 内容が、有効 feature の集合から描画した内容と一致する (`units_match`、`src/agentic_fx/ops_setup/units.py:206`)。`daemon_reload` は呼ばない。daemon_reload は manager 全体の再読込であり、利用者が reload していない afx の unit の編集を持っていれば、それを適用してしまうためである。代わりに afx の unit と ops-web の unit の `NeedDaemonReload` を `show` で読み、どちらかが `no` 以外なら rc 1 `invalid_state` とし、固定案内 `systemctl --user daemon-reload の後に再実行する` を出す。
   - ops-web の unit の `LoadState` が `loaded` で、afx の `Wants` に ops-web の unit が含まれる。

   鍵以外の不一致は、上記で別の案内を定めたものを除き rc 1 `invalid_state` とし、固定案内 `afx ops web enable で状態を回復してから再実行する` を出す。manager に問い合わせられない場合は既存の systemd の固定 reason (`show` 又は `unavailable`、`src/agentic_fx/ops_setup/systemd.py:54`、`:59`) で止まる。いずれの場合も stage file へ failure を記録せず、`installed` への巻戻しも行わない。既存の `_principal_active` は不一致で stage に failure を書き (`src/agentic_fx/ops_setup/stages.py:325`)、`_units_in_place` は `daemon_reload` を呼ぶ (`src/agentic_fx/ops_setup/stages.py:333`)。reconfigure はどちらもそのまま使わず、stage に書かず reload もしない変種を使う (§10.1)。
7. flag 無しで TTY 無なら rc 2 `setup_input_required` とする。

入口照合に ops-web の unit の `ActiveState` は含めない。
reconfigure 自身の手順 (1) が ops-web を止めるため、途中で止まった reconfigure の再実行を拒まないためである。
enable の実物照合 (afx が動いていて ops-web が止まっていれば `installed` へ戻す) は reconfigure では使わない。

入口を通った後の手順は次に固定する。

1. 目標を集める。対話は §5.2 の質問 2〜9 を行い、非対話は input file と action を検査する。既存 secret dir / file が不安全なら、ops-web を止める前に `secret_invalid` で無変更停止する。書込みが有効な web では、目標が loopback と Basic 認証でなければ `write_requires_auth` / `write_requires_loopback` で無変更停止する。
2. 前処理 (0): 目標の拒否の判定を通った後に、§5.2 の (0) と同じく、writer の一時 file 名に完全一致する実効 uid 所有の regular file だけを除去する。拒否のときは一時 file も残す。
3. 手順 (1): ops-web の unit に stop を送り、`is_stopped` で停止を確かめる。止まったと確かめられなければ rc 1 `ops_still_active` とし、secret と config を書かない。
4. 手順 (2): §5.2 の前処理 (a) secret → (b) config を同じ atomic 手順で行う。生成 password の表示は (a) の directory fsync の完了後に 1 回だけとする。
5. 手順 (3): 各 probe 試行の直前に、ops-web の unit の `is_stopped` を確かめ直す。偽なら stop を送り、`is_stopped` を確かめ直す。手順 (1) の後に afx の起動又は再起動が `Wants=` で旧設定の ops-web を起こした場合に、その instance が動いたまま probe が別 address 又は別 port で成功することを防ぐためである。確かめ直しても偽なら rc 1 `ops_still_active` とし、start を送らない。live は手順 (2) で書いた目標のままとする。その後 §5.1 の probe を実行する。対話の失敗は §5.2 の再質問表に従い、変わった項目だけ (a) と (b) をやり直す。probe は最大 3 回とし、3 回目の失敗は最後の固定 reason を rc 1 で返す。EOF 又は明示取消しは以後書かずに rc 1 `setup_aborted` とする。非対話は再質問しないため probe は 1 回で、失敗は固定 reason を rc 1 で返す。
6. 手順 (4): probe 成功後に afx の `ActiveState` をその時点で観測する。`active`、`activating`、`reloading` のいずれかなら、ops-web の unit に stop → `is_stopped` → `reset-failed` → start の順で送る。
   - stop と `is_stopped` は、手順 (3) の後に起動した旧設定の instance を必ず終わらせてから、live の目標設定で起動し直すためである。`is_stopped` が偽なら rc 1 `ops_still_active` とし、start を送らない。
   - `reset-failed` は ops-web の unit だけに送る。直前に crash loop していた ops-web が unit の start-limit (`StartLimitBurst=3`、`StartLimitIntervalSec=60s`、`src/agentic_fx/ops_setup/afx-ops@.service.in`) に当たり、start が拒否されることを防ぐためである。
   - start の後に `is_active` と既存の READY 判定 (server 認証後) を確かめる。成功なら stdout に `web: reconfigured` を出して rc 0 とする。
   - afx が `activating` のときは、ops-web の unit の `After=` と afx の `Type=notify` により、start は afx の READY まで完了を待つ。

   afx が上記 3 値以外 (`inactive`、`failed`、`deactivating` を含む) なら start を送らず、stdout に `web: reconfigured ops=starts_with_afx` を出して rc 0 とする。この場合は次回の afx 起動時に `Wants=` で新しい設定の ops-web が起動する。afx の `show` 自体が失敗した場合は systemd の固定 reason (`show` 又は `unavailable`) を rc 1 で返し、ops-web には start を送らず停止のままとする。

手順 (3) の失敗では ops-web に start を送らない。
旧 config と旧 secret へも書き戻さない。
書き戻すには旧設定の写しを別に持つ必要があり、live の設定と並ぶ 2 個目の正本になるためである。
失敗時の stderr は `afx ops: <固定 reason>` に固定案内 `afx ops web reconfigure を再実行する` を添える。

手順 (4) の start が失敗した場合は、afx の `ActiveState` を観測し直す。
`inactive` 又は `failed` なら、afx が観測と start の間に止まり `Requisite=` で start が拒否されたものとして、stdout に `web: reconfigured ops=starts_with_afx` を出して rc 0 とする。live は既に目標どおりだからである。
それ以外の値、又は観測し直しの `show` 自体の失敗では、start の失敗を既存の systemd の固定 reason で返す。
手順 (4) の start 失敗 (観測し直しで rc 0 とした場合を除く) は既存の systemd の固定 reason、READY 未達は `ops_not_ready` とし、いずれも rc 1 とする。
このとき afx を止めず、ops-web にも stop を送らず、stage file を変えない。ops-web は unit の `Restart=on-failure` に委ねる。
enable の `checked` 失敗時の処理 (afx の停止と `installed` への巻戻し) は使わない。

reconfigure が送ってよい systemd の呼出しは次の集合に固定する。

| 呼出し | 対象 |
|---|---|
| `show(ActiveState)`、`show(Wants)`、`show(NeedDaemonReload)` | afx の unit |
| `show(LoadState)`、`show(NeedDaemonReload)` | ops-web の unit |
| `stop`、`is_stopped` | ops-web の unit |
| `reset_failed` | ops-web の unit |
| `start`、`is_active` | ops-web の unit |

`daemon_reload` はこの集合に含めない。
`reset_failed` (`systemctl --user reset-failed <unit>`) は現行の `Systemd` に無いため追加する (§10.1)。

途中で無認証の公開が起こらないことは、前処理の順序で保証する。
手順 (1) から手順 (4) の start まで、ops-web は止まっている。外部から起こされた場合も、手順 (3) の各 probe の前と手順 (4) の start の前に止め直す。
(a) → (b) の順により、中間の組は §5.2 の crash 点表のとおり `secret_unexpected` 又は `secret_missing` となり、production と probe はどちらも fail closed となる。
rollback は作らない。

各点で crash した場合の live の状態と再実行の動作は次に固定する。

| crash 点 | live の状態 | 再実行の動作 |
|---|---|---|
| 手順 (1) の前 | 変更なし。ops-web は元の状態のまま。 | 最初から実行する。 |
| 手順 (1) 後 (2) 前 | 旧 config と旧 secret。ops-web は停止。 | `afx ops web reconfigure` を再実行する。入口照合は ops-web の停止を拒まない。 |
| 手順 (2) の各点 | §5.2 の crash 点表の (0) から (b) までの行と同じ。ops-web は停止。 | reconfigure を再実行する。対話は全項目を質問し、`secret_unexpected` / `secret_missing` の組も §5.2 の auth と secret の明示選択で解く。非対話は同じ入力、又は live の secret 状態に合う `--secret-action` で再実行する。生成 password は再表示しない。 |
| 手順 (2) 後 (4) 前 | 目標の config と secret。ops-web は停止しているか、afx の再起動により live の目標設定で起動している。 | reconfigure を再実行する。afx の次回起動でも新しい設定の ops-web が起動する。 |
| 手順 (4) の start 後 | 目標の config と secret。ops-web は起動中又は失敗。 | 再実行は不要である。再実行した場合は手順 (1) から行う。 |

reconfigure の途中状態は flag 無しの `afx ops web enable` では直らない。
afx が稼働中なら、enable は §5.2 末尾の設定検査で中間の組を見つけ、afx と ops-web に触れずに rc 1 `invalid_state` と固定案内 `afx ops web reconfigure を再実行する` を返す。
回復は reconfigure の再実行で行う。

status に reconfigure 中の表示は作らない。
reconfigure 中は stage が `enable/enabled` のままで、ops-web の unit は inactive として表示される。

## 6. 旧 spec の置換

本 spec と旧 spec が矛盾する場合、下表の範囲では本 spec を正本とする。
下表にない旧 spec の読み取り専用 principal、route、隔離、enable 状態機械は維持する。

| 旧 spec の箇所 | 置換内容 | 本 spec |
|---|---|---|
| 行 13、51、224、独立 package / subprocess | **維持する。**本体と afx-ops は互いの package を import せず、絶対 path の `afx-ops probe ...` と `afx-ops interfaces` という bounded subprocess 契約だけで結合する。 | §5.1 |
| 行 17、要点 | 「web は loopback の read-only 表示」を、設定済み bind / allow / auth の read-only 表示へ置き換える。web が承認権限を持たない点は維持する。 | §0、§3 |
| 行 33、§1.2 境界 | `ops-web` が扱う「UI 認証 secret」を、`auth = "basic"` のときだけ必須な `web.password` として具体化する。 | §2.2、§4 |
| 行 36、§1.2 主体 | 「localhost の利用者」を「設定した待受アドレスへ到達し、allow / Host / auth を通った利用者」に置き換える。 | §1、§3 |
| §3.1.1 `ops.toml` | web の `port` に `bind`、`allow`、`auth`、`user` を追加する。 | §2 |
| §3.3 web | loopback 固定・認証なしを、検証済み bind、allow、Host、任意 Basic 認証へ置き換える。 | §1〜§4 |
| 旧 §5.1 行 132、web secret | 「web は secret を持たない」を、「web は auth に応じて `web.password` を隔離前だけ読む。secret dir は Landlock 規則へ加えない」に置き換える。 | §2.2、§4 |
| §5 自己隔離 | loopback pre-bind を設定 address の pre-bind に置き換える。隔離後の新規 INET socket 拒否は維持する。 | §4 |
| §6.1 enable | `staged` より前に完結する web 設定・secret・probe の前処理、既存設定の要約と 1 問、`--ask` の全項目再質問、status の公開範囲表示を追加する。afx と enable の stage に触れない `afx ops web reconfigure` を追加する。`afx ops <feature> disable` も setup lock (`data/ops/setup.lock`) を取得し、取れなければ rc 1 `setup_busy` (lock file が不安全なら `setup_lock_unsafe`) で無変更とする。現行の disable は lock を取らない (`src/agentic_fx/entry.py:85`、`src/agentic_fx/ops_setup/stages.py:702`)。現行 `interactive_enable` の設定収集と probe → stage の順 (`src/agentic_fx/ops_setup/interactive.py:145`、`:166`、`:179`) を stage → probe の順に改め、terminal `enable/enabled` では probe も質問もしない。enable の terminal enabled の実物照合で、afx が稼働中かつ ops-web が inactive のため `installed` へ戻す前に、§5.2 末尾の副作用の無い設定検査を加える。検査が許可でなければ systemd に stop / start を送らず、stage にも書かず、rc 1 `invalid_state` とする。既存の `enable / disable` stage、enabled 実物照合 (上記の設定検査を加える)、disable 後の fresh enable で afx を停止・再起動する契約は維持する。 | §5 |
| command の表記 | `afx ops enable <feature>` 等の表記を `afx ops <feature> <verb>` へ置き換える。旧形の案内つき別名は CLI 整理 spec の項目 (7) で扱う。 | §0 |
| §7 初回ウィザード | web の最小質問と loopback probe を、公開範囲質問、`secret_action=remove` の明示導線、`afx-ops interfaces`、新 probe へ置き換える。`afx init` は web を `interactive_enable` に委ねるため、init の再実行でも、web が未設定又は terminal `disable/disabled` で設定が完全なら要約と 1 問が出る。first-run の受入文書 (`docs/operations/first-run-acceptance.md`) にもこれを書く。 | §5 |
| §8 O-11 | 「認証済み loopback read-only」を「設定済み公開範囲の allow / Host / auth を通った read-only」に置き換える。 | §3、§7 |
| 行 226、§7 probe rc | web の config / interface / secret reason を rc 71 に、実 bind failure を rc 73 に追加し、固定 reason の優先順位を本 spec の決定木へ置き換える。 | §2.4、§5.1 |
| §9 AC-10 | `127.0.0.1` 固定・認証なしの観測を、本 spec の AC-1〜36、AC-39〜49 へ置き換える。 | §9 |
| 行 281、§10 T7 | 実装済みの「認証なしのローカル限定」を、本 spec の T1 / T2 で段階的に置き換える。 | §10.2 |
| §11 残余リスク | web の port 衝突だけでなく LAN 公開の残余を追加する。 | §12 |
| §12 裁定 1 | 2026-10-09 の「初版は 127.0.0.1・認証なし」を、2026-10-23 のユーザー裁定で置き換える。 | §0、§8 |

旧 spec の変更履歴行 326 と 331 は履歴事実なので書き換えない。
両行に記録された「ローカル限定・認証なし」は当時の契約であり、現行契約ではない。

## 7. 遮断と秘密

password は認証比較にだけ使う。
password を daemon へ送らない。
password を daemon activity、event、web 応答、journal、access log、例外文、probe 出力、status、stage file、ウィザードの記録へ入れない。
Authorization header も同じ出力先へ入れない。

allow 又は auth の失敗では daemon client を呼ばない。
失敗を daemon activity に書くための route 又は scope を追加しない。
web principal は引き続き読み取り専用とする。

秘密を含み得る aiohttp の既定 error log と access log は無効のままにする。
想定外例外は型名又は固定 reason だけを journal に出す。
IP、Host、Authorization、decoded credential、secret bytes を例外へ連結しない。

## 8. 裁定の記録

### 8.1 ユーザー裁定 (2026-10-23、2026-10-24、確定)

| # | 問い | 決定 | 根拠 |
|---|---|---|---|
| 1 | nginx や SSH 転送を要求せず LAN から見られるようにするか | 製品内で提供する。 | 別 PC から確認する日常運用の労力を下げる。 |
| 2 | 安全策と利用者責任をどう分けるか | ある程度のセキュリティを製品が用意し、最終的な運用は利用者責任とする。 | 読み取り専用でも戦略 diff を表示するため、無保護を既定にしない。 |
| 3 | 提供する運用形 | localhost、LAN、ホワイトリスト、簡易認証を提供する。 | bind、allow、auth の組み合わせで表現する。 |
| 4 | auth の表現 | secret の有無でなく `auth = "none" | "basic"` を明示する。 | 残骸 file による意図しない有効化又は無効化を防ぐ。 |
| 5 | 非 loopback の allow | 必須にする。無制限は `0.0.0.0/0` の明示値にする。 | 省略ミスと機密性の明示放棄を区別する。 |
| 6 | T1 単独公開 | localhost 又は非空 allow 付き LAN に限定する。無制限 LAN と `auth = "basic"` は T2 まで拒否する。 | 明示選択、警告、rate limit、secret lifecycle が揃う前に広く公開しない。 |
| 7 | 稼働中の再設定 | 初版から外し、設定変更は `afx ops web disable` → `afx ops web enable --ask` の 2 command とする。durable live reconfigure は後続チケット `web-live-reconfigure` へ延期する。#8 で置き換えた。 | 2〜4 周目で同じ部品が連続して High となり、実装規模が 1 束分増え、本来の LAN 閲覧目的に対して重いため。 |
| 8 | enable 時の既存設定と有効化済みの設定変更 (裁定 C'、2026-10-23 22:12) | enable は既存設定が揃っていても要約 (待受先、公開範囲、認証の有無) を表示し、対話では「このまま / 変更する」を 1 問だけ聞く。「変更する」は `--ask` と同じ全項目の再質問とし、非対話は要約の表示だけとする。有効化済みの設定変更は、afx、鍵、enable の stage に触れない `afx ops web reconfigure` で行う。 | enable しておけば web は afx と共に自動起動するため、設定を切り替えるのは再 enable 時か任意の再設定時に限られる。afx に触れない限定なら、v0.2〜v0.4 で High となった論点 (目標設定の durable な復元、afx 停止中の完了、enable の記録との入口の結合) は構造的に消える。durable な段を持たず、afx を起動も停止もせず、入口照合は読み取りだけだからである。 |
| 9 | command の階層 (2026-10-23 22:12) | `afx ops <feature> <verb>` とする。web は `afx ops web enable`、`disable`、`reconfigure`、`status` とし、`reconf` は `reconfigure` の別名とする。bot と notify も同じ形とする。旧形は 1 版だけ案内つきの別名として残し、次版で削除する。 | 機能ごとに操作をまとめる。移行は CLI 整理 spec の廃止名 shim (項目 (7)) と同じ流儀で行う。 |
| 10 | 実機確認でのウィザード UX と Basic 設定 (2026-10-24) | 利用者は `reconfigure` 経由で LAN bind + Basic 認証を実機確認し、ブラウザ表示を確認した。待受 address の質問には他 PC がアクセスするこの PC の IP である説明と interface 名を添える。質問 UI に「既定」と表示せず、角括弧内の初期値と空 Enter で表す。LAN の選択は「アクセス制限」とし、許可 IP / Basic 認証 / 両方 / なし (到達できる全 IPv4) とする。Basic の `user` は初期値 `afx` の入力式、password は 8〜32 byte、空 Enter で生成、手入力は再確認とする。安全な既存 password がある Basic では維持 / 再設定を選び、維持は user と password を不変にする。チケット `web-basic-username-not-shown-to-user` は、生成 password 表示行の `ユーザー名: <user>`、要約の `認証 basic (<user>)`、status の `auth=basic user=<user>`、運用文書と逐語 pin への記載で吸収する。 | 実機での理解しにくさを解消し、LAN 運用の Basic credential を利用者が識別・設定できるようにする。許可 IP の経路は未検証である。 |

### 8.2 閉じた確認事項 (決定と根拠)

| # | 決定 | 根拠 |
|---|---|---|
| 1 | Host は全 bind でちょうど 1 個とする。非 loopback は設定 IPv4、loopback は設定 IPv4 又は case-insensitive `localhost` を許し、port 80 だけ省略を許す。 | bind ごとの差を減らしつつ、標準 port の通常表記と localhost 利用を保つ。Host 検査は §12 のとおり defense-in-depth である。 |
| 2 | `user` は省略時 `afx`、`re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", user)` とし、password は 8〜32 byte の visible ASCII として `:` を許す。空白、改行、非 ASCII は拒否する。生成値は random 16 byte の padding なし base64url とし、decoded credential は 65 byte 上限、正解 `b"<user>:" + password` 全体との固定長 hash 比較にする。 | 明確な file grammar、有界 parse、可変長比較の回避を保ちつつ、実機確認後の利用者裁定を反映する。 |
| 3 | 待受候補は up interface に実在する unicast IPv4 の scope `global` / `link` を許す。scope は address 範囲で決め、列挙できない場合の手入力 fallback は設けない。 | probe / production と同じ候補集合に限定し、選べたのに起動不能となる導線を作らない。 |
| 4 | Authorization は `Basic` + 1 SP + RFC 4648 標準 Base64 の canonical token だけを許し、tab、2 SP、外側 OWS、余分 padding、非 canonical pad bit を拒否する。 | 認証 header の受理範囲を parser の寛容さや実装差から独立させる。 |
| 5 | interface 列挙は afx-ops 内の 1 実装が bounded `ip -j addr show up` (固定絶対 path、引数配列、shell なし、timeout 5 秒、stdout 65536 byte 上限、JSON schema 検査) を実行して得る。probe / production は package 内で共用し、本体 wizard は `afx-ops interfaces` bounded subprocess だけで利用する。前提として Linux と iproute2 を要求する。 | interface ごとに 1 address だけを返す `SIOCGIFADDR` では secondary address を列挙できず、実在する address を `bind_not_local` にしてしまう。1 実装の共用で入口ごとの列挙差を排除し、本体と afx-ops が互いを import しない独立 package 原則も保つ。 |

残りの確認事項はない。

### 8.3 問いにしない確認事項

- `auth = "none"` で安全な `web.password` が残っていれば無視せず `secret_unexpected`、unsafe なら `secret_invalid` で拒否する。
- allow 外と peer 取得失敗は 403 を返さず黙って close する。
- allow は接続枠と protocol の生成前に判定する。
- 評価順は `allow → parse → Host → auth → route` とする。
- Basic の username は `user` 設定値を使い、省略時は `afx` とする。
- cookie session は作らない。
- rate limit の値は設定 key にせず固定する。
- password と Authorization は daemon、ログ、activity、event へ渡さない。
- `0.0.0.0` bind、IPv6、TLS、reverse proxy、firewall は本 spec に含めない。

## 9. 受入条件

上限 `L` の境界試験は `L-1`、`L`、`L+1` を同じ観測点で行う。
時刻試験は fake monotonic clock を使い、59.999 秒、60.000 秒、60.001 秒を観測する。
mock の単体試験だけでなく、listener、accepted fd、実 process、実 seccomp を使う試験を該当 AC に含める。

| ID | 条件 | 観測点 |
|---|---|---|
| AC-1 | `bind` の省略、`127.0.0.1`、up interface の global / link unicast IPv4 を受理する。hostname、先頭ゼロ、空白付き、`0.0.0.0`、IPv6、IPv4-mapped IPv6、interface に無い IPv4 を拒否する。1 interface 上の secondary address を bind として受理する。bounded `ip -j addr show up` の失敗と、列挙成功後の不在を区別し、scope を address 範囲から判定する。T1 は config / `afx-ops interfaces` / probe / production まで、T2 で wizard 観測を追加する。 | T1 の 4 入口と T2 wizard の同じ列挙 fixture (primary と secondary の 2 address を持つ 1 interface を含む)、rc 71 と `interface_lookup_failed` / `bind_not_local`。 |
| AC-2 | 指定した非 loopback IPv4 と port に実 bind + listen し、`getsockname()` が両方に完全一致する。別 address 又は別 port の listener を `listener_invalid` にする。 | 実 listener の `getsockname()` と起動 rc。 |
| AC-3 | allow の単一 IPv4、canonical CIDR、singleton `allow = ["0.0.0.0/0"]` を受理する。非 canonical CIDR、空 list、重複、IPv6、IPv4-mapped IPv6、空白付き、host bit 付き CIDR、`0.0.0.0/0` と他 network の混在を `config_invalid` で拒否する。 | config reader と writer の再読取り、混在 list の順序違い。 |
| AC-4 | 非 loopback で allow key が無いと `allow_required` になる。loopback では allow 省略、限定 allow、`0.0.0.0/0` がそれぞれ契約どおり動く。 | 起動 rc と固定 reason。 |
| AC-5 | allow 外の接続と `getpeername()` 失敗は要求受信 0 byte、接続枠 0、protocol 生成 0、daemon 呼出し 0 で黙って close する。callback は canonical peer IPv4 を渡し、`_Slot`、auth、rate limit がその不変値だけを使う。 | instrument した reader、slot、protocol factory、peer source、fake daemon の回数。 |
| AC-6 | allow 内の接続だけが接続枠と protocol へ到達する。loopback allow 省略は `127.0.0.0/8` となる。allow 外の接続を 16 本以上張っても許可接続の 16 枠を消費しない。 | 実 accepted fd と slot 数の L-1 / L / L+1。 |
| AC-7 | 非 loopback の Host 欠落、重複、設定 IPv4 / port との値違い、hostname、許されない port 省略を GET / HEAD とも 400 にする。port 80 だけ省略を許す。parser が除く外側 OWS の wire 差は同じ field-value として扱い、parser 後の内部空白は拒否する。 | parser が返す field-value、HTTP 応答、HEAD body 0、daemon 呼出し 0 / 1。 |
| AC-8 | loopback の Host をちょうど 1 個にし、設定 IPv4 と case-insensitive `localhost`、port 80 省略だけを §3.2 どおり許す。Host の外側 OWS と内部空白の観測点を AC-7 と同じにする。 | 欠落、1 個、重複、値違い、大小文字、OWS、port 80 / 非 80 の GET / HEAD fixture。 |
| AC-9 | 隔離前に接続して backlog に入れた connection が隔離前に handler、protocol、daemon へ届かず、隔離と READY 後にだけ処理される。 | phase ごとの callback 回数。 |
| AC-10 | LAN bind 後も隔離 process の新規 AF_INET / AF_INET6 socket、bind、listen が拒否される。trace 固定の `accept4` だけで実要求が通る。 | 実 seccomp process と syscall trace。 |
| AC-11 | probe が config dir / `ops.toml` の安全性、bind、bounded 共通 interface 列挙、allow、auth、secret、実 bind / listen、`getsockname()` を決定木順に検査する。成功と全失敗で state dir、stage file、listener 残骸を作らず、起動と probe の 1〜6 は同じ reason になる。 | probe 前後の filesystem / fd snapshot、rc、stdout / stderr、production との対照表。 |
| AC-12 | §2.3 の G1〜G8 grammar 表 (G3a、G3b を含む) と、grammar 通過後の artifact / bind 4 値 / allow 3 値 / auth / secret の全直積を C1〜C8 表から機械生成する。`auth="Basic"`、`user="Afx"`、`user="afx:user"`、`user="afx\n"`、先頭空白 bind、未知 key、port 型違反、allow 内 IPv6、空 allow、共通 key の欠落 / 非絶対 path / 別 instance、mixed-unrestricted、password payload 7 / 8 / 32 / 33 byte の secret 行を含め、config、probe、production、本体 `feature_config` の reader (status、完全性の判定、要約、§5.2 末尾の設定検査) の 4 入口が各 fixture で同じ最終 reason 1 個だけを返す。fixture の stage は terminal `enable/enabled` に固定する (status の `not_configured` は stage 条件で決まり、reader の reason ではない)。G1 fixture (config dir 不在) は 4 入口とも `config_dir_missing`。generator は共通 key を自 instance の固定値として持ち、G3a の fixture だけがそれを変える。G2 は `ops.toml` の symlink、他 uid 所有、directory、mode `0664`、`0666` を `config_dir_invalid` とし、mode `0644` を受理する。status も同じ fixture で `web-access: unavailable reason=config_dir_invalid` を返す。表外 override は fixture generator に持たない。 | grammar class と組み合わせ直積の生成 fixture 数・被覆証明、表の行 ID、4 入口の reason 対照、G2 fixture の status 行、password 7 / 8 / 32 / 33 byte と改行入り user の一致。 |
| AC-13 | T1 / T2 とも `auth = "none"` は secret dir 不在を許可する。安全な残骸を `secret_unexpected`、symlink、未知 entry を含む unsafe な状態を `secret_invalid` で拒否し、secret の存在だけでは auth が有効にならない。 | T1 / T2 artifact の probe と production の rc 71 と固定 reason。 |
| AC-14 | 設定した username と正しい password だけが通る。別 username と正しい password、設定 username と誤 password は同じ失敗になる。`user` 省略時は `afx` を使う。 | 200 / 401 と daemon 呼出し 1 / 0。 |
| AC-15 | Authorization の欠落、重複、scheme 違い、区切り無し、tab、2 SP、前後 OWS、壊れた Base64、URL-safe alphabet、余分 padding、非 canonical pad bit、username 違い、password 違い、decoded 65 byte 超が同じ 401、同じ `WWW-Authenticate: Basic realm="afx"`、同じ固定 journal 文になる。canonical token だけが decode 後の再 encode と一致して通る。 | raw field-value、status、header、body、counter、journal。 |
| AC-16 | rate limit 中でなく Authorization がある認証試行が、成功、誤り、壊れた入力を含め常に 32 byte 対 32 byteの `compare_digest` を 1 回だけ呼ぶ。rate limit 中と Authorization が無い要求は 0 回になる。 | spy した引数長と呼出し回数。 |
| AC-17 | 401 の GET は固定 error 本文を持つ。HEAD は本文 0 byteで GET と同じ Content-Length を持つ。 | GET / HEAD の status、body、Content-Length。 |
| AC-18 | 同じ送信元の失敗 4 / 5 / 6 回目が 401 / 401 / 429 になる。60 秒境界で古い失敗が契約どおり外れる。窓内 429 は比較と daemon 呼出しが 0 回で、queue に加わらない。 | fake clock、status、compare 回数、daemon 回数、queue 長。 |
| AC-19 | 全体の失敗 99 / 100 / 101 回目が 401 / 401 / 429 になる。異なる送信元でも全体窓を共有し、global 先行 429 は送信元 entry の lookup / allocation と per-source 評価を行わない。 | fake clock、全体 counter、送信元表の lookup / allocation 回数。 |
| AC-20 | 429 が 1..60 の Retry-After を持つ。global と送信元が同時に満杯で、global の残り 1 秒、送信元の残り 50 秒なら global だけから `1` を返す。global が空いている送信元 429 は送信元だけから計算する。HEAD の本文は空で GET と同じ Content-Length を持つ。 | 両窓の直積、窓境界の GET / HEAD 応答。 |
| AC-21 | 各試行の lookup 前に global と全送信元 queue を prune し、送信元 queue 長が 5、global が 100、実 IPv4 map が 100 entry を超えない。100 個の異なる送信元が各 1 回失敗して global が満杯になった後、101 個目の送信元は lookup / allocation されず、新 entry を作らない。期限切れ entry は次の lookup 前に回収でき、overflow bucket は存在しない。 | 99 / 100 / 101 送信元、59.999 / 60.000 / 60.001 秒、queue 長、map / 状態 object / allocation 数。 |
| AC-22 | allow、Host、auth、rate limit の各失敗で daemon 呼出しが 0 回になる。成功した GET / HEAD だけが既存 read-only method を呼ぶ。protocol / adapter / renderer の内部例外は 500、daemon transport 例外、timeout、非 200、code 付き又は schema 不正 response は 502 に固定する。 | 404、POST の 405、500、502 と fake daemon の method 別回数。 |
| AC-23 | journal、例外、probe、activity、event に IP、Host、Authorization、username、password、secret canary が無い。status は Basic 時の検証済み `user` だけを `auth=basic user=<user>` として出してよく、password、Authorization、secret canary は出さない。daemon activity と event の件数も増えない。 | 各出力と保存先の個別 canary 検査。 |
| AC-24 | §5.2 の入口表の `afx ops web enable` 列 (stage {未設定, terminal disabled, 未終端 enable, 未終端 disable, terminal enabled} × TTY {有, 無} × flag {無し, `--ask`, `--non-interactive`}) の全組が表どおりの結果になる。未設定 / disabled で TTY 有・flag 無しの完全な既存設定は候補 UI を出さず、§5.2 の固定形の要約 1 行と固定文 `この設定で有効化します。[1] このまま [2] 変更する` の 1 問だけを出す。「このまま」と空回答は前処理へ進み、「変更する」は `--ask` と同じ全項目を角括弧内の初期値付きで質問し、EOF / 取消しは `setup_aborted` で無変更とする。各 prompt は `既定` と表示せず、`port [8788]:` のように角括弧内の初期値を空 Enter で採る。LAN の待受 address 問題には「この PC のどの IP アドレスで待ち受けるか（他の PC はこのアドレスにアクセスする）」の説明と `192.168.1.30 (enp6s0)` 形式の候補を出し、表示用 ifname の非 `[a-zA-Z0-9_.-]` 文字は `?` にする。アクセス制限は許可 IP / Basic 認証 / 両方 / なし (到達できる全 IPv4) の順で、なしは固定警告後の `yes` だけを受理する。安全な既存 password があれば Basic 選択直後に維持 / 再設定の 1 問を出し、維持は user / password を不変かつ非表示にする。再設定又は password 無しでは `ユーザー名 [既存値又は afx]:`、次に `パスワード (空 Enter で自動生成):` を出し、手入力は `もう一度:` と一致させる。user / password の grammar 外入力と不一致は同じ 3 回上限に数え、3 回目は `setup_aborted` で以後書かない。TTY 無・flag 無しの完全な設定と `--non-interactive` は要約 1 行だけを出して質問せずに実行し、不足があれば要約を出さず `setup_input_required` で無変更とする。要約の `公開` は `自機のみ`、`許可範囲 <N> 件`、`到達できる全 IPv4` のどれかで、loopback bind は allow にかかわらず `自機のみ` とし、認証は `none` 又は `basic (<user>)`、allow の個別要素と password を含まない。要約は stderr にだけ出て、stdout には出ない。terminal enabled の flag 無しは TTY の有無にかかわらず probe と質問を 0 回とし、§5.2 末尾の設定検査に従う。`--config-file` に共通 key (`instance_root` / `key_dir`) があれば `setup_input_invalid` で無変更とする。`--ask` は TTY 有の未設定 / disabled で全項目を既存値付きで聞き、TTY 無では `setup_input_required` とする。未終端 enable は flag 無しだけが再開し、`--ask` / `--non-interactive` は `invalid_state`、enabled の `--ask` / `--non-interactive` は `already_enabled` と固定案内 `設定の変更は afx ops web reconfigure` で無変更とする。`probe_bind_failed` は port → bind を再質問し、この run の password byte 違反は再質問、不安全な既存 secret は `secret_invalid` で無変更停止する。非対話は `--config-file`、`--password-file`、`--secret-action` の表どおりとし、symlink、owner / type、config の mode `0644` accept / `0664` reject / `0666` reject、password の mode `0600` 以外 (`0664` / `0666` を含む) の reject、config の 0 / 1 / 65536 / 65537 byte、password payload の 7 reject / 8 accept / 32 accept / 33 reject、8〜32 byte + 末尾 LF 1 個の accept (raw 33 byte は 32 byte + LF の場合だけ accept)、CRLF / LF 2 個の reject、読取り中の path 差替えを固定結果にする。 | 入口表の全組の rc / reason / 質問列、要約行の全文 (公開 3 種 × 認証 2 種、loopback bind + `0.0.0.0/0` を含む) と出力先 stderr、allow 要素・password の canary 不在、terminal enabled の probe 呼出し 0 回、1 問の「このまま」/ 空回答 / 「変更する」/ EOF の transcript、待受説明・interface 名・アクセス制限・`yes` の transcript、維持 / 再設定、username / password 確認の transcript、TTY / flag 排他、port 占有 transcript、unsafe 既存 secret transcript、file mode と grammar の境界、unlink / fsync、writer / stage 呼出し回数。 |
| AC-25 | `afx_ops.interfaces` の 1 実装が bounded `ip -j addr show up` を固定絶対 path 候補、argv 配列 `(<ip>, "-j", "addr", "show", "up")`、shell なし、stdin 閉、env `LC_ALL=C`、timeout 5 秒、stdout 65536 byte 上限で 1 回だけ実行し、probe / production は package 内呼出し、`afx-ops interfaces` command も同じ fixture を共用する。`afx-ops interfaces` の version 2 JSON は各候補の `ifname` を含み、本体 wizard はその値を `192.168.1.30 (enp6s0)` の形で表示する。`ip` 不在、timeout、stdout 上限超過、非 0 rc、signal 終了、UTF-8 / JSON 不正、必須 key の欠落・型違反、`prefixlen` の範囲外を全て `interface_lookup_failed` とし、部分結果と手入力 fallback を使わない。未知 key と `family` が `inet` 以外の要素は無視する。1 interface に primary と secondary の IPv4 がある場合は両方を候補にし、address 範囲から scope を分類し、loopback を除き、安定 sort と重複除去を行う。子 process は全経路で回収され、pipe fd を残さない。T1 は package、command、probe、production の一致までとし、T2 で本体 wizard の `afx-ops interfaces` 10 秒 timeout、import pin、IO transcript を追加する。 | T1 の subprocess spy (argv、env、cwd、stdin)、fake `ip` による 4.999 / 5.000 / 5.001 秒と 65535 / 65536 / 65537 byte の境界、rc / signal / 不正 JSON / schema fixture、secondary address fixture、子 process 回収と fd snapshot、4 入口の同一結果。T2 の import pin、bounded command、IO transcript。 |
| AC-26 | unrestricted の選択肢と警告が §5.2 の固定文であり、明示確認の後だけ `allow = ["0.0.0.0/0"]` を書く。未確認、EOF、取消しでは書かず、EOF / 取消しは rc 1 `setup_aborted` になる。限定 allow の空回答は再質問する。 | IO transcript と ops.toml。 |
| AC-27 | 生成 password が random 16 byte の padding なし base64url であり、§5.2 の前処理 (a) で live の `web.password` の rename と directory fsync が完了した後に `ユーザー名: <user>` を添えて 1 回だけ表示される。(a) の完了前の crash では表示されない。再実行、probe、status、stage、ログに現れず、再実行は再表示しない。対話では空 Enter が生成、手入力は再確認を経る。 | deterministic RNG fixture、22 byte grammar、(a) の rename / directory fsync と表示の順序 spy、再実行 transcript、password 確認 transcript、出力 canary。 |
| AC-28 | enable の前処理が (0) 一時 file 除去 → (a) secret → (b) config → probe → (c) `staged` の順に進み、`staged` の作成前に material を確定する。staging file と追加 phase は存在しない。live config と secret の atomic write は crash 前後に旧版又は新版の完全な file だけを残す。§5.2 の crash 点表の各点で、live の状態と production / probe の reason (`secret_unexpected` / `secret_missing` / 許可) と再実行の動作が表どおりになる。(a) 後 (b) 前の `none → basic` は再実行で none + remove 又は basic + user と password の再質問となり、生成 password を再表示しない。(b) 後 (c) 前は flag 無しの再実行が要約を表示し、対話では 1 問の「このまま」だけで `staged` を作る。(0) は writer の一時 file 名に完全一致する実効 uid 所有の regular file だけを除去し、symlink / 他 uid / 非 regular の同名 entry では `secret_invalid` / `config_dir_invalid` で無変更停止する。非対話 input file は symlink、owner / type、config の mode `0644` accept / `0664` reject / `0666` reject、config size 上限、password の 7 / 8 / 32 / 33 byte、LF / CRLF、読取り中差替えの契約を守り、`--password-file` の path を stage と記録へ残さない。 | (0) の unlink / dir fsync、(a) の一時 file 作成 / file fsync / rename / dir fsync / unlink、表示、(b) の一時 file 作成 / file fsync / rename / dir fsync、probe、(c) の stage 書込みの各前後 fault injection と再実行 transcript、mode、file grammar 境界、production / probe reason。 |
| AC-29 | `feature_config.py` の writer が port、bind、allow、auth と、basic 時だけ（`afx` を含め）user を書き、再読取りで scalar 型、list 順序、値を保持する。none 時は user を書かない。単一 IPv4 allow の `/32` 意味も保持する。 | basic / none を含む write → collect → write → read の round-trip。 |
| AC-30 | `afx ops web status` が正常な enabled で固定形式の公開範囲 1 行を出し、限定 allow の個別 IP と password を出さない。Basic 時は `auth=basic user=<user>` を出す。user は秘密ではない。未設定 disabled、不正 config、config dir 又は `ops.toml` の不安全 (symlink、他 uid、directory、mode `0664` / `0666`)、組の不正 (非 loopback で allow 欠落、`auth = "basic"` で password 無し) では `web-access: unavailable reason=<固定 reason>` を出し、設定値や path を出さない。reason は共有 reader の最終 reason と一致する。 | 未設定 disabled / `not_configured`、TOML 不正 / `config_invalid`、unsafe / `config_dir_invalid`、allow 欠落 / `allow_required`、password 無し / `secret_missing`、localhost / restricted / unrestricted / basic enabled（custom user と省略時 `afx` を含む）の出力全文。 |
| AC-31 | T1 単独版は localhost 又は非空の限定 allow 付き LAN だけを起動する。singleton `0.0.0.0/0` と `auth = "basic"` は優先順位どおり `unrestricted_not_supported` / `auth_not_supported`、`0.0.0.0/0` と他 network の混在は先に `config_invalid` で拒否し、production と probe が同じ固定 reason / rc 71 を返す。 | T1 artifact の production 起動と probe、mixed-unrestricted の順序違いの直積。 |
| AC-32 | `0.0.0.0` bind、IPv6 bind / allow、proxy header による peer 上書き、新しい変更 route が存在しない。 | schema、route 一覧、`_Slot` の peer 判定入力の pin。 |
| AC-33 | T1 / T2 の `FeaturePlan` の許可 secret 名は常に `{"web.password"}` で、必須集合は検証済み auth だけから決まる。T1 の none でも dir 不在を許可し、存在時は検査済み dir fd から残骸と未知 entry を判定する。 | T1 / T2 plan object、openat spy、auth / dir / entry 直積。 |
| AC-34 | `user` は `re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", user)` だけを受理し、手入力 password は 8〜32 byte の visible ASCII (`:` を含む) だけを受理する。space、改行（`user = "afx\n"` を含む）、非 ASCII と境界外を `config_invalid` / `secret_invalid` にする。Basic は `b"<user>:" + password` 全体を hash し、password 中の `:` を正しく認証する。 | user の省略 / 最短 / 最長 / 大文字 / `:` / 改行、password の 7 / 8 / 32 / 33 byte、文字 class、複数 colon、digest 入力 spy。 |
| AC-35 | readiness 1 回の accept syscall 試行は 64 以下であり、`ECONNABORTED` も数え、64 回連続しても callback が返って 30 秒 deadline callback が次 tick までに進む。`EAGAIN` / `EWOULDBLOCK` は正常終了、`EINTR` は予算内再試行、`EMFILE` / `ENFILE` は既存 backoff と連続 200 回の `accept_exhausted` / rc 72 とする。接続単位の errno 集合は listener を閉じず 1 試行と数えて続行し、その他の errno は reader 解除、listener close、`accept_failed` / rc 74 で有界終了する。成功は allow / callback 結果にかかわらず連続回数を reset する。 | 63 / 64 / 65 syscall、64 回連続 ECONNABORTED + deadline、EAGAIN / EINTR / EMFILE、想定外 errno、reader / timer / listener / rc / counter / journal 全文。 |
| AC-36 | 隔離の fd 自己検査時点の保持 fd は `{0,1,2,listener,notify}` だけで、secret dir / password / config / interface 列挙の pipe fd が無く、interface 列挙の `ip` 子 process は回収済みである。READY 後は notify も閉じる。 | `/proc/self/fd`、子 process 一覧、syscall trace の phase 別 snapshot。 |
| AC-39 | request line / header / body の malformed と上限境界が既存契約の 400 / 413 になり、Host / auth より先に止まる。405 は POST 等で観測する。HEAD は実際に到達する 400 / 401 / 404 / 413 / 429 / 500 / 502 について body 0 と GET と同じ Content-Length を検査する。protocol 内部例外は 500、daemon / backend 障害は 502 にする。 | 各 parser 上限の L-1 / L / L+1、POST 405、到達可能な全 HEAD status、daemon 回数。 |
| AC-40 | 下記の有限な mutation ID を 1 個ずつ有効にし、対応 AC が少なくとも 1 個失敗する。T1 完了時は T1 集合だけ、T2 完了時は T1 + T2 集合、T3 完了時は T1 + T2 + T3 集合を実行する。 | mutation ID、対応 AC、意図した failure の CI 記録。 |
| AC-41 | §5.2 の入口表の `afx ops web reconfigure` 列の全組 (stage 5 値 × TTY {有, 無} × flag {無し, `--ask`, `--non-interactive`}) が表どおりになり、`--ask` は option grammar で rc 2 `setup_input_required` になる。setup lock は双方向に排他になる。reconfigure が lock を保持している間の enable、disable、別の reconfigure は `setup_busy` で無変更となり、enable、disable、`afx init` が lock を保持している間の reconfigure も `setup_busy` で無変更となる。他 feature の未終端操作は `invalid_state` と持ち主の feature 名と操作名を含む固定案内、他 feature の marker は `marker_foreign`、持ち主不明の marker は `marker_corrupt`、web 自身の marker は `invalid_state` と固定案内 `afx ops web enable で状態を回復してから再実行する` になる。起動コマンドを解決できなければ `ops_exec_not_found` になる。terminal enabled の入口照合は次の結果になる。保持すべき write に応じた principal (write=true なら `ops-web-write`、false なら `ops-web`) の鍵の digest 不一致、鍵 file 欠落、鍵 file 不正は `principal_key_mismatch` と固定案内 `afx を止めて afx keys rotate <その principal> を実行し、afx を起動してから afx ops web reconfigure を再実行する` になる。書込みの鍵が active・preparing で保持すべき write が決められないときは `write_state_undecided` と、`ops.toml` の path・`write` key・手での修復の順を含む案内になる。`enrolled_key_matches` の False (未登録、preparing、revoked) と鍵 dir の異常は `invalid_state` になる。unit 資材の file 不一致、`LoadState` 不一致、`Wants` 欠落は `invalid_state` と固定案内 `afx ops web enable で状態を回復してから再実行する` になる。afx 又は ops-web の unit の `NeedDaemonReload` が `no` 以外なら `invalid_state` と固定案内 `systemctl --user daemon-reload の後に再実行する` になる。manager 問合せ失敗は `show` / `unavailable` になる。いずれも stage file を変えずに無変更とし、入口の `daemon_reload` は 0 回である。照合が成り立つ terminal enabled は、afx の `ActiveState` {active, activating, reloading, deactivating, inactive, failed} × ops-web の `ActiveState` {active, inactive, failed} の全組で入口を通る。 | 全組の rc / reason / stderr 全文、stage file の byte 一致、FakeSystemd の呼出し列、2 process による setup lock の保持と競合の transcript (双方向)。 |
| AC-42 | reconfigure の全経路 (成功、afx inactive、各入口拒否、probe 失敗 3 回、EOF、`ops_still_active`、start 失敗、READY 未達、各 crash 点の再実行、外部起動による止め直し) で、systemd の呼出しが §5.4 の許可集合だけからなる。afx の unit への stop、start、restart、`ensure_active` と `daemon_reload` は 0 回で、instance flock の取得も 0 回である。 | FakeSystemd の呼出し列の全文、instance lock の spy。 |
| AC-43 | reconfigure の前後と各 crash 点で、鍵 dir の全 file、enable の stage file、enroll marker の有無と内容が byte 一致で変わらない。 | 前後の byte snapshot と fault injection 後の snapshot。 |
| AC-44 | reconfigure が入口 → 目標の収集と拒否の判定 → (0) → 手順 (1) stop と `is_stopped` → 手順 (2) の (a) secret と (b) config → 手順 (3) probe → 手順 (4) の順に進む。停止を確かめる前に secret と config を書かず、`is_stopped` が偽なら `ops_still_active` で何も書かない。不安全な既存 secret は ops-web を止める前に `secret_invalid` で止まる。§5.4 の crash 点表の各点で live の状態、production / probe の reason、再実行の結果が表どおりになり、手順 (1) 後の crash は reconfigure の再実行で完了する。生成 password は (a) の後に 1 回だけ表示され、再実行で再表示されない。手順 (1) の後で FakeSystemd が ops-web を active にする fault (afx の再起動の模擬) では、(a) 手順 (3) の各 probe の前に ops-web への stop と `is_stopped` が再送され、(b) 手順 (4) の start の前に stop と `is_stopped` が呼ばれる。止め直しの `is_stopped` が偽なら `ops_still_active` で start を 0 回とする。 | 各呼出しの前後の fault injection、writer / systemd の呼出し順、再実行 transcript、production / probe reason、外部起動 fault の呼出し列。 |
| AC-45 | 手順 (3) の probe 失敗で ops-web に start を送らず、旧 config と旧 secret を書き戻さない (live は最後に書いた目標のまま)。対話は §5.2 の再質問表どおり最大 3 回で、3 回目は最後の固定 reason、EOF / 取消しは `setup_aborted` になる。非対話は probe 1 回で固定 reason を返す。stderr は固定 reason と固定案内 `afx ops web reconfigure を再実行する` だけである。 | probe fault、live file の内容、start 呼出し回数、stderr 全文。 |
| AC-46 | 手順 (4) で、その時点の afx が `active` / `activating` / `reloading` なら ops-web に stop → `is_stopped` → `reset_failed` → start を送り、`is_active` と READY を確かめて `web: reconfigured` / rc 0 となる。afx が `activating` のとき start は afx の READY まで完了を待つ (`After=` と `Type=notify`)。この待ちは FakeSystemd の start が afx の READY 後に返る形で模擬する。afx が `deactivating` / `inactive` / `failed` なら start を 0 回とし、`web: reconfigured ops=starts_with_afx` / rc 0 となる。afx の `show` 自体の失敗は `show` / `unavailable` / rc 1 とし、ops-web は停止のまま start を 0 回とする。start 失敗の後に観測し直した afx が `inactive` / `failed` なら `web: reconfigured ops=starts_with_afx` / rc 0 とし、それ以外の値と観測し直しの失敗は start の systemd 固定 reason / rc 1 とする。READY 未達は `ops_not_ready` / rc 1 とする。rc 1 の経路はどれも afx へ stop を送らず、start を送った後の ops-web へ stop を送らず、stage file を変えない。手順 (1) の後で ops-web が外部から active にされた場合も、start の前に stop と `is_stopped` が呼ばれる。start-limit に当たった ops-web (FakeSystemd の `failed` と start 拒否) は `reset_failed` の後の start で起動する。 | afx の `ActiveState` 6 値と `show` 失敗、start 失敗後の観測し直しの 6 値と失敗、start / stop / `reset_failed` の回数と順序、stdout / stderr 全文、stage file の byte 一致。 |
| AC-47 | 対話 reconfigure は完全な既存設定でも全項目を角括弧内の初期値付きで質問し、要約の 1 問を出さない。grammar 違反の key は初期値に使わない。非対話 reconfigure の option の組み合わせ、`--config-file` / `--password-file` の open 規則と境界、`--secret-action` の表は enable と同じ固定結果になる。 | AC-24 と共用の境界 fixture、質問 transcript、rc / reason。 |
| AC-48 | 同じ入力に対して `afx ops web reconf` と `afx ops web reconfigure` の rc、stdout、stderr、systemd の呼出し列、file の書込み列が一致する。 | 2 command の実行記録の対照。 |
| AC-49 | terminal enabled の flag 無し `afx ops web enable` は、afx が稼働中で ops-web が inactive のとき、`installed` へ戻す前に設定検査を行う。live が中間の組 (`auth = "none"` と安全な `web.password` の `secret_unexpected`、`auth = "basic"` と secret 無しの `secret_missing`) と grammar 違反 (例 `auth = "Basic"`) の各々で、rc 1 `invalid_state` と固定案内 `afx ops web reconfigure を再実行する` を返す。afx と ops-web への stop / start / `ensure_active` は 0 回、probe と質問も 0 回、stage file は byte 一致となる。設定が許可の場合だけ既存契約どおり `installed` から起動する。afx が稼働中でない場合と ops-web が active の場合は設定検査をせず、無変更で `web: enabled` を出す。 | FakeSystemd の呼出し列、probe / 質問の回数、stage file の byte snapshot、stdout / stderr 全文、中間の組 2 種と grammar 違反の fixture。 |

AC-40 の mutation 集合は次に固定する。各 mutation は表の反転だけを行い、複数条件を同時に変えない。

| 集合 | mutation ID | 反転する条件 | 検出する AC |
|---|---|---|---|
| T1 | `M-T1-BIND-CANON` | 先頭ゼロ付き bind を受理する。 | AC-1 |
| T1 | `M-T1-BIND-LOCAL` | 列挙成功後に存在しない bind を受理する。 | AC-1、AC-12 |
| T1 | `M-T1-IFACE-SECONDARY` | 各 interface の最初の `inet` 要素だけを候補にし、secondary address を落とす。 | AC-1、AC-25 |
| T1 | `M-T1-TOML-UNSAFE` | group writable な `ops.toml` (`0664`) を受理する。 | AC-12 |
| T1 | `M-T1-ALLOW-MISSING` | 非 loopback の allow 省略を通す。 | AC-4、AC-31 |
| T1 | `M-T1-ALLOW-UNRESTRICTED-MIX` | `0.0.0.0/0` と限定 network の混在を限定 allow として通す。 | AC-3、AC-12、AC-31 |
| T1 | `M-T1-CAP-UNRESTRICTED` | T1 で singleton unrestricted を通す。 | AC-12、AC-31 |
| T1 | `M-T1-CAP-BASIC` | T1 で basic を通す。 | AC-12、AC-31 |
| T1 | `M-T1-NONE-RESIDUE` | `auth=none` の安全な password 残骸を無視する。 | AC-12、AC-13、AC-33 |
| T1 | `M-T1-UNKNOWN-SECRET` | 許可外 secret entry を通す。 | AC-13、AC-33 |
| T1 | `M-T1-ALLOW-LATE` | allow 判定を slot 生成後へ移す。 | AC-5、AC-6 |
| T1 | `M-T1-ALLOW-PEER-HEADER` | allow source を accepted peer でなく proxy header から導出する。 | AC-5、AC-32 |
| T1 | `M-T1-HOST-MISSING` | Host 欠落を通す。 | AC-7、AC-8 |
| T1 | `M-T1-HOST-DUPLICATE` | Host 重複を通す。 | AC-7、AC-8 |
| T1 | `M-T1-HOST-MISMATCH` | 設定 bind と異なる Host を通す。 | AC-7、AC-8 |
| T1 | `M-T1-PRE-READY-ACCEPT` | READY 前に backlog を処理する。 | AC-9 |
| T1 | `M-T1-SECCOMP-INET` | 隔離後の新規 AF_INET socket を許す。 | AC-10、AC-32 |
| T1 | `M-T1-LISTENER-ADDRESS` | `getsockname()` の address 不一致を見逃す。 | AC-2、AC-11 |
| T1 | `M-T1-LISTENER-PORT` | `getsockname()` の port 不一致を見逃す。 | AC-2、AC-11 |
| T1 | `M-T1-ACCEPT-64` | readiness 1 回で 65 回目の accept syscall を試行する。 | AC-35 |
| T1 | `M-T1-EMFILE-RESET` | accept syscall 成功後も EMFILE 連続回数を reset しない。 | AC-35 |
| T1 | `M-T1-SECRET-FD` | secret fd を隔離へ残す。 | AC-36 |
| T1 | `M-T1-INTERFACE-FD` | interface 列挙の pipe fd を隔離へ残す。 | AC-36 |
| T1 | `M-T1-STATUS-500-502` | protocol 内部例外を 502 にする。 | AC-22、AC-39 |
| T2 | `M-T2-BASIC-2SP` | Basic と token 間の 2 SP を受理する。 | AC-15 |
| T2 | `M-T2-BASIC-TAB` | Basic と token 間の tab を受理する。 | AC-15 |
| T2 | `M-T2-BASIC-OWS` | token 後方の OWS を受理する。 | AC-15 |
| T2 | `M-T2-BASIC-BASE64` | URL-safe Base64 alphabet を受理する。 | AC-15 |
| T2 | `M-T2-COMPARE-LENGTH` | credential を可変長のまま比較する。 | AC-16、AC-34 |
| T2 | `M-T2-SOURCE-LIMIT` | 送信元 6 回目を 401 にする。 | AC-18 |
| T2 | `M-T2-GLOBAL-LIMIT` | global 101 回目を 401 にする。 | AC-19 |
| T2 | `M-T2-GLOBAL-RETRY` | global 先行 429 で per-source の Retry-After を使う。 | AC-19、AC-20 |
| T2 | `M-T2-RATE-PEER-HEADER` | rate key を accepted peer でなく proxy header から導出する。 | AC-5、AC-18、AC-32 |
| T2 | `M-T2-MAP-101` | global 満杯時に 101 個目の source entry を割り当てる。 | AC-19、AC-21 |
| T2 | `M-T2-PASSWORD-OUTPUT` | password を status へ含める。 | AC-23、AC-27、AC-30 |
| T2 | `M-T2-AUTHORIZATION-OUTPUT` | Authorization を journal へ含める。 | AC-23 |
| T2 | `M-T2-UNRESTRICTED-CONFIRM` | 明示確認なしで unrestricted を保存する。 | AC-26 |
| T2 | `M-T2-IFACE-DIVERGE` | wizard だけ権威的列挙と異なる候補を使う。 | AC-1、AC-25 |
| T2 | `M-T2-NONE-RESIDUE-UNLINK` | `none + 安全な残骸 → none` で unlink を省く。 | AC-13、AC-24、AC-28 |
| T2 | `M-T2-NONE-RESIDUE-FSYNC` | 残骸 unlink 後の directory fsync を省く。 | AC-24、AC-28 |
| T2 | `M-T2-CONFIG-FILE-GROUP` | `--config-file` の group writable (`0664`) を受理する。 | AC-24、AC-28 |
| T2 | `M-T2-STAGE-BEFORE-SECRET` | 前処理 (a) より前に `staged` を作る。 | AC-28 |
| T2 | `M-T2-PASSWORD-REDISPLAY` | 再実行で live の `web.password` を読んで端末へ表示する。 | AC-27、AC-28 |
| T2 | `M-T2-HEAD-401` | HEAD 401 の Content-Length を 0 にする。 | AC-17、AC-39 |
| T2 | `M-T2-HEAD-413` | HEAD 413 の Content-Length を 0 にする。 | AC-39 |
| T2 | `M-T2-HEAD-429` | HEAD 429 の Content-Length を 0 にする。 | AC-20、AC-39 |
| T2 | `M-T2-HEAD-500` | HEAD 500 の Content-Length を 0 にする。 | AC-39 |
| T2 | `M-T2-HEAD-502` | HEAD 502 の Content-Length を 0 にする。 | AC-39 |
| T2 | `M-T2-ENABLE-NO-SUMMARY` | 完全な既存設定の対話 enable で要約と 1 問を出さずに前処理へ進む。 | AC-24 |
| T2 | `M-T2-RECONF-AFX-STOP` | READY 未達時に enable の `checked` 失敗処理を流用して afx を止める。 | AC-42、AC-46 |
| T2 | `M-T2-RECONF-KEYS-WRITE` | 入口で principal を再 enroll して鍵 dir に書く。 | AC-43 |
| T2 | `M-T2-RECONF-STAGE-WRITE` | 入口照合に enable の実物照合を使い、`installed` への巻戻しと `stage_mismatch` を stage file に書く。 | AC-41、AC-43 |
| T2 | `M-T2-RECONF-REQUIRE-OPS-ACTIVE` | 入口照合で ops-web の unit の active を要求する。 | AC-41、AC-44 |
| T2 | `M-T2-RECONF-START-WHEN-INACTIVE` | afx が inactive でも ops-web に start を送る。 | AC-46 |
| T2 | `M-T2-RECONF-ROLLBACK-OLD-CONFIG` | probe 失敗時に旧 config と旧 secret を書き戻す。 | AC-45 |
| T2 | `M-T2-RECONF-SKIP-STOP` | 手順 (1) の stop と停止確認を省いて手順 (2) へ進む。 | AC-44 |
| T2 | `M-T2-RECONF-START-WITHOUT-RESTOP` | 手順 (4) を start だけにし、直前の stop と `is_stopped` を省く。 | AC-44、AC-46 |
| T2 | `M-T2-RECONF-NO-SETUP-LOCK` | reconfigure が setup lock を取らない、又は手順 (4) の前に解放する。 | AC-41 |
| T2 | `M-T2-DISABLE-NO-SETUP-LOCK` | `afx ops <feature> disable` が setup lock を取らない。 | AC-41 |
| T2 | `M-T2-ENABLE-RESTART-ON-INTERMEDIATE` | terminal enabled の実物照合で設定検査を省き、中間の組でも `installed` へ戻して起動する。 | AC-49 |
| T3 | `M-T3-USER-GRAMMAR-UPPER` | `user` の大文字を受理する。 | AC-12、AC-34 |
| T3 | `M-T3-USER-GRAMMAR-COLON` | `user` の `:` を受理する。 | AC-12、AC-34 |
| T3 | `M-T3-USER-GRAMMAR-NEWLINE` | `user` の改行を受理する。 | AC-12、AC-34 |
| T3 | `M-T3-CREDENTIAL-FIXED-AFX` | 設定 `user` を無視して `b"afx:" + password` を比較する。 | AC-14、AC-15、AC-34 |
| T3 | `M-T3-STATUS-USER-OMIT` | Basic の status 行から `user=<user>` を落とす。 | AC-30 |
| T3 | `M-T3-PASSWORD-BOUNDARY-LOW` | 7 byte の password を受理する。 | AC-12、AC-24、AC-28、AC-34 |
| T3 | `M-T3-PASSWORD-BOUNDARY-HIGH` | 33 byte の password を受理する。 | AC-12、AC-24、AC-28、AC-34 |
| T3 | `M-T3-PASSWORD-CONFIRM` | 手入力 password の再確認の不一致を保存へ進める。 | AC-24、AC-27 |
| T3 | `M-T3-WIZARD-BIND-LABEL` | 待受説明又は候補の interface 名を表示しない。 | AC-24、AC-25 |

## 10. 変更ファイルと task 表

### 10.1 変更ファイル (予定)

| 領域 | ファイル | 変更 |
|---|---|---|
| 設定 | `afx-ops/afx_ops/config.py` | bind、allow、auth、user の `re.fullmatch` grammar、組み合わせ、固定 reason を追加する。 |
| interface | `afx-ops/afx_ops/interfaces.py`、`afx-ops/afx_ops/cli.py` | bounded `ip -j addr show up` による権威的な列挙を 1 実装だけ置き、afx-ops 内の probe / production と `afx-ops interfaces` から共用する。`ifname` 必須の JSON version 2 schema と bounded command を追加する。 |
| pre-bind / allow | `afx-ops/afx_ops/isolation/accept_loop.py` | 設定 address の bind と listener 検査、accept 直後の peer allow を追加する。 |
| secret / 起動 | `afx-ops/afx_ops/isolation/startup.py` | T1 で none の secret dir / 未知 entry / 残骸検査、T2 で basic の `web.password` 読取り、T3 で production / probe 共通の 8〜32 byte password 境界、設定 bind の pre-bind を追加する。 |
| seccomp | `afx-ops/afx_ops/isolation/profiles.py` | 緩和せず、現行の AF_INET / AF_INET6 拒否と accept4 だけを pin する。 |
| HTTP | `afx-ops/afx_ops/web/{runtime,request,headers,auth}.py` | allow 配線、Host、設定 user を使う Basic credential、`web/auth.py` の `MAX_TOKEN_BYTES = 88` と `MAX_CREDENTIAL_BYTES = 65`、rate limit、401 / 429 / HEAD、固定 counter / journal を追加する。 |
| probe | `afx-ops/afx_ops/probe.py` | 共通 interface 列挙を呼び、allow、auth / user / secret、実 bind / listen / getsockname を検査する。 |
| CLI | `src/agentic_fx/entry.py` | command を `afx ops <feature> <verb>` の階層にし、`afx ops web enable` に `--ask`、`--non-interactive`、`--config-file`、`--password-file`、`--secret-action` を追加する。`afx ops web reconfigure` と別名 `reconf` を追加する。旧形の案内つき別名は CLI 整理 spec の項目 (7) で扱う。 `afx ops <feature> disable` は setup lock を取得してから `run_ops_command` へ入る。 |
| 本体 interface / reader | `src/agentic_fx/ops_setup/interfaces.py`、`web_setup.py`、`feature_config.py` | `afx-ops interfaces` の version 2 / `ifname` を受理し、8〜32 byte password 境界、`user` key、writer の basic 時だけ user を書く規則、status・完全性の判定・要約・§5.2 末尾の設定検査が共用する本体 reader (§2.3 の G / C 表を評価する) を追加する。本体から afx_ops を import しない。 |
| wizard / writer | `src/agentic_fx/ops_setup/web_wizard.py`、`web_setup.py`、`feature_config.py` と bounded subprocess helper | `afx-ops interfaces` 経由の候補列挙（escape した interface 名を含む）、既存設定の要約と 1 問、安全な password の維持 / 再設定、不足質問と `--ask` / reconfigure の全項目質問、none 残骸の明示 remove、非対話 file grammar、atomic secret / config、round-trip を追加する。stage を probe より先に判定する順序 (terminal enabled では probe も質問もしない)、web 5 key だけの `--config-file` と共通 key の注入 / 拒否を追加する。 |
| stage / status | `src/agentic_fx/ops_setup/stages.py`、`web_setup.py` | 既存 enable の `staged` より前に完結する config / secret 前処理 ((0) 一時 file 除去、(a) secret、(b) config、probe、(c) `staged`) と crash 点ごとの再実行動作を追加し、`--ask` の入口状態、Basic 時の user を含む公開範囲と unavailable の固定 status を実装する。 web の terminal enabled の実物照合 (`_verified_stage`、`stages.py:353`) に、`installed` へ戻す前の設定検査を加え、許可でなければ stage に書かず `invalid_state` とする。 |
| reconfigure | `src/agentic_fx/ops_setup/reconfigure.py` (新規) | §5.4 の読み取りだけの入口照合、enable と共用の前処理 (0)、(a)、(b) と probe、ops-web だけの stop / start / READY 確認を実装する。stage file、鍵、marker、instance flock に触れない。 入口では `_unfinished` と marker の検査、`resolve_ops_exec`、`_principal_active` と `_units_in_place` の変種 (stage に書かず、`daemon_reload` を呼ばず、資材は file 比較と `NeedDaemonReload` で照合する) を使う。 |
| systemd | `src/agentic_fx/ops_setup/systemd.py`、`src/agentic_fx/ops_setup/stages.py` の `SystemdPort` | `reset_failed(unit)` (`systemctl --user reset-failed <unit>`) を追加する。reconfigure は ops-web の unit にだけ使う。 |
| test | `afx-ops/tests/{isolation,web}/`、`afx-ops/tests/test_{config,probe}.py`、`tests/ops_setup/web_support.py`、`tests/acceptance/test_web_access_docs_verbatim.py`、`tests/ops_setup/` | §9 の T1 / T2 / T3 観測点、password 7 / 8 / 32 / 33 byte と改行入り user fixture、境界値、実 process、運用文書の逐語 pin を追加する。 |
| 運用文書 | `docs/operations/ops-api-2026-10-09.md` §10.1〜10.5、`docs/operations/first-run-acceptance.md` | 平文 HTTP、到達範囲、同じ checkout の afx-ops を使う版ずれの reason、旧 33〜128 byte password の回復、password を含む設定変更の `afx ops web reconfigure` 手順 (ops-web だけの短時間停止)、disable → enable `--ask` との違いと afx の停止時間、残余リスクを記載する。 first-run の受入文書には、`afx init` の再実行で web の要約と 1 問、Basic username の表示が出ることを書く。 |

### 10.2 task 表

| task | 範囲 | test 完成形の要点 | 規模 |
|---|---|---|---|
| T1 bind + allow | config と writer (`ops.toml` の filesystem 安全性を含む)、bounded `ip -j` interface 列挙と `afx-ops interfaces` command、設定 address の pre-bind / getsockname、accept 直後の allow、全 bind の Host 検査、probe、seccomp pin、`auth=none` の secret dir / 未知 entry / 残骸 password 検査と固定許可 secret 名を実装する。単独公開は localhost 又は非空の限定 allow 付き LAN に限る。 | AC-1〜AC-13 の T1 / none 部分、AC-25 の package / command / probe / production の一致、AC-29、AC-31〜AC-33、AC-35、AC-36、AC-39 の T1 部分、AC-40 の T1 集合。T2 の Basic、rate limit、wizard UI / transcript、`M-T2-IFACE-DIVERGE`、`--ask`、非対話 secret 導線、status、運用文書は完了条件に含めない。 | M |
| T2 auth + 運用導線 | `auth=basic` の password 読取り / 比較、100 entry 上限の rate limit、本体から `afx-ops interfaces` を呼ぶウィザード、`--ask`、非対話 file / secret action、残骸の明示 remove、`staged` 前に完結する enable 前処理と crash 点ごとの再実行、既存設定の要約と 1 問、afx に触れない `afx ops web reconfigure` (別名 `reconf`)、無制限 LAN の解禁、status、運用文書を実装する。T1 の none 残骸検査は維持する。 | AC-1 / AC-25 の wizard 観測、AC-12 の T2 / basic 部分、AC-14〜AC-30、AC-34、AC-39 の追加部分、AC-41〜AC-49、AC-40 の T1 + T2 集合。Authorization の全失敗形、rate limit、bounded discovery、config / secret 前処理の crash recovery、reconfigure の afx 不接触と crash 点、canary、password 一度表示を含む。 | M |
| T3 wizard UX + Basic user | 実機確認で確定した 1〜5 を実装する。afx-ops の `config.py` user key、`interfaces.py` の `ifname` 必須 JSON version 2、`isolation/startup.py` の password 境界、`web/auth.py` の `MAX_TOKEN_BYTES = 88` / `MAX_CREDENTIAL_BYTES = 65` と `b"<user>:" + password` credential、本体 `ops_setup/interfaces.py` の v2 受理、`web_setup.py` / `feature_config.py` の password 境界と user、本体 reader / writer / wizard / status、待受説明と interface 名を含む wizard、アクセス制限、安全な password の維持 / 再設定、username、password 自動生成 / 再確認、運用文書を**同じ merge**で更新する。片側だけの更新は禁止する。チケット `web-basic-username-not-shown-to-user` はこの task に吸収する。 | AC-12、AC-14、AC-15、AC-23〜AC-30、AC-34、AC-40、AC-47 の T3 集合。user grammar、dynamic credential、status、password 7 / 8 / 32 / 33 byte、手入力確認 3 回、interface 名を含む UI transcript、運用文書と逐語 pin を検証する。`M-T3-USER-GRAMMAR-{UPPER,COLON,NEWLINE}`、`M-T3-PASSWORD-BOUNDARY-{LOW,HIGH}` を 1 条件ずつ実行する。 | S〜M |

T1 は T2 より先に統合できる。
T1 の LAN 公開は allow-only の限定公開であり、無制限公開ではない。
T2 は T1 の allow と Host の境界を緩めない。

本 spec の T2 と CLI 整理 spec (現時点では `cli-reorg` の branch にある) は、どちらも `src/agentic_fx/entry.py` を変える。
merge は CLI 整理 spec の A1 (argv shim) を先にし、本 spec の T2 をその上に載せる。
T1 は `entry.py` を変えないため、この順序の制約を受けない。

## 11. 後続と非目標

- enroll 済みの disable → enable で afx 停止を省く fast-path。
- TLS 終端と証明書の生成又は更新。
- IPv6 の bind、allow、rate-limit key。
- `0.0.0.0` bind と複数 interface の同時 listener。
- reverse proxy の信頼設定と `Forwarded` / `X-Forwarded-For` の解釈。
- firewall、nftables、cloud security group の自動設定。
- cookie session、明示 logout、session rotation。
- password の live reload。
- hostname 又は mDNS 名での bind と Host 許可。
- allow の DNS 名、interface 名、動的 group。
- 認証失敗を daemon の監査記録へ保存する機能。
- rate-limit 状態の process 間永続化。

durable な段つきの稼働中再設定 (仮置きの後続チケット `web-live-reconfigure`) は、§5.4 の afx に触れない reconfigure により不要になったため後続に置かない。

## 12. 残余リスク

| 点 | 利用者責任として残ること |
|---|---|
| 設定変更の停止 | `afx ops web reconfigure` の間は ops-web が止まり、web が数秒から十数秒見えない。afx は止まらない。`afx ops web disable` → `afx ops web enable --ask` を使う場合は、enable が現行契約どおり afx を停止して再起動するため、ペーパー運用が数十秒停止し得る。enroll 済み fast-path は非目標である。 |
| reconfigure 中の afx 起動 | reconfigure 中に afx が起動又は再起動すると、`Wants=` で ops-web がその時点の live 設定 (旧設定、中間の組、目標のいずれか) で起動し得る。中間の組は、production が probe と同じ決定木を使うため fail closed となる。旧設定で起動した instance は、手順 (3) の各 probe の前の止め直しと、手順 (4) の stop → `is_stopped` → start で必ず置き換わる。残るのは、afx の起動から次の止め直しまでの間、旧設定の instance が reconfigure 前と同じ公開範囲で応答し得る窓である。 |
| 平文 HTTP / 能動的 LAN 中間者 | 同じ経路を観測又は改変できる者は Basic credential と表示内容を盗聴・改変できる。ARP spoofing 等の能動的中間者も防げず、Basic は暗号化でも server 認証でもない。 |
| IP allowlist | IP spoofing、ARP spoofing、DHCP の払い出し変更、NAT により、端末の人間又は機器 identity を保証できない。 |
| 到達範囲 | allow 内の侵害済み端末は到達できる。unrestricted では、LAN、VPN、port-forward 等を含め、このアドレスへ到達できる全 IPv4 source が戦略の diff を読めます。host firewall、router、container、cloud network の実効範囲を製品は検証しない。 |
| allow 外洪水 | 64 accept / tick と早期 close で公平性と資源消費を有界化するが、回線、kernel backlog、CPU を飽和させる DoS は防げない。 |
| slowloris | 接続枠 16 と 30 秒 timeout は被害を制限するが、allow 内 source が枠を占有して一時的に正規要求を妨げられる。 |
| global rate limit | 分散又は共有 source の失敗により global 100 件窓へ達すると、正しい利用者も最大 60 秒 lockout される。 |
| 短い password の総当たり | 8 byte を下限とする裁定では、ローカル (LAN) 運用は rate limit (送信元 5 / 60 秒、全体 100 / 60 秒) と平文 HTTP の盗聴リスクの方が支配的であり、短い password の総当たりは許容できると利用者が裁定した。WAN に公開する場合は自己責任である。 |
| 分散総当たり | 送信元別 / global の固定窓は試行速度を制限するが、時間を空けた攻撃、複数 process / host、credential の別経路漏えいを防がない。 |
| rate-limit の再起動 reset | rate-limit は process 内状態であり、通常再起動や `accept_exhausted` 後の systemd 再起動で履歴が消える。永続化は今回の非目標であり、再起動後は新しい送信元別 5 回 / global 100 回の窓が始まる。 |
| 生成 password の初回表示 | 生成値は一度だけ表示するため、その時点の画面共有、端末 scrollback、肩越しの観察から漏えいし得る。製品は端末側の記録を消去できない。 |
| 旧 password の移行 | T2 で許容した 33〜128 byte の `web.password` は T3 後に `secret_invalid` となる。reconfigure は対話・非対話とも不安全 secret で停止する (install でも置き換えない) ため、回復は停止中に `web.password` を削除してから reconfigure で再設定する 1 経路に限る。運用文書 §10 に手順を書く。 |
| 本体と afx-ops の版ずれ | `resolve_ops_exec` は PATH 上の afx-ops を優先する。必ず同じ checkout の afx-ops を使う。新しい本体と旧 afx-ops の組では、`user` を未知 key として拒む `config_invalid`、又は旧 interface JSON v1 を拒む `interface_lookup_failed` が出る。いずれも fail closed であり、両方を同じ版へそろえて回復する。 |
| Host 検査 | DNS rebinding や誤転送への defense-in-depth であり、network reachability、allow、auth、TLS の代替ではない。 |
| Basic logout | browser が credential を保持するため、確実な logout 操作を提供できない。browser を閉じても保持が続く場合がある。 |
| port の競合 | probe は port を予約しない。probe 成功後に別 process が同じ port を取ると、本番起動は `listener_invalid` で fail closed となり、systemd の start-limit に当たって再試行が止まり得る。 回復は `afx ops web reconfigure` であり、start の前に ops-web の `reset-failed` を送るため start-limit の後でも再実行できる。 |
| iproute2 への依存 | 非 loopback の待受候補と実在確認は `ip -j addr show up` に依存する。`ip` が無い、又は版の違いで出力が §5.1 の schema に合わない環境では、非 loopback の bind を `interface_lookup_failed` で拒否する。loopback の待受は影響を受けない。 |
| bind address の変化 | DHCP 等で設定 address が失われると、probe 又は次回起動が `bind_not_local` / `probe_bind_failed` で止まる。自動で別 address へ広げない。 回復は、利用できる address を選び直す `afx ops web reconfigure` である。start の前に ops-web の `reset-failed` を送るため、crash loop で start-limit に当たった後でも再実行できる。 |
| read-only の限界 | 変更権限は無くても、損益、稼働状態、ログ、承認詳細、戦略 diff は機密情報である。 |

## 13. 変更履歴

| 日付 | 版 | 変更 | 理由 | commit |
|---|---|---|---|---|
| 2026-10-23 | v0.1 | C0 下書きを新規作成。bind、allow、auth、接続順、隔離、probe、ウィザード、AC、T1 / T2 を定義した。 | チケットのユーザー裁定と第二意見 2 回目の是正 3 点を amendment spec に固定するため。 | — |
| 2026-10-23 | v0.2 | 固定 reason 決定木、FeaturePlan / secret fd、durable reconfigure、Host / password / bind scope、accept fairness、rate-limit queue、discovery / 非対話契約、旧 spec 置換、AC-1〜AC-40、残余リスクを確定した。 | 設計レビュー 1 周目 sol、High 5 / Medium 8 を全採用。 | — |
| 2026-10-23 | v0.3 | 一意な組み合わせ表、目標 config 全文を使う reconfigure recovery、T1 の none secret 検査、EMFILE 契約、stdlib interface 列挙、global 先行 Retry-After、Host / Basic wire grammar、観測可能な status / mutation 集合を確定した。 | 設計レビュー 2 周目 sol、High 3 / Medium 5 を全採用し、1 周目の未閉鎖 7 件 (#1、#3、#5、#7、#8、#10、#12) を閉鎖。 | — |
| 2026-10-23 | v0.4 | mixed-unrestricted の拒否、表だけで完結する reason oracle、`afx-ops interfaces` subprocess 契約、停止中 afx の reconfigure、100 entry rate map、初回残骸削除導線、HEAD 413、accept journal、ioctl skip、旧 spec secret 置換、再起動 reset リスク、1 変異 1 ID を確定した。 | 設計レビュー 3 周目 sol、High 3 / Medium 7 / Low 1 を全採用し、2 周目の未閉鎖 4 件 (#1、#2、#5、#8) を閉鎖。 | — |
| 2026-10-23 | v0.5 | 稼働中の reconfigure を初版から外し、disable → enable `--ask`、非対話 input grammar、enable 前処理 recovery、accept syscall 64 試行上限、T1 / T2 観測境界、2 層 reason oracle、unavailable status を確定した。 | ユーザー裁定 案 C (2026-10-23)、設計レビュー 4 周目 sol High 3 / Medium 4 全採用、3 周目未閉鎖 #6 閉鎖。 | — |
| 2026-10-23 | v0.6 | enable 前処理を `staged` の前に完結させ (secret → config → probe → `staged`、crash 点ごとの再実行と一時 file 除去)、生成 password の表示を (a) の後 1 回に定義し、G2 を `ops.toml` の filesystem 安全性まで広げて `config_dir_invalid` に統一し、interface 列挙を bounded `ip -j addr show up` に変え (iproute2 前提)、`--config-file` の group / other writable を拒否し、enable の入口表を追加し、AC-37 / AC-38 の行を除去し、port 競合と iproute2 依存を残余リスクに加えた。 | 設計レビュー 5 周目 sol、High 1 / Medium 3 / Low 3 全採用。 | — |
| 2026-10-23 | v0.7 | command を `afx ops <feature> <verb>` (web は enable / disable / reconfigure / status、`reconf` は別名) に改め、旧形の別名を CLI 整理 spec (7) に委ねた。enable で既存設定の要約 1 行と「このまま / 変更する」の 1 問を出すようにした (非対話は要約だけ)。afx、鍵、enable の stage に触れない `afx ops web reconfigure` (§5.4: 読み取りだけの入口照合、setup lock、ops-web だけの stop / start、rollback なし、crash 点表) を T2 に加え、入口表に reconfigure 列、AC-41〜AC-48 と mutation 8 個、§8.1 の #8 / #9、§12 の 2 行を加え、§11 の稼働中再設定を外した。 | ユーザー裁定 C' とコマンド階層 (2026-10-23 22:12)。 | — |
| 2026-10-23 | v0.8 | reconfigure の手順 (3) の各 probe の前と手順 (4) の start の前に ops-web を止め直し (手順 (4) は stop → `is_stopped` → `reset-failed` → start)、start 失敗時に afx を観測し直すようにした。`afx ops <feature> disable` にも setup lock を取らせた。terminal enabled の enable で stage を probe より先に判定し、`installed` へ戻す前に副作用の無い設定検査を加えた (AC-49)。`ops.toml` の writer 所有の共通 key (`instance_root`、`key_dir`) を §2.1 と G3a / G3b に加え、`--config-file` を web の 4 key に限った。AC-12 に本体 reader を 4 入口目として加えた。入口照合を daemon_reload なし (file 比較と `NeedDaemonReload`) にし、`resolve_ops_exec`、他 feature の未終端操作と marker、鍵の状態ごとの reason と案内を定めた。要約を `許可範囲 <N> 件`、loopback は `自機のみ`、stderr 出力に改めた。§10.1 の CLI を `entry.py` に直し、merge 順を §10.2 に書いた。mutation 4 個を加え、§12 の「reconfigure 途中の enable」行を削除した。 | 設計レビュー 6 周目 opus、High 1 / Medium 3 / 吸収可 6 を全採用。収束: 残りは差分の閉鎖確認 1 本。 | — |
| 2026-10-24 | v0.9 | §5.3 の status reason を「`not_configured` + 共有 reader が返す G 層 / C1〜C7 の最終 reason」に広げ、`secret_missing` / `allow_required` を含む表と AC-30 の観測点を追加した。§5.2 の要約の出力先を「要約だけ stderr、prompt は既存 `ConsoleIO` の stdout のまま」に狭めた。 | 差分閉鎖確認 (codex terra) の Medium 1 (§5.3 の限定列挙が AC-12 の 4 入口同一 reason と矛盾) と Low 1 (stdout 契約が対話 prompt と衝突) | |
| 2026-10-24 | v0.9 | status は stage を先に読み、未設定 / disabled は reader を呼ばず `not_configured`、それ以外は共有 reader の最終 reason (G1 は `config_dir_missing`、`ops.toml` 不在は `config_invalid`)。AC-12 の fixture は stage を terminal enabled に固定。 | 差分再確認 (codex terra) の Medium 1 (G1 の `config_dir_missing` と `not_configured` の適用条件が不定) | |
| 2026-10-24 | v0.9a | accept の接続単位の errno 集合 (`EPROTO` / `ENETDOWN` / `ENOPROTOOPT` / `EHOSTDOWN` / `ENONET` / `EHOSTUNREACH` / `EOPNOTSUPP` / `ENETUNREACH` と `ENOBUFS` / `ENOMEM`、`ECONNABORTED` と同扱い) を §3.1 / §2.4 / AC-35 に追加し、`accept_failed` の rc を 72 から専用の 74 に分け、renderer が reply の形の不一致 (上記 5 例外型) で落ちる場合を 502 と明記した。 | /code-review high の指摘 (一過性 errno での全 web 停止、`accept_failed` と `accept_exhausted` の rc 共用) | |
| 2026-10-24 | v0.9b | §2.2 の `web.password` を「一度だけ読む」から「検査と読取りで 2 回開いてよい (同じ検査)」に。 | T2a 実装レビュー (opus) の L-2 | |
| 2026-10-24 | v0.9c | §3.4 に、Authorization が無い要求は 401 を返すが rate limit の失敗に数えないことを追記した。 | T2a /code-review high の指摘 | |
| 2026-10-24 | v0.9d | §3.3 と AC-16 の文言を、Authorization が無い要求は認証試行ではなく比較 0 回、header があれば壊れた形でも dummy と 1 回比較する、に直した。 | T2a 閉鎖確認の指摘 | |
| 2026-10-24 | v0.9e | §3.3 の header 無し 401 を「rate limit 中でなければ」に限定 (§3.4 と実装に合わせる)。 | T2a 差分再確認 (codex terra) の Low | |
| 2026-10-24 | v0.10 | 実機確認後のウィザードを、待受 address の説明と interface 名、角括弧内の初期値、アクセス制限の 4 択へ改めた。`user` key と動的 Basic credential、status の user 表示、password の 8〜32 byte・空 Enter 生成・手入力確認、`--password-file` 境界、AC / mutation / T3 を追加した。 | ユーザー実機確認の指摘と裁定。 | `eaec85e` |
| 2026-10-24 | v0.11 | 安全な既存 Basic password の維持 / 再設定、対話・非対話の対応、生成 password と要約の username 表示、`re.fullmatch` と writer 規則、interface JSON v2 / password 境界の両 package 同時更新、旧 password と版ずれの回復、AC / mutation / 運用文書 pin を追加した。 | v0.10 レビューとユーザー裁定 (2026-10-24 18:06)。 | — |
| 2026-10-24 | v0.11a | 旧 password (33〜128 byte) の回復手順を「停止中に削除してから reconfigure」の 1 経路に統一 (§5.2 の非対話表と矛盾していた install 直接経路を除去)。 | v0.11 差分閉鎖確認 (codex terra) の Medium | |
| 2026-10-24 | v0.11b | §5.2 の資格情報の再質問に、失敗理由の固定文と残り回数を stderr に出す規定を追加。 | ユーザー実機確認「なぜ失敗したか分からない」 | |
| 2026-11-09 | v0.12 | `ops.toml` の `write` (真偽値、既定 false) を reader が読み、`write_requires_auth` / `write_requires_loopback` を §2.4 の reason と決定木 (手順 2b) に足した。status の公開範囲 1 行の末尾に `write=on|off` を付ける。 | web 書込みの有効化 (段 B1 の 4 段目) | |
| 2026-11-09 | v0.12a | 対話の質問 3 の後に、自機のみでも認証 (なし / Basic) を尋ねるようにした。書込みが有効な web の reconfigure では Basic に固定する。 | 書込みの前提 (loopback + Basic) を対話で作れるようにする、2026-11-09 利用者裁定。 | |
| 2026-11-09 | v0.12b | reconfigure の手順を、目標の収集と拒否の判定の後に一時 file の除去 (0) を置く順へ直した (AC-44 も同じ)。保持すべき write を設定全体の検証から分け、書込みの鍵の状態と照合する規則 (`write_state_undecided`) を足し、壊れた live 設定の修復を読取専用の構成に限って戻した。 | 全面拒否が §5.4 の修復の契約を閉じていたため。 | |
| 2026-11-09 | v0.12c | 鍵の照合の principal を保持すべき write に応じて `ops-web` / `ops-web-write` とし (§5.4、AC-41)、鍵の不一致の案内も write に応じて書く。判定不能でも書込みの鍵が未登録・revoked なら false として修復することを明記した。`write_state_undecided` の案内を手での修復の手順にし、disable 後の再 enable の入口にも同じ照合を課し、`--no-write` が write=false でも書込みの鍵が生きていれば revoke まで進めるようにした。 | 閉鎖確認の指摘 (再 enable で write を落とせる、回復の案内が出口でない)。 | |
| 2026-11-10 | v0.12d | write と書込みの鍵の整合を 1 つの判定に集約し、enable (fresh・再開・再照合)・disable (とその再開)・reconfigure・`enable --write` の早期成功がそれを通ることを定めた。preparing は `write_key_preparing` で `--write` / `--no-write` の再実行へ案内し、有効でない web の `--write` / `--no-write` を不整合のときの回復の経路にした。 | 閉鎖確認 3 の指摘 4 件 (入口ごとの照合が毎周穴を出す)。構造で直す利用者裁定。 | |
| 2026-11-10 | v0.12e | disable を整合の判定の対象から外し、食い違い・鍵 dir・ops.toml の読取りの失敗でも web を止めるようにした。判定が不整合 (読取りの失敗で確かめられないときを含む) なら警告 1 行を出し、書込みの鍵が未登録・revoked なら ops.toml が読めなくても整合として警告しない (閉鎖確認 3 の「disable は不整合なら拒否」を置き換え)。 | 止める操作が壊れた状態で止められなくなるのを避ける。権限は広がらず、次の enable が止める。コードレビューの指摘と指揮者の裁定。 | |
