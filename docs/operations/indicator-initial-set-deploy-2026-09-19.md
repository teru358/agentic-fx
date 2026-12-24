# 標準指標の初期セット 9 本 — 配備手順 (2026-09-19)

**暫定手順**。[first-run-setup] (初回起動の対話ウィザード) が一括配備の手順に
置き換える予定。**恒久なのは手順の細部ではなく「採用には人間の明示的確認が要る、
LLM の自動配備経路は作らない」という規律のほう** — この規律は [first-run-setup]
のあとも変わらない。

対象は `docs/examples/plugins/{sma,ema,rsi,macd,bollinger,atr,adx,stochastic,ichimoku}`
の 9 本 (`docs/examples/plugins/{rsi_indicator,rsi_pullback,sma_cross}` は既存で対象外)。
配備先の新コマンド・新機構・LLM の自動配備経路は無い — 既存の `afx plugin bless`
(人間 CLI) をそのまま使う。

## 手順 (0)〜(6)

### (0) 既存の配備名との衝突確認

配備前に、以下のいずれの名前も `plugins/` に無いことを確認する:

```
ls -l plugins/
```

`sma` / `ema` / `rsi` / `macd` / `bollinger` / `atr` / `adx` / `stochastic` /
`ichimoku` のいずれかが既に存在する場合、この bless は**既存名の新版への切り替え**
になる。その名前を pin している strategy がある場合、pin 破れで inventory から
外れる可能性がある (設計書 §8 D3)。事前に依存 strategy の有無を確認すること。

### (1) コピー

9 本のうち配備する 1 本を選び、`docs/examples/plugins/<名前>` を
`plugins/_human/<名前>` へコピーする:

```
cp -r docs/examples/plugins/<名前> plugins/_human/<名前>
```

`__pycache__` や `.pytest_cache` が巻き込まれても問題ない —
`check_candidate_snapshot` (`gate_pytest.py`) がこれらを無視する。

### (2) bless

リポジトリの root で実行する。`afx` はプロジェクトの仮想環境 (`.venv/bin/afx`) に
入っているコマンドで、シェルの PATH には無い — **`uv run` を付ける**:

```
cd ~/project/agentic-fx
uv run afx plugin bless <名前> --from _human
```

端末から実行する。評価の後に `<名前>` の再入力を求め、一致しなければ何も書かずに rc=1 で終わる
(入力を 300 秒待っても揃わないときも同じ)。収益性フロア未達の警告は、確認の前に表示する。

以下、本書の `afx plugin ...` はすべて `uv run afx plugin ...` の意味である
(承認の操作は、別の端末で `uv run afx ctl --as approver ...` を打つ。対話 shell には承認・却下・再試行がない)。

### (3) 結果の確認

- **rc=0** の場合: stdout に `approval id=<N>` が出る (成功)。
- **rc=1 / `エラー: ` の 1 行**が出た場合:
  そこで停止し、失敗が (A) ゲート前・ゲート中か、(B) ゲート後かを判定して
  下の「失敗の 2 系統」の該当手順で収束させる。**既に配備済みの分は巻き戻さない**
  (設計書 §6.3) — 9 本は束ではなく、1 本ずつ独立に配備される。

### (4) 後片付け

```
rm -rf plugins/_human/<名前>
```

**bless された結果 (`plugins/<名前>` の symlink や `.versions/` 配下) は消さない。**
`_human/<名前>` を残したままにすると、後日の `afx plugin materialize <名前>` が
`FileExistsError` になる。

### (5) 9 本ぶん繰り返す

(1)〜(4) を `sma` / `ema` / `rsi` / `macd` / `bollinger` / `atr` / `adx` /
`stochastic` / `ichimoku` の 9 本ぶん繰り返す。順序に依存関係は無い。

### (6) 最終確認

service を再起動し、起動ログに 9 本が indicator として載ることを確認する。

> **(6) は人間の手動確認であり、自動テストの範囲外** (2026-09-19、1 周目レビュー)。
> 受入テスト `tests/plugin/test_indicator_initial_set.py` は (1)〜(5) を
> tmp 環境で逐語実行するが、**service の再起動と起動ログの目視は観測しない**。
> (1)〜(5) が通っても (6) を省略してよいという意味ではない。

## 失敗の 2 系統 (設計書 §6.3)

配備は 1 本ずつ独立している。**9 本は束ではない** — 途中で失敗しても、それまでに
配備済みの分は巻き戻らない。失敗の性質は「ゲート前・ゲート中」か「ゲート後」かで
まったく異なる。

### (A) ゲート前・ゲート中の失敗 (`check_source` / pytest / `max_bars` / `outputs_required`)

**何も残らない。** 候補を直して同じ名前でもう一度 bless するだけでよい。

指揮者の実測 (5 本目 `bollinger` の `test_plugin.py` をわざと壊した場合):

```
ValueError: plugin 'bollinger': test_plugin.py failed pytest gate (returncode=1)
```

- 先行 4 本 (`sma` / `ema` / `rsi` / `macd`) は配備済みのまま
- `.versions/bollinger` は作られない
- 未終端の journal は残らない
- pending の approval は 0 件

候補を直し、`plugins/_human/bollinger` を作り直して bless を再実行すればよい。

### (B) ゲート後の失敗 (version 作成・history 記録・symlink 切替)

**journal / pending approval / `.versions/` が残る。** 次に同じ名前で bless すると
`UnresolvedJournalError` になる。

**この例外は `ValueError` ではない** (`Exception` を直接継承)。CLI は
`UnresolvedJournalError` を個別に捕まえ、**rc=1 + `エラー: ` の 1 行**にする
(traceback は出ない)。メッセージ自身に収束手順が添えられる。

収束手順 (設計書 §6.3 (B) から逐語で転記):

1. `エラー:` を見て、**ゲート後の失敗かを判定**する
   (`.versions/<名前>/` が増えている / 同じ名前で bless し直すと
   `UnresolvedJournalError` になる → (B))。
2. `エラー: ` の 1 行から `op_id` と `approval_id` を読み取る。この例外の
   メッセージ自身が `op_id=...` と `approval_id=...` を含む (逐語:
   `plugin '<名前>': an unresolved switch journal (op_id=..., approval_id=...)
   blocks bless — resolve it first (reconcile or approval retry)`)。
   **または、`afx ctl approval list` を打てば同じ情報が
   一覧で見える** (pending approval id + 未終端の切替ジャーナルの `op_id` /
   `name` / `phase` / `approval_id`)。
3. `afx ctl approval show <approval_id>` を見て status を確認し、
   次を実行する:
   ```
   afx ctl --as approver approval retry <approval_id>
   ```
   `preparing` / `versioned` / `recorded` を終端させる唯一の手段はこれ。
   **サービスの再起動だけではこの 3 phase の journal は終端しない**
   (`switch.py:180-183` が再起動時の reconcile でこれらを skip する)。
   `switched` で止まった行も、`approval retry` が**巻き戻してから新しい
   journal 行で手順を頭から流し、配備まで完了する**。
4. それでも解けない場合 (live が第三者に触られている `foreign` 等) は
   **自動収束しない** — `afx ctl --as approver approval retry <approval_id>` の応答、または
   `logs/activity.log` の `switch_retry_unrecognized_live_target` /
   `switch_reconcile_unrecognized_live_target` を確認し、人間が
   `plugins/<名前>` の symlink の状態を見て判断する。
5. **同じ bless をもう一度実行して `UnresolvedJournalError` が出ないこと**
   (= 未終端 journal が無いこと) **を確認する。** この手順は**どの phase でも
   確認 (no-op)** として働く — `approval retry` が既に配備まで完了させて
   いるので、再 bless は不要 (`foreign` のときだけ人間の判断が要る)。

**`approval retry` の効き方は失敗した phase によって変わる** (指揮者の実測、
2026-09-19):

| 失敗した phase | 症状 | `approval retry` 後 | 手順 5 の再 bless |
|---|---|---|---|
| `preparing` (版作成で失敗) | `.versions/` は増えていない | journal 終端 + **配備完了** | 確認 (同内容なので切替は no-op) |
| `versioned` / `recorded` (版はできた / history・切替直前) | **`.versions/<名前>/<hash>` が増えている** | journal 終端 + **配備完了** | 確認 (同上) |
| `switched` (切替で失敗し live が新 target を指していない) | live が無い / 旧 target のまま | journal 終端 + **配備完了** (停止行を巻き戻して閉じ、新しい journal 行で手順を頭から流す) | 確認 (no-op) |

`switched` の行は解消済み: `approval retry` は live の指す先を分類し、
`not_switched` (旧 target のまま、または live が無い) なら巻き戻してから
新しい journal 行で配備まで完了させる。live が第三者に触られている
(`foreign`) ときだけ、触らず自動収束せずに人間待ちになる。

**`preparing` / `versioned` / `recorded` は再起動では終端しない**
(`switch.py:180-183` が skip する) — これが「`approval retry` が唯一の手段」の
意味。**`switched` は再起動時の reconcile が扱う**ので、この 2 つの記述を
混同しないこと。

いずれの phase でも、**手順 5 (もう一度 bless する) を実行して確認する。**
`approval retry` が全ての phase で配備まで完了させるので、手順 5 は**どの
phase でも確認 (no-op)** になる。`foreign` (live が第三者に触られている)
のときだけ、手順 5 の前に人間が `plugins/<名前>` の状態を判断する必要がある。

## plugin 名が凍ったとき

`bless` / `retire` / (別の候補への) `approve` を打って、次のような表示が出ることがある:

```
エラー: plugin 'sma' has an unresolved switch journal (op_id=3, approval_id=12) blocks approval 7 — resolve it first (reconcile or approval retry)
  収束手順: `afx ctl approval list` → `afx ctl --as approver approval retry <approval_id>`
```

(`retire` は 2 行目のみ同じ文言で、1 行目に `approval_id=` を含まない —
`op_id=` だけが出る。)

これは「その plugin 名に未終端の切替ジャーナル (`preparing`/`versioned`/
`recorded`/`switched` のいずれか) が既に 1 本残っていて、新しい操作を
同じ名前に対して行えない」という意味 (IV-1: 非終端行は name ごとに高々 1 本)。
表示された `エラー: ...UnresolvedJournalError...` の文字列そのものに
`op_id=` (と、bless/approve 経路なら `approval_id=`) が含まれる。

**解く手順**:

1. `afx ctl approval list` を打つ。未終端 journal の節に
   `op_id` / `name` / `phase` / `approval_id` が並ぶ (`approval_id` が
   1 行目に出ていなかった場合もここで拾える)。
2. `afx ctl --as approver approval retry <approval_id>` を打つ。多くの場合これで完遂する
   (journal が終端になり、必要なら live まで配備される)。
3. **起動時 reconcile では解けない** — reconcile は `switched` 以外の
   非終端行 (`preparing`/`versioned`/`recorded`) をそもそも見に行かない。
   サービスの再起動を待っても名前は凍ったままなので、必ず人間が
   `approval retry` (または後述の `reject`) を打つ必要がある。
4. **版 dir の中身が候補と合わない場合** (`bless`/`approve` の残余で、
   直前に `content_hash mismatch` や `reverify_failed` を見ていたとき):
   版 dir を直さずに `approval retry` を打つと、`still_pending` には
   ならず `HistoryGitError: ... index blob hash mismatch ...` が
   そのまま上がってくる (`record_version` が版 dir の実ファイルを
   独立に再照合しているため)。この場合は先に版 dir
   (`plugins/.versions/<名前>/<artifact_hash>`) の中身を確認し、
   壊れていれば消してから (`create_version_dir` が候補から作り直す)
   `approval retry` を打ち直す。
5. **最後の手段**: `afx ctl --as approver reject <approval_id>` で閉じることもできる。
   `reject` はこの approval 自身の未完 journal を巻き戻して終端にするが、
   **live への副作用は「切替が既に済んでいた (`switched`) 行」に限られる**
   — 版 dir 作成・git 記録止まり (`recorded` 以前) の行は `_revert_one` の
   FS 副作用の条件 (`row["phase"] == "switched" and row["switch_required"]`、
   `switch.py:185`) に当たらないため、**live は今指している版のまま
   1 バイトも変わらない** (bless の残余のように `recorded` で止まっている
   行が典型)。`reject` すると、その approval 自体は「承認しない」で
   終わるので、必要ならあらためて `submit`/`bless` からやり直す。

## strategy 作者向けの注意

これらの indicator に依存する strategy は、自分の `max_bars` を
**400 以上**に宣言すること (設計書 §3.2)。9 本はいずれも `max_bars: 400` で
先頭依存の誤差が公差内であることが保証されているのはこの範囲のみで、
`max_bars` をこれより小さくすると値は計算されるが保証の範囲外になる
(例: `rsi` は `max_bars: 400` で最終値 `65.797529`、`max_bars: 200` では
`65.797530` — 食い違う。エラーにはならないが一致は要求できない)。

## 任意の後片付け

配備済み plugin の disable / rollback / retire / revoke と、誤承認後の回収は [承認済み plugin の回収手順 (ops-api 運用文書 §7)](ops-api-2026-10-09.md#7-承認済み-plugin-の回収) に従う。

新 `rsi` を配備したあと、**依存する strategy が無いことを確認したうえで**、
既に配備済みの `rsi_indicator` / `rsi_wilder` を退役させてよい。これは
**人間の判断であり、本手順 (=配備) の完了条件ではない**。

`afx plugin retire <名前>` は live の種類で動作が分かれる。

- `plugins/<名前>` が **symlink** (bless / approve で配備したもの): `afx plugin disable`
  と同じ状態機械で live の symlink を外す。版ディレクトリ (`.versions/`) と承認は残る。
- `plugins/<名前>` が **普通のディレクトリ** (legacy plain live): `plugins/_retired/`
  配下へ退避する。

どちらも **依存を検査する**。外すと解決できなくなる strategy / plugin があれば
`dependents_blocked` で拒否し、依存を表示する。`--force` を付けると、その strategy を
止めたうえで続行できる。`retire` / `disable` / `rollback` / `revoke` は共通して、
端末では実行前に予告 (cascade する strategy など) を表示して `y/N` を確認する。
非対話の実行では `--yes` が必要で、`--dry-run` は予告だけを表示して何も変更しない。
予告を見たあと実行までの間に live や依存の状態が変わった場合は、何も変更せず
`state_changed` で拒否する (もう一度実行して予告を確認する)。

**依存する strategy が無いことは、予告の表示で確認すること。** 外した indicator を
pin していた strategy は止まる (`--force` 時) か、拒否される。現状の依存は
`afx plugin versions <名前>` の「依存 strategy」節でも確認できる。

**example 側の `docs/examples/plugins/rsi_indicator` は残す** — example 戦略
`rsi_pullback` が依存しており、改善ループの `_examples` スナップショットと
`tests/plugin/test_loader.py` / `tests/loops/test_improve_e2e.py` が参照している
(設計書 R7)。
