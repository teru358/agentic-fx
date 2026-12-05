# [switch-ops-hardening] 設計書 v1.10

束: plugin 承認・切替回廊の**収束の穴と、人間から見える状態の穴**を塞ぐ。
起票済み 3 件 — `[retry-switched-approves-without-deploy]` / `[cli-bless-unresolved-journal]`
(+ 対話シェルに pending 一覧が無い) を対象とする。新しい配備経路も新しい自動化も作らない。

前提束: プラン 10 (`docs/superpowers/specs/archive/2026-08-16-phase2-10-improve-loop-design.md` §5.1 / §5.1-1 / §5.3)
が switch journal の状態機械と収束規則を定義済み。**本束はその規則に実装を合わせる**のが主眼であり、
規則そのものを新しくはしない。調査記録は `tmp/design-switch-ops/survey.md`、設計案 v0.1 は
`tmp/design-switch-ops/design.md` (2026-09-19 ユーザー承認済)。

配備済み plugin の disable / rollback / retire / revoke の normative な状態機械は、[plugin deploy ops 設計書 v1.1](2026-10-16-plugin-deploy-ops-design.md) を正本とする。本書はその詳細を複製しない。特に同書 IV-13 / IV-14 は、本書の不変条件を増やさず、同書 IV-18（全体 lock 順序）および IV-20（接続分離）と併せて参照する。

## 0. 位置づけとユーザー裁定 (2026-09-19、設計 v0.1 承認済)

| # | 論点 | 裁定 |
|---|---|---|
| R1 | `switched` journal の retry (件 1) | **案 C**: `approve_candidate` の 0d は live の実際の指す先を見て分類し、`not_switched` なら**巻き戻して停止行を閉じ、同じ呼び出しで手順を頭から流す**。`foreign` は**触らず** activity ERROR + approval は `pending` のまま |
| R2 | 判定の一本化 | 分類 (live ∈ `switched` / `not_switched` / `foreign`) は**1 つの関数**に寄せ、起動時 reconcile と 0d が共用する。**処置は actor で分かれてよい** (reconcile は無人なので pending 留置、retry は人間の明示操作なので配備まで完了させる) |
| R3 | 対話シェルの一覧 (件 3) | `approval list` を新設。pending approval の一覧に加え、**未終端 journal の節を同じ出力の末尾に出す** (0 件なら節ごと非表示) |
| R4 | `force_revert_op_id` | **人間向けの入口は足さない** (非スコープ)。R1 で人間の収束操作は `approval retry` と `reject` に閉じる |
| R5 | reconcile の lock (Q4) | **巻き戻しの枝だけ**を plugin flock の下に入れる。`live == new_target` の枝は `retry_approval` が内部で `_plugin_locks` を取るので**包まない** (flock は非再入 — 包むと自己デッドロック)。**v1.1 (設計レビュー r1 Critical 1) で強化**: lock を取るだけでは足りず、**lock 取得後に journal 行と live を読み直して分類をやり直す**ことまでを要件とする (§3.3) |
| R6 | 退役 (件 4) | `[retire-symlink-deployed-plugin]` は plugin deploy ops spec へ統合した。本書では詳細状態機械を複製しない |
| R7 | 件 4 の既定 (依存 strategy がある場合) | 別束の設計時に再度伺う (現時点の推奨は「拒否 + `--force`」) |
| R8 | CLI / シェルの例外 (件 2) | `_plugin_bless` / `_plugin_materialize` を `_plugin_retire` の作法 (rc=1 + `エラー: ` + 次の 1 手) に揃える。`UnresolvedJournalError` の文言が `op_id` / `approval_id` を含むことは維持する |
| R9 | シェルの `approve <id>` の結果報告 (段 0 の設計判断 1) | **`approve_candidate` が返す `ApprovalOutcome` を文言に写す**。lock 解放後に DB を読み直す方式は廃止。文言生成は `approval retry` と共用する (`_retry_outcome_text` → `_approval_outcome_text` に改名・一般化)。**採用根拠**: §3.5 が retry について排したのと同じ欠陥クラスで、小さく、別束にするとレビュー材料を 2 回作ることになる (2026-09-20 ユーザー裁定)。→ §3.6 / AC-17a〜d |
| R10 | 巻き戻しの `conn.commit()` の位置 (段 0 の設計判断 2、S0-55) | **lock の内側**で完了させることを設計書に明文化する。**採用根拠**: lock を放した瞬間に他プロセスが未 commit の旧行を非終端として読む窓を防ぐ。**本体コードの変更は不要** (現実装の 5 箇所すべてが内側 — §3.3.2 の全数表)。**別コネクションから読む pin を足して S0-54 / S0-55 / S0-75 を殺す** (2026-09-20 ユーザー裁定)。→ §3.3.2 手順 4 / IV-6 / AC-9d |
| R11 | 再開時に `switch_required` が食い違う (2 周目 `/code-review` #1、probe で再現) | **案 3**: `approve_candidate` が自分の未完 journal (`switched` 未到達 = `preparing` / `versioned` / `recorded`) を再開するとき、**その回に再計算した `switch_required` が journal に保存された値と食い違ったら、その行を巻き戻して閉じ、新しい `op_id` で頭から流し直す** (0d-2c と同形)。activity に**専用イベントを 1 本**残す。**`_finalize_decision` の phase ガード (T2) は緩めない** — 緩めると本束以前の fail open (第三者が置いた symlink の中身を無検証で approved にする) に戻る。**採用根拠は §3.2「#### 再開の前提が崩れていたら…」** (2026-09-20 ユーザー裁定)。→ §3.2 / AC-16c-1〜6 |
| R12 | `afx plugin retire` の案内 (同 `/code-review` #5) | **同じ原因には同じ案内を出す**。`_plugin_retire` の `UnresolvedJournalError` にも bless (§3.4) と同じ「次の一手」(`approval list` → `approval retry`) を添える。→ §3.4 / AC-18 |
| R13 | 再開の前提の**判定述語を強める** (codex sol 設計レビュー r5 #2 = 指揮者の問い 4 への回答) | **3 つ組 `(switch_required, old_kind, old_target)` が保存値と一致するか**で判定する。1 つでも違えば巻き戻して新 `op_id`。**根拠**: journal の `old_target` は監査情報ではなく **`_revert_one` が実際に書き戻す補償データ**で、古いまま使うと**第三者の変更を上書きして戻す**。実装差は比較式 1 つ。codex は「強い述語で新たに壊れる正常系は見当たらない」と判定。**v1.7 の ticket 候補 `[resume-stale-old-target-not-detected]` は起票せず本束で閉じる** (2026-09-20 ユーザー裁定)。→ §3.2 / AC-16c-1〜7 |
| R14 | **版 dir の hash 再照合を常に通す** (同 r5 #3 = 指揮者の問い 6 への回答) | **切替の要否にかかわらず、`approved` にする前に `new_target` の版 dir の中身を候補の `(content_hash, artifact_hash)` と照合する**。不一致なら承認を成立させず `pending` 留置。**根拠**: T11 は現行 HEAD では `ValueError` で**到達不能**だった「第三者が live を新版に向けた → 無検証 approved」を**到達可能にする** (codex r5 #3 — T11 前は fail closed、T11 後は fail open)。照合は安く、「第三者が置いた中身を無検証で approved にしない」は本束の主旨そのもの。**ticket `[switch-not-required-skips-hash-verify]` を本束で閉じる** (2026-09-20 ユーザー裁定)。**v1.8b 訂正**: 「無検証で approved」は過大 — `history_git.record_version` が switch_required に関係なく毎回版 dir の実ファイルを独立に再照合しており (§3.7.1)、R14 が実際に塞ぐのは `record_version` の照合後〜`_finalize_decision` 前の TOCTOU の窓。多層防御として T13 の実装は変えない。→ §3.7 / IV-7 / AC-19a〜d |

**番号の付け方について (v1.8 注)**: 指揮者の依頼文では本 2 件を「R12 / R13」と呼んでいるが、
**v1.7 で R12 は既に `retire` の案内に割り当て済み**で、振り直すと §3.4 / AC-18 の参照が壊れる。
そこで**本書では R13 / R14 とする** (内容は依頼文の R12 / R13 と同一)。
[[spec-plan-with-changelog]] の「ID は振り直さない」規律に従った。

---

## 1. スコープと非スコープ

**スコープ**
- `switch.py`: `switched` 行の live 分類器の新設、`reconcile_switch_journals` の載せ替え (挙動不変)、
  `approve_candidate` 0d の R1 化、reconcile の巻き戻し枝の flock 化 (R5)。
- `backtest/cli.py`: `_plugin_bless` / `_plugin_materialize` の例外処理を揃える。
  **v1.7 で `_plugin_retire` を追加** — 既存の `except (UnresolvedJournalError, ValueError, OSError)` を
  **2 節に割り、`UnresolvedJournalError` にだけ「次の 1 手」を添える** (R12、§3.4)。
  **捕まえる例外の集合は 1 つも変わらない** (節を割るだけ) ので、新しい握りつぶしは生じない。
- `switch.py`: **再開の前提 (`switch_required`) が崩れていたら巻き戻して新しい `op_id` で流し直す**
  (R11 + **R13**、§3.2)。`_close_own_unfinished_journal_if_any` を再利用し、**新しい `return` 地点も
  新しい `_revert_one` 呼び出し元も増やさない**。
- `switch.py`: **版 dir の hash 再照合を切替の要否にかかわらず通す** (R14、§3.7)。
  **`_advance_to_decided` の戻り値が `bool` になり、`approve_candidate` に `return` 地点が 1 つ増える**
  (既存の `still_pending(reverify_failed)` に合流するので文言表は不変。§3.5 の `return` 地点表に追記済)。
  **`_revert_one` の呼び出し元は 5 箇所のまま** (閉じるのは helper 経由)。
- `switch.py`: 2 段 phase ガード (r1 Important 2 / r2 Important 1 の実測から追加採用、§3.2) と、lock 内 outcome の戻り値 (r2 Important 4、§3.5)。
- `commands.py`: `approval list` 新設、`approval retry` の結果報告を **lock 内 outcome から写す**、
  **`approve <id>` (kind=plugin) の結果報告も同じ outcome から写す** (v1.6、§3.6)、`_HELP` 更新。
- **既存テスト 4 本**の書き換え (§7.1、v1.5 で 3 → 4。**v1.6 の (A) は本数を増やさない** —
  `tests/test_commands.py::test_approve_plugin_kind_reports_actual_outcome_not_always_approved` が
  無改変で緑になる文言形を選んだ、§3.6)、runbook (`docs/operations/indicator-initial-set-deploy-2026-09-19.md`) の改訂。

**非スコープ (明示)**
- **`[retire-symlink-deployed-plugin]`** (件 4)。`retire_plugin` は 1 行も変えない。
  実環境の `rsi_indicator` / `rsi_wilder` は引き続き新 `rsi` と併存させる。
- **`force_revert_op_id` の CLI / シェル入口** (R4)。`reconcile_switch_journals` の引数としては残すが、
  人間が直接叩ける場所は作らない。**理由**: phase を無視して無条件に巻き戻す割込用の道具であり、
  人間に握らせると「終端済みの行を後から revert する」誤用を招く。R1 と R3 が入れば
  「id が見えない」「retry が効かない」という本来の困りごとは消える。
- **journal の phase 語彙・DDL の変更**。本束は既存の 6 phase の中で閉じる。
- **切替の順序 (journal-first) の変更**。`_advance_to_decided` が `phase='switched'` を commit してから
  `switch_live` を呼ぶ順序 (`switch.py:1336-1338`) は設計書 §5.1 の要求どおりで**正しい**。変えない。
- **承認の自動化**。approved にする契機は従来どおり人間の `approve` / `bless` / `approval retry` のみ。

---

## 2. 動作目線の設計 (誰が何をどう扱うか)

### 2.1 配備者 (人間、CLI)
`uv run afx plugin bless <名前> --from _human` を打つ。ゲート通過後の I/O 失敗 (版作成・git 記録・symlink 切替)
では、これまでどおり rc=1 で止まる。**変わるのは、同じ名前をもう一度 bless したとき**:
Python の traceback ではなく
`エラー: plugin '<名前>' に未終端の切替ジャーナルが残っています (op_id=3, approval_id=12)。…`
という 1 行 + rc=1 が返る。`materialize` も同じ作法に揃う。

### 2.2 配備者 (人間、対話シェル)
`afx>` で `approval list` と打つと、**pending の承認申請が id 付きで並ぶ**。
未終端の切替ジャーナルがあれば、同じ出力の末尾に `op_id` / `name` / `phase` / `approval_id` が出る。
これで「retry すべき id」を知るために**わざとエラーを起こす必要がなくなる**。

`approval retry <id>` を打つと、**打った結果が何だったかが返る**:
配備まで完了したのか、巻き戻して再実行したのか、第三者に触られていて人間待ちなのか、
候補が壊れていて pending に留まったのか。今までは常に「再試行しました」だった。

### 2.3 サービスの起動時 reconcile
役割は変わらない — 無人で走るので、**配備を前に進めるのは live が既に新 target を指している行だけ**。
それ以外は安全な既知状態へ戻して `pending` のまま人間に委ねる。
変わるのは (a) live の分類を 2.4 と**同じ関数**で行うこと、(b) 巻き戻しのときに plugin flock を取ること。

### 2.4 人間が `approval retry` を打ったときの切替 (本束の中心)
retry は「人間が今ここにいて、この承認を成立させたい」と言っている操作なので、
**停止した行を安全に畳んでから、同じ呼び出しで手順を頭から流し直す**。
畳む先は reconcile と同じ「切替前の既知状態」であり、**途中の半端な状態から先へ進むことはしない**。
第三者が live を触っていた場合だけは、何が正しいか機械には決められないので**何もせずに人間待ちにする**。

---

## 3. 件ごとの設計

### 3.1 `switched` 行の live 分類器 (共通部品)

**入力**: 非終端 journal 行 (`op_id` / `name` / `old_kind` / `old_target` / `new_target` / `switch_required`) と `plugins_root`。
**出力**: `switched` / `not_switched` / `foreign` の 3 値。**副作用なし** (読み取りのみ — これは不変条件 IV-5)。
**可視性**: `switch.py` のモジュール公開関数とする (`reconcile_switch_journals` と `approve_candidate` が共用する)。
**v1.2 (r2 Important 4) で `commands.py` からの import 要件は削除した** — シェルは lock の外で分類し直すのではなく、
`approve_candidate` が **lock の内側で確定した outcome** を受け取って文言に写すだけにする (§3.5)。

**比較方法は既存 reconcile を正とする** (`switch.py:84-85` 逐語):

```python
live = plugins_root / row["name"]
live_target = live.readlink().as_posix() if live.is_symlink() else None
```

- **`readlink` の生文字列**で比較する。`resolve()` は**使わない**。
  理由: journal の `new_target` / `old_target` は `.versions/<name>/<hash>` という
  **`plugins_root` 相対の文字列**として書かれ (`switch.py:1700` / `:2062`)、`switch_live` はそれをそのまま
  symlink の中身にする (`_atomic_symlink_swap`、`:167-179`)。`resolve()` を使うと
  (i) **dangling symlink** (版 dir が消えている) で比較が壊れ、(ii) `plugins_root` 自体が symlink 経由の
  パスだと別名に化ける。**0d 側を既存 reconcile の比較に揃える** (逆をしない)。
- 正規化 (`Path.as_posix()` 以外の normalize) は**しない**。書いた側と読む側が同じ規約なので不要であり、
  「見かけ上一致するが実体が違う」を作らないため。

**判定表** (`old_kind` は DDL 上 `absent` / `symlink` の 2 値のみ — `db.py:169` の CHECK 制約。
`plain` は journal 行を作らない = `legacy_plain_present` で pending 留置される `switch.py:1702-1716` ので
この表に現れない):

| `old_kind` | live の状態 | `live_target` | 分類 | 意味 |
|---|---|---|---|---|
| `symlink` | `new_target` を指す symlink (dangling 可) | `== new_target` | **`switched`** | 切替は完了している |
| `symlink` | `old_target` を指す symlink | `== old_target` | **`not_switched`** | 切替前のまま |
| `symlink` | 別の先を指す symlink | 上記以外 | **`foreign`** | 第三者が触った |
| `symlink` | symlink でない (plain dir / 通常ファイル / 不在) | `None` | **`foreign`** | 第三者が触った (fail closed) |
| `absent` | symlink が無い (不在) | `None` | **`not_switched`** | まだ作られていない |
| `absent` | symlink でないものが在る (plain dir / 通常ファイル) | `None` | **`not_switched`** | 下記の注を参照 |
| `absent` | `new_target` を指す symlink | `== new_target` | **`switched`** | 切替は完了している |
| `absent` | `old_target` (通常 `None`) を指す symlink | `== old_target` | **`not_switched`** | disjunct 1 側 |
| `absent` | 別の先を指す symlink | 上記以外 | **`foreign`** | 第三者が触った |

- `old_kind='absent'` の `not_switched` は **2 つの disjunct**を持つ。実コード (`switch.py:88-89` 逐語) は
  `live_target == old_norm or (row["old_kind"] == "absent" and live_target is None)` であり、
  **disjunct 2 は `old_target` の値に一切条件を付けない**。通常の呼び出し元は `old_target=None` を渡すので
  disjunct 1 だけで足りるが、DB 層は `old_kind` と `old_target` を独立に受けるため
  **`old_target` が非 `None` の `absent` 行でも live 不在なら `not_switched`** になる。
  `test_switch_journal.py:238 test_switched_recovery_absent_old_kind_with_no_live_reverts` は
  まさにこの形 (`old_target="bogus-stale-old-target"` / live 不在 / symlink 無し) を作って
  **disjunct 2** を pin している。**分類器はこの条件を逐語で保つ** (「`old_target is None` かつ」を足すと
  この既存テストが red になる)。
- **`absent` かつ live が symlink でない実体 (plain dir / 通常ファイル)** は `live_target = None` なので
  disjunct 2 により `not_switched`。このとき `_revert_one` は **FS 上 no-op** —
  `old_kind='absent'` の枝は `if live.is_symlink(): live.unlink()` しか行わない (`switch.py:186-188`) ため、
  **人間が置いた plain ディレクトリを消さない**。0d-2c で新規経路へ落ちた後は
  `old_kind` が `plain` と判定され (`switch.py:1693-1698`)、`legacy_plain_present` で pending 留置になる
  (`:1537-1550`)。つまり **fail closed で、既存の legacy plain 回廊 (`retire` → `approval retry`) に合流する**。
- **`switch_required=0` の行はこの分類器の対象外**。`advance_switch_journal` が
  `switch_required=0` の行の `switched` 化を `ValueError` で禁じている (`switch.py:150-153`) ので、
  そもそも `phase='switched'` に到達しない。分類器は**呼び出し側が `phase == 'switched'` かつ
  `switch_required=1` を確認してから呼ぶ**契約にし、それ以外で呼ばれたら `ValueError` (fail closed)。
- **dangling symlink** (live は `new_target` を指すが版 dir が無い) は `switched` に分類される。
  その後の処置 (`_reverify_switched_journal`) が版の欠損を検出して候補から再作成するか、
  できなければ `reverted` で閉じる — **既存の B3 是正の経路がそのまま効く**
  (`test_switch_paths.py:807 test_switched_journal_reverify_fails_closed_when_version_and_candidate_missing`)。

### 3.2 `approve_candidate` 0d の新しい手順 (R1 = 案 C)

**現行** (`switch.py:1589-1601`): `phase == 'switched'` なら `_reverify_switched_journal` → `_finalize_decision`。
**live を一度も読まない**ため、切替が失敗した行を「approved だが未配備」で終端させる (probe 実測、§6 AC-1)。

**新しい手順** (すべて `_plugin_locks(plugins_root, dep_names)` の内側 = `switch.py:1516`):

| 段 | 分類 | 何をするか | journal | approval | FS | commit |
|---|---|---|---|---|---|---|
| 0d-1 | — | 分類器を呼ぶ (`phase=='switched'` かつ `switch_required=1` のとき) | 不変 | 不変 | 不変 | なし |
| 0d-2a | `switched` | 現行どおり `_reverify_switched_journal` → `_finalize_decision` | → `decided` | → `approved` | 不変 (再検証で版を再作成することはある) | `_finalize_decision` の 1 tx |
| 0d-2b | `foreign` | activity に **`switch_retry_unrecognized_live_target`** (`name=<name> op_id=<M>`) を書いて **return** (触らない) | 非終端のまま | `pending` のまま | **不変** | なし |
| 0d-2c | `not_switched` | `_revert_one` で live を旧状態へ戻し停止行を閉じる → **`op_id = None` かつ `rolled_back_op_id = <畳んだ op_id>`** (§3.5) → そのまま新規経路へ落ちる | → `reverted` (+ 後段で新しい行) | `pending` のまま (後段で決まる) | live が旧状態へ | `_revert_one` 直後に commit |

**0d-2c の必須事項 (probe で確認、v1.1 で根拠を訂正)**: 0d は `op_id = existing_journal["op_id"]` を
保持したまま下流へ進み (`switch.py:1568`)、新規経路は **`if op_id is None:` のときだけ
`begin_switch_journal` を呼ぶ** (`switch.py:1721-1726`)。したがって 0d-2c では
**`op_id = None` への再設定が必須**である。

**v1.0 の根拠は誤りだった** (r1 Important 2)。v1.0 は「戻さないと `advance_switch_journal` の
単調性チェックで `ValueError`」と書いたが、**実際には例外にならない**。
`tmp/design-switch-ops/probe/test_probe_r1.py::test_P1_advance_on_reverted_row_does_not_raise` の実測:

```
[after revert] phase= reverted
[P1] outcome = no exception
[P1] journal rows = [(1, 'decided')]      ← 終端の監査記録が decided に書き換わった
[P1] approval status = approved
[P1] live is_symlink = True
```

理由 (実コード): `_advance_to_decided` は先頭で現在 phase を読み (`switch.py:1309`)、
`reverted` は `_PHASE_ORDER` の**末尾** (index 5) なので `versioned` / `recorded` / `switched` への
advance はすべて `if current_idx < ...` の guard でスキップされる (`:1323-1336`)。
`switch_live` は guard の外なので**実行され**、最後の `_finalize_decision` は単調性 API を通さず
`journal_store.set_phase(..., phase="decided")` を直接書く (`:1281`)。

**正しい必須理由**: `op_id = None` は、**巻き戻した停止行を `reverted` のまま監査記録として残し、
新しい操作を新しい journal 行に載せる**ために必要。落とすと (a) 「いつ何が巻き戻されたか」の記録が
`decided` に上書きされて消え、(b) journal 行が 1 本に潰れて §3.2 の「試行履歴が読める」性質と
AC-7 の非終端 1 本の数え方が崩れる。**ガードを入れる前は配備自体は成功してしまう**ので、
正実装側の観測は「行の数と phase」で取る (§6 AC-6 の主契約)。
**下記の 2 段ガードを入れた後は、この変異は FS より前に `ValueError` で止まる** — 変異側の終点は
そちらを正とする (r2 Important 1、§6 AC-6 の後半)。

**あわせて採用する防御 (`_finalize_decision` の phase ガード)**: 上の実測は
「`_finalize_decision` が終端行 (`reverted`) を `decided` に上書きできる」という、本束の欠陥とは独立の
穴も示している。`journal_store.set_phase` の呼び出し元は全数で 3 箇所
(`switch.py:154` = `advance_switch_journal` (単調性チェック付き) / `:192` = `_revert_one` (`reverted` 固定) /
`:1281` = `_finalize_decision` (`decided` 固定)) であり、**単調性 API を迂回しているのは `:1281` だけ**。
そこで `_finalize_decision` に「行を読み直し、期待 phase でなければ `ValueError` で fail closed」という
ガードを入れる。**期待 phase は `switch_required` で決まる** — 逐語で:

```
期待 = "switched" if row["switch_required"] else "recorded"
```

**`phase in ("switched", "recorded")` と書いてはいけない** — `switch_required=1` の行が `recorded` のまま
(= 切替をしていないのに) 決定できてしまい、IV-3 を破る fail open になる。
`switch_required=0` の行が `recorded` で終わるのは `_advance_to_decided` の `switched` 昇格が
`if switch_required:` の内側にある (`switch.py:1334-1357`) ためで、これが唯一の正規の例外。

- **なぜ `journal_store.set_phase` 側に置かないか**: `set_phase` は `_revert_one` が
  「まだ非終端の行を `reverted` にする」ためにも使う汎用 setter で、ここに終端書込一律禁止を入れると
  store 層に状態機械の知識が漏れ、`_revert_one` の冪等性 (同じ行に 2 度呼んでも安全) も壊しかねない。
  **迂回している 1 箇所に、必要十分な条件だけを置く**方が変異に強い。
- **既存経路への影響**: `_finalize_decision` に到達する正規の経路は `_advance_to_decided` の末尾
  (switch_required=1 なら `switched`、0 なら `recorded`) と 0d-2a (`switched`) の 2 つだけなので、
  ガードは正規の呼び出しを 1 つも塞がない (§6 AC-16a / AC-16b で観測)。
  **`switch_required=0` / `recorded` の経路は実在する** — `switch_required` は
  `not (old_kind == "symlink" and old_target == new_target)` (`switch.py:1719` / `:2063`) なので、
  **live が既に同じ `artifact_hash` の版を指している状態で同じ候補を再 bless / 再 approve すると 0 になる**。
  これは runbook §6.3 (B) 手順 5 (「もう一度 bless して未終端 journal が無いことを確認する」) が
  毎回通る経路で、probe で実測した (`test_probe_r2.py::test_Q3_switch_required_zero_reaches_finalize`):
  `_finalize_decision` 到達時の `(op_id, phase, switch_required)` = `[(1, 'switched', 1), (2, 'recorded', 0)]`。
  → **ガードを「常に `phase == 'switched'`」と誤実装すると、2 回目の bless が `ValueError` で壊れる**
  (§6 AC-16b)。

#### ガードを置く位置 — 2 段構えにする (r2 Important 1、probe で比較)

r2 の指摘どおり、**ガードを入れた後に `op_id = None` だけを落とした変異の終点は v1.1 の記述と違う**。
`tmp/design-switch-ops/probe/test_probe_r2.py` の実測:

| 置き場所 | 変異 (`op_id` リセット欠落) を通したときの終点 |
|---|---|
| **(a) `_finalize_decision` の中** (v1.1 の案) | `ValueError`。journal は `reverted` の 1 行、approval は `pending`、**しかし `switch_live` は先に走っており live は `new_target` を指したまま**。しかも行が終端なので **次回起動の reconcile はこの行を拾わない** (`list_non_terminal` に載らない) — 実測で reconcile 後も `live is_symlink=True` / `approval=pending` のまま |
| **(b) `_advance_to_decided` の入口** | `ValueError`。journal は `reverted`、approval は `pending`、**live は不在のまま (FS 効果ゼロ)** |

**(b) の方が fail closed** — FS を 1 バイトも動かさずに止まるので、(a) が残す
「pending なのに live だけ新 target へ進み、誰も収束させない」状態を作らない。
((a) の状態は `approved_plugins` が承認済み hash を要求するため**ロードはされない**が、
どの自動経路も直さない不整合が残る点で (b) に劣る。)

→ **両方入れる (2 段構え)**:
1. **`_advance_to_decided` の入口**: 渡された `op_id` の行を読み、**終端 (`decided` / `reverted`) または不在なら
   即 `ValueError`** (FS より前)。これが主たる防御。
2. **`_finalize_decision` の中**: 上記の `switch_required` 依存の期待 phase チェック。
   **0d-2a は `_advance_to_decided` を通らず直接 `_finalize_decision` を呼ぶ** (`switch.py:1589-1598`) ので、
   1 だけでは 0d-2a 経路が無防備になる。2 は多層防御であると同時に、この経路の唯一の防御でもある。

**`_close_own_unfinished_journal_if_any` との一本化**: 同 helper (`switch.py:1632-1649`) は
「preparing/versioned/recorded の自分の未完ジャーナルを閉じる」もので、コメントに
**「switched はここに来ない — 上の 0d 分岐で先に処理・return 済み」**と書いてある。
0d-2c の導入でこの前提が**古くなる**ので、「停止行を `_revert_one` で閉じて `op_id` を `None` に戻す」処理を
**この helper に寄せて 1 本化**し、コメントを新しい事実 (switched の `not_switched` も通る) に書き換える。
`_revert_one` は非 `switched` 行に対して FS 副作用を持たない (`switch.py:182-195`) ので、
1 本化しても既存経路の意味は変わらない。

**巻き戻し自体が失敗したときの終点**: `_revert_one` の `_atomic_symlink_swap` が `OSError` を投げた場合、
例外は `approve_candidate` の外へ抜ける (握りつぶさない)。
そのとき journal 行は**非終端のまま**、approval は `pending` のまま、live は不定 (ただし `_atomic_symlink_swap` は
temp → rename の 1 手なので「live が消えた瞬間」は作らない)。
→ **次回起動の reconcile が同じ行を同じ分類器で再評価する**。fail closed。

#### 再開の前提が崩れていたら巻き戻して新しい `op_id` で流し直す (v1.7、R11 = 2 周目 `/code-review` #1)

**出所**: 2 周目 `/code-review high` の指摘 #1。**probe で再現済み** —
`tmp/review-20260920-soh/r2/cr1-probe.md` (経路の file:line と実測出力)、
probe 本体 `tmp/review-20260920-soh/r2/cr1-probe/test_probe_cr1.py` (`4 passed`)。

##### 何が起きるか (動作目線)

配備の途中でプロセスが落ち、journal が `preparing` / `versioned` / `recorded` のどれかで止まる。
その後、**第三者 (または人間) が live を手で動かす**。人間が `approval retry <id>` (または `approve <id>`) を打つ。

- 0d は「自分の未完行だ」と判断して **`op_id` を再利用する** (`switch.py:1567-1568`)。
  `phase == 'switched'` の分岐 (`:1569-1610`) には入らないので、**分類も巻き戻しも起きない**。
- 下流は live の現況から `old_kind` / `old_target` を読み直し (`:1692-1700`)、
  **`switch_required` を再計算する** (`:1719`)。
- しかし journal 行の `switch_required` は**作成時の値のまま**で、更新する API は store 層に存在しない
  (`store/plugin_switch_journal.py` は `insert` / `set_phase` / `set_temp_path` / `get` /
  `get_open_by_name` / `list_non_terminal` のみ)。
- 結果、**切替の要否を決める値・実際に切替をする判断・`_finalize_decision` の期待 phase の 3 者が
  別々の値を見る**。

| 変種 | 保存値 | 再計算値 | 起きること (probe 実測) |
|---|---|---|---|
| **(a)** | `switch_required=1` | `False` (第三者が live をちょうど `new_target` へ向けた) | `_advance_to_decided` が切替ブロックを丸ごとスキップし phase は `recorded` のまま → `_finalize_decision` が保存値から期待 `switched` を導き **`ValueError`**。`preparing` / `versioned` / `recorded` の 3 通りとも、以後**何回 retry しても同じ例外**。再起動時 reconcile は非 `switched` 行を飛ばし (`:271-277`)、`process_expired_approvals` は未完 journal があるとスキップするので、**無人の抜け道が 1 つも無い** |
| **(c)** | `switch_required=0` | `True` (第三者が live を消した / 別の先へ向けた) | `advance_switch_journal` の `switch_required=0` ガード (`:150-153`) が先に落とす。**FS は触られない** (fail closed) が、やはり永久に詰まる。**本束以前からの既存欠陥** |

どちらも症状は「この approval が詰まる」ではなく **「この plugin 名が丸ごと凍る」** —
非終端行が残るので、別 approval の `approve_candidate` (`:1611-1631`) も `bless_candidate` (`:1985-1991`) も
`UnresolvedJournalError` で拒否される。抜け道は **`reject` ただ 1 つ**で、しかも `_revert_one` は
非 `switched` 行に FS 副作用を持たないため、**却下したのに live は第三者の状態のまま残る**。
人間に見えるのは内部用語の 1 行 (`op_id=1: _finalize_decision expects phase='switched' but found 'recorded'`)
と `_HELP` 全文だけで、**activity には痕跡が 1 行も残らない**。

##### 採った形 = 案 3 (検討して退けた案も記す)

| 案 | 動作 | 採否と理由 |
|---|---|---|
| 案 1 | `_advance_to_decided` が**その回の `switch_required`** を `_finalize_decision` へ渡し、期待 phase をそれで決める | **不採用**。(i) **(c) を閉じない** — (c) は `advance_switch_journal` の `:150` ガードで先に落ちるので、別途 `switch_required` の書き換えが要る。(ii) `switch_required=False` 枝は `_version_dir_hashes_ok` を通らない (`:1334` の `if switch_required:` の内側にしかない) ため、**第三者が置いた symlink の指す版を無検証で approved にする** = 本束以前の fail open に戻る。塞ぐには hash 再照合の追加が必須で、差分は最小でなくなる。(iii) journal 行の `old_kind` / `old_target` は作成時のまま残るので、行が「この操作が何をしたか」を語らなくなる |
| 案 2 | 再開時に保存 `switch_required` を再計算値で UPDATE する | **不採用**。`_revert_one` は `old_kind` / `old_target` で巻き戻す (`:182-195`)。`switch_required` だけ書き換えると、後の巻き戻しが **resume 時点ではなく作成時点の `old_target`** へ戻す。整合させるには 4 列全部を書き換える = **行の同一性を作り直す**ことになり、案 3 と同義でありながら監査記録を上書きで失う。store 層に新しい UPDATE API も要る |
| **案 3 (採用)** | 再計算値と保存値が食い違ったら、**停止行を巻き戻して閉じ、`op_id = None` にして新しい行で頭から流す** | **採用**。(1) **既存の 0d-2c (T3) と完全に同形** — 「再開できない停止行は巻き戻して新しい行で頭から流す」という判定軸 (「保存された前提が今も成り立つか」) の別条件を同じ処理へ合流させるだけで、**新しい概念を 1 つも持ち込まない**。(2) **(a) と (c) を 1 つの是正で両方閉じる**。(3) journal 行を書き換えないので `_revert_one` が使う `old_kind` / `old_target` が常に「その行が実際に出発した状態」を指す。(4) **IV-3 を構造的に守る** — 切替の要否・実際の切替・finalize の期待値が**同じ行の同じ値**に一本化される (今の欠陥は「3 者が別の値を見ている」こと自体)。(5) **監査行が 2 本残る** (停止行 `reverted` + 新行 `decided`) — §3.2 が `op_id = None` を必須にした理由と完全に整合 |

**`_finalize_decision` の phase ガード (T2) は緩めない。** 緩めれば (a) は通るが、
それは**本束以前の fail open** (第三者が置いた symlink を無検証で approved に戻す) そのものである
(§8.5 / `cr1-probe.md` §4 に旧コードの読解を記録)。

##### 判定を置く位置 — 0d の全分岐を数えて決めた

食い違いの判定には `old_kind` / `old_target` が要るので、**live の形を lock 内で読む `:1692-1700` より後**
にしか置けない。そこで **`approve_candidate` の `return` 地点を全数**列挙し、
**「食い違った未完行を抱えたまま return する経路」が残らないか**を確かめた。

| # | 分岐 / `return` 地点 | 自分の未完行 (`op_id`) を持っているか | 現行で行を閉じるか | v1.7 の扱い |
|---|---|---|---|---|
| 1 | `:1518-1522` `status != "pending"` → `already_decided` | **持たない** (0d より前。`op_id` は未設定) | — | **不変**。0d に到達しないので食い違いは生じない。なお「決着済みなのに非終端行が残る」状態は本束以前からの残余で、`reject` / `retry` の経路でしか解けない (§5 の残余に記録) |
| 2 | `:1526-1540` `_is_superseded` → `invalidated` | 同上 | — | **不変** (同上) |
| 3 | 0d: `existing_journal is None` | 持たない | — | **不変** (素の新規経路) |
| 4 | 0d: 別 `approval_id` の未完行 → `UnresolvedJournalError` | 他人の行 | — | **不変** (fail closed) |
| 5 | 0d-2b: 自分の `switched` 行 + `foreign` → `foreign_waiting` | 持つ (`switched`) | **閉じない (意図的)** | **不変**。`switched` 行なので `switch_required=1` が保存時も再開時も自明に成立しており、本節の食い違いは起きない。第三者の live は**触らないのが正** |
| 6 | 0d-2a: 自分の `switched` 行 + `switched` → `deployed` / `still_pending(reverify_failed)` | 持つ | `_reverify_switched_journal` が失敗時に閉じる | **不変** |
| 7 | 0d-2c: 自分の `switched` 行 + `not_switched` | 持つ | **閉じて `op_id = None`** | **不変** (v1.7 の判定はこの後段に置くので二重には走らない — `op_id is None` で素通り) |
| 8 | **0d: 自分の非 `switched` 行 (`preparing` / `versioned` / `recorded`)** | **持つ** | **閉じない** | ← **欠陥の入口**。以下 9〜12 で決着する |
| 9 | `:1657` 付近 `CandidateMissingError` → `still_pending` | 持ちうる | **閉じる** (`_close_own_unfinished_journal_if_any`) | **不変** (既に閉じている) |
| 10 | `:1667` 付近 `ValueError` → `still_pending(snapshot_invalid)` | 持ちうる | **閉じる** | **不変** |
| 11 | `:1683-1690` hash 不一致 → `still_pending(hash_mismatch)` | 持ちうる | **閉じる** | **不変** |
| 12 | **`:1702-1717` `old_kind == "plain"` → `legacy_plain_present`** | 持ちうる | **閉じない** ← **第 2 の穴** | **直る (v1.8: 判定を 1 箇所に統合したので、この分岐の手前で自動的に閉じる)**。下記 |
| 13 | `:1719` 以降の本線 (`begin_switch_journal` → `_advance_to_decided` → `deployed*`) | 持ちうる | — | **直す (T11)**。下記 |
| 14 | 例外の送出 (`UnresolvedJournalError` / `RuntimeError` / `OSError` / pin 解決の `ValueError`) | 持ちうる | 閉じない (意図的) | **不変**。§3.5 の送出契約どおり上へ抜け、行は非終端で残る → 次回 reconcile / retry が再評価する (fail closed) |

→ 12 と 13 以外に「食い違った未完行を抱えたまま return する経路」は無い。

##### 判定述語 = 3 つ組の一致 (v1.8 / R13) — **これにより判定は 1 箇所で足りる**

**v1.7 は `switch_required` の一致だけを見ており、判定を 2 箇所 (plain 分岐の手前 = T11-A と
`:1719` の直後 = T11-B) に置く必要があった。v1.8 で述語を 3 つ組に強めた結果、
判定は 1 箇所に畳める。**

```
保存値 = (journal 行の switch_required, old_kind, old_target)
再計算 = (この回の switch_required, old_kind, old_target)
1 つでも違えば「再開の前提が崩れている」
```

- **なぜ強める必要があるか (R13 の根拠)**: `old_target` は監査情報ではなく、
  **`_revert_one` が `_atomic_symlink_swap(..., target=row["old_target"])` で実際に書き戻す補償データ**
  (`switch.py:182-195`)。保存 `(symlink, X)` の行を、live が `Y` (≠ X、≠ `new_target`) になった後に
  再利用すると、**後の巻き戻しが第三者の `Y` ではなく古い `X` を復元する** =
  「第三者の変更を上書きして戻す」。`switch_required` だけの比較ではこの drift を検出できない
  (どちらも `1` のままなので)。
- **`switch_required` の一致は 3 つ組から導かれる** — `switch_required` は
  `not (old_kind == "symlink" and old_target == new_target)` (`:1719`) なので、
  `(old_kind, old_target)` が一致し `new_target` が同じなら自動的に一致する。
  **それでも 3 つ組で比べる** — `new_target` は `artifact_hash` 由来で、
  候補が差し替わっていれば `:1683-1690` の hash 照合が先に落とすので理論上は冗長だが、
  **保存値をそのまま比べる方が「行の前提が今も成り立つか」という意味に忠実**で、
  読む側が導出を追わなくて済む。
- **plain が自然に「不一致」になる**: journal 行の `old_kind` は DDL の CHECK 制約上
  `absent` / `symlink` の 2 値しか取れない (`db.py:169` — plain は行を作らない)。
  したがって **再計算が `plain` なら 3 つ組は必ず不一致**になる。
  → **v1.7 の T11-A (plain 分岐専用の `_close_own_unfinished_journal_if_any()` 呼び出し) は不要**。
  判定を **plain 分岐より前**に置けば、plain のケースは「前提が崩れた」として同じ処理で閉じられ、
  そのあと `legacy_plain_present` が**非終端行ゼロの状態で**返る。
  **結論: T11-A は T11-B に畳んだ** (専用分岐を 1 つ減らした)。

**`old_target` の保存形式と正規化の要否 (現物で確認した)**:

| | 場所 | 形式 |
|---|---|---|
| 書く側 (approve) | `switch.py:1692-1700` | `old_target = os.readlink(live)` の**生文字列** (相対、例 `.versions/sma/<64 hex>`)。symlink でなければ `None` |
| 書く側 (bless) | `:2005-2011` | 同じ式 |
| 保存 | `begin_switch_journal` → `journal_store.insert` | **加工せずそのまま** TEXT 列へ (NULL 可) |
| 使う側 | `_revert_one` (`:182-195`) | `_atomic_symlink_swap(..., target=row["old_target"])` で**そのまま symlink の中身**にする |
| 再計算側 (本判定) | 同じ `:1692-1700` の式 | **同一の式**なので like-for-like |

→ **正規化は不要**、かつ**してはいけない**。比較の両辺は**同じ `os.readlink` の生文字列**であり、
`resolve()` や `Path.as_posix()` を挟むと (i) dangling symlink で壊れ、
(ii) `./` の綴りを畳んで「見かけ上一致するが実体が違う」を作る (§3.1 と AC-5 が同じ結論)。
`None` は Python の `None` として往復する (`sqlite3` の NULL ↔ `None`) ので、
`None == None` / `None != ".versions/..."` が期待どおり効く。
**`classify_live` が使う `live.readlink().as_posix()` とは式が違う**が、
あちらは `new_target` / `old_target` との比較用で本判定とは別経路であり、揃える必要はない
(揃えると AC-5 の変異 killer が壊れる)。

##### 判定を置く位置 (v1.8: 1 箇所)

**live の形を読んだ直後 (`:1700` の直後)、`old_kind == "plain"` 分岐 (`:1702`) より前**。
**v1.8a 訂正 (codex sol r6 D、指揮者の事前 grep と codex の現物照合が独立に一致)**:
`new_target` は現物 (T11 着手前の HEAD) の時点で**既に** `old_kind == "plain"` 分岐 (`:1702`)
の直前 (`:1700`) にあり、**繰り上げは不要**。繰り上げが要るのは
**`switch_required`** (`:1719`、plain 分岐の**後ろ**にある) の**1 行だけ**。

```
live = plugins_root / name
... old_kind / old_target を読む (:1692-1698)
new_target = f".versions/{name}/{artifact_hash}"                       # :1700、既存のまま (繰り上げ不要)
switch_required = not (old_kind == "symlink" and old_target == new_target)  # :1719 から繰り上げ

if op_id is not None and (
        bool(existing_journal["switch_required"]),
        existing_journal["old_kind"],
        existing_journal["old_target"]) != (switch_required, old_kind, old_target):
    activity に switch_resume_precondition_changed を 1 行
    closed = _close_own_unfinished_journal_if_any()   # 巻き戻して commit
    if closed is not None:
        rolled_back_op_id = closed
        op_id = None

if old_kind == "plain":            # 以降は現行のまま
    ...
if op_id is None:
    op_id = begin_switch_journal(...)
```

- **activity は helper 呼び出しの直前に書く** — ログが因果の順に読める
  (`switch_resume_precondition_changed` → `_revert_one` が書く `switch_reverted`)。
  イベント名は**新規** (`grep -rn "resume_precondition" src/ tests/` は空)。
  フィールドは (**v1.8b で実フィールドに訂正**、`switch.py:1731-1738`)
  `name=<name> op_id=<M> phase=<p> stored=(<sw>,<old_kind>,<old_target>) now=(<sw>,<old_kind>,<old_target>) stored_switch_required=<0|1> recomputed=<0|1>`。
- `closed is None` は**到達不能** (helper が `None` を返すのは `op_id is None` か行が `switched` の
  ときだけで、判定の地点ではどちらも成立しない)。万一そうなっても `op_id` を保持したまま下流へ進み、
  **§3.2 の 2 段ガードが FS より前に `ValueError` で止める** ので fail closed。新しい分岐は足さない。

##### `_close_own_unfinished_journal_if_any` を再利用する (1 本化)

同 helper (`switch.py:1632-1649`) は既に「自分の未完行を `_revert_one` で閉じて commit する」処理そのもの
であり、**非 `switched` 行に対して FS 副作用を持たない** (`:182-195`) ことも本節の要件と一致する。
そこで **新しい巻き戻し関数は作らず、helper の戻り値だけを `None` → `int | None`
(閉じた `op_id`、閉じなければ `None`) に変える**。呼び出し元 9〜11 は戻り値を使わないので**不変**。

**この形を採る具体的な payoff**:
- **`approve_candidate` に新しい `return` 地点が 1 つも増えない** → §3.5 の `return` 地点表と
  **AC-14d (網羅性) はそのまま成立する**。
- **`_revert_one` の呼び出し元が増えない** → §3.3.2 の「全 5 箇所が lock 内 commit」の全数表が
  **そのまま真であり続ける** (IV-6 / AC-9d を作り直さなくてよい)。
- 巻き戻しは `_plugin_locks` (`:1516`) の内側で起き、helper が `conn.commit()` まで済ませるので
  **IV-6 (commit も lock 内) を自動的に満たす**。
- **AC-14d の但し書きを 1 文だけ改める** — 「`_close_own_unfinished_journal_if_any` は `-> None` の
  手続きなので bare `return` を持ってよい」は v1.7 で `-> int | None` になるため、
  「**入れ子関数なので `_walk_own_body` の走査対象外**」という本来の理由に書き直す (AC-14d 参照)。

##### 巻き戻した後の outcome — 既存の `deployed_after_rollback` に乗せる

**新しい outcome も新しい `reason` も作らない。** T11 の判定は 0d-2c と同じく
`rolled_back_op_id` を立てて `op_id = None` にするだけなので、末尾の組み立て (`:1737-1742`) が
自動的に `deployed_after_rollback` を返す。**`commands.py` の `_approval_outcome_text` は 1 行も変わらず、
§3.5 の文言表・§3.6.3 の `approve` 表・AC-14a / AC-17a も変わらない。**

**文言が事実と合うかを確認した** (変種 (a) は「切替をしていないのに `配備まで完了しました`」に見えるため):

| 文言の断片 | (a) での事実 | 判定 |
|---|---|---|
| `中断していた切替 (op_id=<M>) を巻き戻してから` | 停止行 `M` を `reverted` で閉じた。**FS の巻き戻しは no-op** (非 `switched` 行) | **可**。「切替」は journal 上の操作を指しており、symlink を動かしたとは言っていない |
| `再実行し` | 新しい `op_id` で版作成 → git 記録 → decide を頭から流した | **可** |
| `配備まで完了しました (plugins/<name> → <target>)` | live は `<target>` (= `new_target`) を指しており、approval は `approved` | **可**。**IV-3 の定義そのもの** (「approved になる瞬間に live が `new_target` を指している」)。切替を**行った**とは言っていない |

→ 新 outcome を足すより**既存の 1 語に合流させる方が、文言表・`_approval_outcome_text`・
AC-14a / AC-17a への影響が 0 で済む**。**採用**。

##### 起動時 reconcile は触らない (推奨)

reconcile は非 `switched` 行を飛ばす (`:271-277`)。したがって案 3 は
**`approve` / `retry` / (人間の) 契機でしか解けず、人間が retry を打つまで plugin 名は凍ったまま**になる。
**これを許容する。**

- **触らない理由**: (i) reconcile は**無人**の経路であり、非 `switched` 行は「別プロセスの
  `approve_candidate` / `bless_candidate` が今まさに進めている途中」でもありうる (FS 効果がまだ無いので
  reconcile が飛ばすのは設計どおり)。ここに自動巻き戻しを足すと、**進行中の操作を横から畳む**新しい競合を作る。
  (ii) 巻き戻しても approval は `pending` のままなので、**人間の操作は結局必要**であり、
  自動化の利得は「名前の凍結が早く解ける」だけ。(iii) IV-4 (承認の自動化禁止) 自体は破らないが、
  **無人経路に新しい FS 書込契機を足すのは本束の非スコープ** (「新しい自動化は作らない」)。
- **代わりに運用で閉じる**: v1.7 の後は **`approval retry` が (a) (c) のどちらも 1 回で解く**ので、
  凍結の解除手順は既存の「`approval list` → `approval retry <id>`」で足りる。
  **runbook にこの 1 行を足す** (§7.2)。`afx plugin bless` / `afx plugin retire` の
  `UnresolvedJournalError` にも同じ案内が出る (§3.4、R12)。

##### `bless_candidate` には波及しない (実コードで確認した)

`bless_candidate` は **未完 journal があれば無条件に `UnresolvedJournalError` を投げる**
(`switch.py:1985-1991`) — **再開経路を持たない**。`begin_switch_journal` (`:2066-2071`) は毎回
新しい行を、その場で読んだ `old_kind` / `old_target` (`:2005-2011`) から計算した
`switch_required` (`:2063`) で作るので、**保存値と再計算値が食い違う余地が構造的に無い**。
→ **`bless_candidate` は 1 行も変えない。** 共通関数化もしない (共有すべき処理が無い)。
bless から見える影響は「凍った名前が retry で解けるようになる」ことだけである。

##### v1.7 で「既知の残余」としていた 2 件は、v1.8 で**どちらも本束で閉じる**

| v1.7 の残余 | v1.8 の処置 |
|---|---|
| 1. **`switch_required=0` の枝は版 dir の hash 再照合を通らない** (`_version_dir_hashes_ok` が `_advance_to_decided` の `if switch_required:` の内側にしかない `:1334-1358`)。変種 (a) の再実行は `switch_required=False` で `approved` に至るので、**第三者が live に向けた版の中身が検証されない** | **R14 で閉じる (§3.7)**。ticket `[switch-not-required-skips-hash-verify]` は**起票しない**。v1.7 は「(a) に限らず既存の穴に戻るだけ」と評価したが、**codex r5 #3 がこの評価の不正確さを指摘した** — **現行 HEAD (T11 前) は変種 (a) を `ValueError` で完全に遮断している (到達不能)** のに対し、**T11 は同じ変種を到達可能な `approved` 経路に変える**。比較対象を「本束以前」ではなく「現行 HEAD」に取れば、T11 単独は fail open の**再導入**である。よって T11 と同時に閉じる (2026-09-20 ユーザー裁定) |
| 2. **`(old_kind, old_target)` が動いたのに `switch_required` が動かない drift を検出しない** | **R13 で閉じる** (判定述語を 3 つ組に強めた、上記)。ticket `[resume-stale-old-target-not-detected]` は**起票しない** |

**本束を通しても残る残余は §5 に一覧する** (reject の巻き戻しが live を分類しない / 決着済み approval に
非終端行が残る場合の凍結 / bless が照合不成立のとき自分の行を閉じない — §3.7)。

#### クラッシュ点の全数表 (0d-2c を通る 1 回の retry)

`S1` = `_revert_one` の FS 操作、`S2` = 停止行 `reverted` の commit、`S3` = 新 journal 行 (`preparing`) の commit、
`S4` = 版作成 + `versioned`、`S5` = git 記録 + `recorded`、`S6` = `switched` commit → `switch_live` →
切替後再照合、`S7` = `_finalize_decision` (approved + decided を 1 tx)。

| 落ちた位置 | 残る状態 | 次の起動時 reconcile が見るもの | 次の `approval retry` が見るもの |
|---|---|---|---|
| S1 の前 | 停止行 `switched` / live 旧 / pending | 分類 `not_switched` → 巻き戻し → `reverted`、pending 留置 | 0d-2c から同じ処理をやり直す (冪等) |
| S1 と S2 の間 (FS は戻ったが phase 未 commit) | 行は `switched` のまま / live 旧 | 同上 (`not_switched`)。`_revert_one` は既に旧状態の live に対して**同じ target を書き直す no-op** | 同上 |
| S2 の後・S3 の前 | 停止行 `reverted` (終端) / live 旧 / pending / **非終端行なし** | 非終端行が無いので何もしない | `get_open_by_name` が `None` → **素の新規 approve 経路**で完遂 |
| S3 の後 (`preparing`) | 新行 `preparing` / live 旧 | `phase != 'switched'` → **skip** (`switch.py:271-277`) | 0d の自分の行 → 頭から再実行 (`create_version_dir` / `record_version` は冪等) |
| S4 の後 (`versioned`) | 新行 `versioned` / 版あり / live 旧 | skip | 同上 (到達済み phase をスキップして続行 `switch.py:1323-1332`) |
| S5 の後 (`recorded`) | 新行 `recorded` / 版 + git / live 旧 | skip | 同上 |
| S6 の `switch_live` 前後 (切替失敗) | 新行 `switched` / live 旧 | 分類 `not_switched` → 巻き戻し → `reverted`、pending 留置 | **再び 0d-2c** (巻き戻し → 新行 → …)。行は retry 1 回につき 1 本増えるが、**非終端行は常に高々 1 本** (部分 UNIQUE index を破らない) |
| S6 の再照合で不一致 | 新行 `switched` / live **新** / pending | 分類 `switched` → `_unresolved_after_switch` を経て `retry_approval` → 0d-2a。**候補から版を再作成できれば完遂** (`switch.py:1393-1481`、`test_switch_paths.py:770` が pin)、候補も無ければ `reverted` (`:807` が pin) | 0d-2a (現行どおり、同上) |
| S7 の tx の中 | tx は atomic (`BEGIN IMMEDIATE` + rollback、`switch.py:1276-1285`) — approved と decided は**同時に成立するか両方成立しないか** | 分類 `switched` → 完遂 | 0d-2a → `_finalize_decision` |
| S7 の後 | `decided` / `approved` / live 新 | 終端なので対象外 | approval が pending でないので早期 return (no-op) |

**T11 の判定を通る 1 回の retry も同じ表に載る**。判定は `S1` より後・`S3` より前の
**`R`** (= 停止行の巻き戻し + `reverted` の commit、FS 副作用なし) という 1 段が増えるだけで、
新しい行が作られた後は **`S3`〜`S7` が字句どおり同じ**である。

| 落ちた位置 (T11 の巻き戻し) | 残る状態 | 次の起動時 reconcile が見るもの | 次の `approval retry` が見るもの |
|---|---|---|---|
| `R` の前 (判定はしたが巻き戻す前) | 停止行 `preparing`/`versioned`/`recorded` / live は第三者の状態 / pending | `phase != 'switched'` → **skip** | 同じ判定をやり直す (**冪等** — 再計算値は同じなので再び食い違い、巻き戻しから流す) |
| `R` の後・`S3` の前 | 停止行 `reverted` (終端) / **非終端行なし** / pending | 非終端行が無いので何もしない | `get_open_by_name` が `None` → **素の新規 approve 経路**で完遂 (S2 の後と同じ行) |
| `S3` 以降 | 上表の `S3`〜`S7` と同一 | 同上 | 同上 |

**不変条件**: どのクラッシュ点から再開しても、**approved になるのは live が `new_target` を指しているときだけ**
(IV-3)。これが本束が直す欠陥そのものである。

#### 二重実行 (排他) — 実コードで確認した事実

| 組み合わせ | 排他するもの | 根拠 |
|---|---|---|
| 起動時 reconcile ↔ 同一プロセスの対話シェル `approval retry` | **時間的に重ならない** | `reconcile_switch_journals` の呼び出し元は `service.py:802` の 1 箇所のみ (grep 全数)。これは `build_app` の中で、scheduler / watchdog スレッドの起動 (`service.py:1389-1390`) とシェル起動 (`:1407-1408`) より**前**に完了する |
| 対話シェル `approval retry` ↔ scheduler スレッドの期限切れ処理 | **plugin flock** | `process_expired_approvals` は行ごとに `plugins/.locks/<name>.lock` を `flock(LOCK_EX)` してから未終端 journal の有無を確認する (`switch.py:1920-1944`)。0d は `_plugin_locks` (`:1516`) で同じパスを取る |
| 対話シェル ↔ scheduler スレッド (DB) | **別コネクション** | シェルは `conn_shell`、scheduler は `conn_core` (`service.py:705` / `:1049-1055`)。`_finalize_decision` は `BEGIN IMMEDIATE` で書込を直列化する |
| サービス起動時 reconcile ↔ **別プロセスの CLI** (`afx plugin bless` 等) | **現状は何も無い ← 本束で塞ぐ (R5)** | サービスは `acquire_instance_lock(root/"data")` を取る (`service.py:681`) が、**CLI はこの lock を取らない** (`backtest/cli.py` / `entry.py` に `instance_lock` の参照なし)。CLI 側の `bless` / `approve` は `_plugin_locks` を取るのに、**reconcile のループは plugin flock を一切取らない** (`switch.py:167-232`) |

→ 実際に危険なのは最後の 1 行だけ。**サービス再起動中に人間が `afx plugin bless` を叩く**と、
reconcile の `_revert_one` と CLI の切替が同じ live symlink を無ロックで奪い合える。R5 で塞ぐ。

### 3.3 R5: reconcile の巻き戻しの lock と **stale row の再検証** (r1 Critical 1 / Important 1)

#### 3.3.1 なぜ「lock を取る」だけでは足りないか (probe で確認済み)

現行 reconcile は `list_non_terminal` で読んだ行と、その時点の live を lock の**外**で読んで分類する。
ここに lock を足しただけだと、**lock 待ちの間に別プロセスの `approval retry` が同じ行を畳んで
配備まで完了していても、reconcile は手元の古い行 (stale row) で巻き戻してしまう**。

`tmp/design-switch-ops/probe/test_probe_r1.py::test_P2_stale_row_revert_after_competitor_completed`
の実測 (2026-09-19):

```
[P2 classify]        live is_symlink=False → 分類 = not_switched
[P2 competitor done] live is_symlink=True target=.versions/sma/2633ad28...
[P2 competitor done] approval=approved   rows=[(1,'reverted'), (2,'decided')]
[P2 stale revert]    live exists=False is_symlink=False        ← 配備が消える
[P2 stale revert]    approval=approved   rows=[(1,'reverted'), (2,'decided')]
```

**approved のまま live が消える = 不変条件 IV-3 の破れ**。本束が直そうとしている欠陥と同じ形を
自分で作ってしまうので、r1 Critical 1 を採用する。

#### 3.3.2 再検証プロトコル (live を書き換える全経路に適用)

live を書き換える操作は、**すべて次の順で行う**:

1. `with _plugin_lock(plugins_root, row["name"]):` を取る。
2. **lock の内側で `journal_store.get(conn, op_id)` により行を取り直す。**
   行が消えている / `phase` が `decided` / `reverted` (終端) / 読み直した `phase` が
   lock 前と違う → **何もせず次の行へ**
   (比較の基準となる「lock 前の `phase`」は `list_non_terminal` が返した行の値。
   `force_revert_op_id` 分岐もこの手順 2 だけは同じ規律で行う) (activity に `switch_reconcile_skipped_stale_row`
   を `name=<name> op_id=<M> phase_before=<p1> phase_now=<p2>` の形で 1 行。
   **この event 名は新規** — `grep -rn "skipped_stale" src/ tests/` は空で、既存の activity 語彙と衝突しない)。
3. **lock の内側で live を読み直し、分類をやり直す** (§3.1 の分類器)。
   lock 前の分類と違う → 同じく**何もせず次の行へ** (同じ activity 文言、`class_before` / `class_now` を添える)。
4. 2 と 3 が両方とも一致したときだけ `_revert_one` (または該当の FS/DB 更新) を実行する。
   **`conn.commit()` も同じ lock の内側で完了させる** (v1.6、2026-09-20 裁定)。
   **理由**: `_revert_one` は `set_phase(..., commit=False)` で終わる (B-2 の層規律) ので、
   commit は呼び出し元の責務である。commit を lock の外へ出すと、
   **lock を放した瞬間から commit までの間、他プロセスが同じ lock を取って journal を読み、
   既に巻き戻した「はずの」行を非終端のまま見る窓**ができる。**lock の意味は「FS と journal の
   一貫した更新を、他者から中途半端な形で観測されずに完了させること」であり、
   commit まで含めて初めて成立する。**

   **実害の正直な見積り (v1.6、過大に言わない)**: SQLite は WAL + 単一ライタなので、
   この窓に入った別プロセスが古い `switched` 行を読んで `set_phase` を試みても、
   こちらの書込 tx が commit するまで `busy_timeout` で待たされ、待った先の UPDATE は冪等である。
   したがって**実害は IV-3 の破れ (approved なのに未配備) ではなく、
   「stale read に基づく二重の `_revert_one` / `switch_reverted` 監査行の重複」と
   最大 `busy_timeout` 分の停止**であり、**AC-9b-iii と同じ階級**である。
   加えて**クラッシュ耐性**: 巻き戻しと次の書込の間で落ちたときに巻き戻しが失われない
   (次回 reconcile が再評価するので収束はするが、**監査記録としての `reverted` 行が残らない**)。
   この 2 点をもって「lock 内で commit まで完了させる」を要件とする。

**この「読み直して一致を確認する」までが R5 の要件**であり、lock は前提条件にすぎない。

**この規律が既に成立していることの全数確認 (v1.6、`grep -n "_revert_one(" src/agentic_fx/plugin/switch.py`
の全 5 箇所)**: 本体コードの変更は**不要**である。

| # | `_revert_one` の呼び出し元 | 直後の `conn.commit()` | 保持している lock | lock の内側か |
|---|---|---|---|---|
| 1 | `_revert_under_lock` (`switch.py:231-232`) | あり | `_plugin_lock(plugins_root, row["name"])` (`:211`) | **内側** |
| 2 | `_reverify_switched_journal` (`:1471-1472`) | あり | 0d の `_plugin_locks` (`:1516`) | **内側** |
| 3 | `approve_candidate` 0d-2c (`:1606-1608`) | あり | 同上 | **内側** |
| 4 | `_close_own_unfinished_journal_if_any` (`:1647-1649`) | あり | 同上 | **内側** |
| 5 | `reject_candidate` (`:1874-1875`) | あり | `_plugin_lock(plugins_root, name)` (`:1866`) | **内側** |

→ **v1.6 が足すのは pin (テスト) だけで、`switch.py` は 1 行も変えない** (AC-9d)。

#### 3.3.3 適用箇所 — reconcile 内で live を書き換えるのは **3 箇所** (全数確認)

`grep -n "_revert_one(" src/agentic_fx/plugin/switch.py` の結果 (reconcile 内):

| # | 箇所 | 現行行 | 分類 | 扱い |
|---|---|---|---|---|
| 1 | `force_revert_op_id` 分岐の `_revert_one` | `switch.py:268` | (分類を経ない割込) | **lock + 行の再取得を適用** (r1 Important 1)。**分類の一致確認は求めない** — force revert は「phase に依らず巻き戻す」割込操作という既存の意味論 (`:263-267` のコメント、表 2) を保つため。行が既に終端なら skip。**帰結 (v1.5、着手前検証 probe D-a/D-b で実測)**: 行が非終端のままなら、第三者が張り替えた live (`foreign`) も巻き戻し対象になる (`old_kind=absent` なら unlink、`symlink` なら `old_target` で上書き)。旧実装から不変の挙動で、R4 により人間向けの到達経路は無い。入口を足す束ではこの帰結を再検討すること |
| 2 | `switched` かつ pin 破れ → `_revert_one` | `switch.py:295-297` | `switched` | lock + 行の再取得 + **分類の再確認** |
| 3 | `not_switched` → `_revert_one` | `switch.py:318-319` | `not_switched` | lock + 行の再取得 + **分類の再確認** |

v1.0 は 1 を数え落としていた (「2 箇所」)。`force_revert_op_id` は R4 により人間向け入口を作らないだけで
**引数としては残り、既存テスト `tests/plugin/test_switch_journal.py:321-350` が switched live の除去・復元を
通している**ので、無 lock のまま残すと IV-6 が偽になる。公開シグネチャと既存テストは変えない。

#### 3.3.4 包まない枝とその理由

- **`switched` かつ pin 健全 → `retry_approval`** (`:314-316`): `retry_approval` → `approve_candidate` は
  **`_plugin_locks` を自分で取る**。外側で同じ lock を持っていると**自己デッドロックする** —
  `flock(2)` のロックは open file description に紐づき、同じパスを 2 回 `open()` すれば別 ofd になるため
  自プロセスのロックで待たされる (`_plugin_locks` docstring の probe 実測 `switch.py:912-936`、
  `test_plugin_lock_is_not_reentrant_within_one_process` が pin)。
  `_unresolved_after_switch` の docstring (`:352-362`) も同じ理由を明記している。**この規律を守る。**
  **stale row 問題は生じない** — `approve_candidate` が lock を取った後に自分で
  `get_open_by_name` と live を読み直すため (§3.3.5)。reconcile は「この行を retry に委譲する」という
  判断だけを lock の外で行い、**FS/DB は 1 バイトも触らない**。
- **`foreign`** (`:320-327`): FS を触らないので lock 不要。activity を書くだけ。
- **`phase != 'switched'`** (`:271-277`): skip。FS 効果が無い。

#### 3.3.5 0d (人間の retry) 側は既に同じ規律か — 実コードで確認した

| 読むもの | 場所 | lock との関係 |
|---|---|---|
| `dep_names` の材料 (候補 `config.yaml`) | `switch.py:1504-1514` | **lock の外** (lock 集合を決めるために先に読む必要がある)。この値は lock 対象の決定にのみ使い、FS 更新の判断には使わない。`bless_candidate` は同じ問題に対し lock 取得後の再読比較 (`candidate_changed`、`:1977-1980`) を持つ |
| approval 行 (`status` / `payload`) | `:1517-1523` | **lock の内側で読み直している** (lock 前にも読むが、内側の読み直しを正として使う) |
| 未完 journal (`get_open_by_name`) | `:1564` | **lock の内側** |
| live の形 (`old_kind` / `old_target`) | `:1692-1699` | **lock の内側** |

→ **0d は既に「lock の内側で読んだ値だけで FS を触る」規律を満たしている。** 本束で追加する分類器の呼び出しも
0d-1 として lock の内側に置く (§3.2 の表)。**0d 側の是正は不要**で、直すのは reconcile 側のみ。

#### 3.3.6 lock の取り方と順序

巻き戻しは **その name 1 本だけ**を取る (`_plugin_lock`、依存 indicator は含めない)。
理由: 巻き戻しが触るのは `plugins/<name>` の 1 エントリだけで、依存名の inventory を読まない。
`_plugin_locks` の `sorted(set(...))` 規約は**複数名を取る場合の順序固定**のためのもので、1 名なら順序問題は起きない。
`_unresolved_after_switch` が内部で依存名込みの `_plugin_locks` を取るが、
それは**この巻き戻しより前に閉じている** (with を抜けてから返る) ので入れ子にならない。

**自己デッドロックしないことの根拠 (全数)**: 新しく lock を取る 3 箇所の内側から呼ばれるのは
`journal_store.get` / `_revert_one` / `journal_store.set_phase` / `activity.write` と §3.1 の分類器だけで、
**いずれも `_plugin_lock` を取らない** (`switch.py:68-91`、分類器は読み取りのみ)。
`retry_approval` / `approve_candidate` / `_unresolved_after_switch` はどれも lock の**外**に置く。

### 3.4 件 2: CLI の例外の扱い

`_plugin_retire` (`cli.py:621-632`) の形を正とする:
`except (plugin_switch.UnresolvedJournalError, ValueError, OSError) as e: print(f"エラー: {e}", file=sys.stderr); return 1`

| 関数 | 現行 | 変更後 |
|---|---|---|
| `_plugin_bless` (`cli.py:600`) | `except (ValueError, SandboxError)` | **`UnresolvedJournalError` を追加** |
| `_plugin_materialize` (`cli.py:611`) | `except (FileExistsError, FileNotFoundError, OSError)` | **`ValueError` を追加** (`materialize_plugin` は live symlink が `plugins_root` の外を指すとき `ValueError` を投げる `switch.py:1766-1768`。現状は外側の包括 catch `cli.py:781-784` に落ち、メッセージ形式だけが不揃い) |
| `_plugin_retire` (`cli.py:628`) | `except (UnresolvedJournalError, ValueError, OSError)` の **1 節で `エラー: {e}` だけ** | **v1.7 (R12)**: `UnresolvedJournalError` を**先行する別の節に割り**、bless と**同じ「次の 1 手」**を添える。`(ValueError, OSError)` の節は現行のまま残す。**捕まえる例外の集合も rc も変わらない** (節を割るだけ = 新しい握りつぶしを作らない) |
| `_plugin_submit` / `_plugin_lock` | — | **変更なし** (全数確認済、同型の穴なし。`submit_candidate` は journal を見ないので `UnresolvedJournalError` を投げない) |

**文言** (bless):
```
エラー: plugin 'sma' に未終端の切替ジャーナルが残っています (op_id=3, approval_id=12)。
  先に収束させてください: サービスの対話シェルで `approval list` → `approval retry 12`
```
`UnresolvedJournalError` の元メッセージが `op_id=` と `approval_id=` を含むこと (`switch.py:1987-1991`) は
**維持する** — runbook と既存テストがこの 2 語に依存している。

**文言** (retire、v1.7 / R12 — bless と**同じ 2 行目**を使う):
```
エラー: plugin 'sma' has an unresolved switch journal (op_id=3) — resolve it first (reconcile or approval retry)
  収束手順: サービスの対話シェルで `approval list` → `approval retry <approval_id>`
```
**`retire_plugin` が投げるメッセージには `approval_id=` が含まれない** (`switch.py:1795-1798` —
`op_id=` のみ。`approve_candidate` / `bless_candidate` の文言とはここが違う)。
**だからこそ案内の第一手が `approval list` であることに意味がある** — 一覧の未終端 journal の節が
`op_id` / `name` / `phase` / `approval_id` を並べる (§3.5) ので、**この 2 行だけで人間は次に打つ id に辿り着ける**。
`retire_plugin` 側の例外文言は**変えない** (既存テスト `tests/plugin/test_materialize_retire.py:62` が
型だけを pin しており、文言を足す必要は無い)。

### 3.5 件 3: 対話シェル

**`approval list`** — **dispatch の条件** (r1 Important 3 で訂正。v1.0 の
`args == ["list"]` では `approval list 5` が**どの分岐にも当たらず** `_HELP` に落ちるので到達不能だった):

```
cmd == "approval" and args and args[0] == "list" and len(args) <= 2
```

既存の `approval <id>` は `len(args) == 1 and args[0].isdigit()` (`commands.py:170`) なので**衝突しない**
(`list` は `isdigit()` が False。`approval 999` の既存テスト `tests/test_commands.py:780` も不変)。
`approval retry <id>` は `len(args) == 2 and args[0] == "retry"` (`:143`) で、こちらとも衝突しない。

**引数 `<n>` の扱い**:

| 入力 | 挙動 | 根拠 |
|---|---|---|
| `approval list` | 既定 **20** 件 | `log` / `activity` の既定 20 に揃える (`commands.py:71-74`) |
| `approval list 5` | 5 件 | 同上の `[n]` 作法 |
| `approval list 999` | **上限 200 で丸める**。丸めたときは末尾に `(上限 200 件で打ち切り)` を出す | 端末に流し込む量の上限。丸めたことを黙らない |
| `approval list 0` / 負数 | `usage: approval list [n]` を返す (一覧を出さない) | 0 件表示は「承認待ちが無い」と区別がつかないので拒否する方が fail closed |
| `approval list abc` | 同上 `usage:` | `int()` の `ValueError` を `dispatch` の包括 catch に落とさず、その場で使い方を返す |
| `approval list 5 6` (引数過多) | `len(args) <= 2` を外れるので `_HELP` | 既存の未知コマンドと同じ扱い |

**表示の契約**:

| 項目 | 決定 | 根拠 |
|---|---|---|
| 並び順 | `id` 昇順 (= 申請順) | 古い順に片付けるのが運用の自然な順序。`approvals.pending` の既定に合わせる |
| 表示項目 | `id` / `kind` / `name` / `created_at` / (plugin なら) `content_hash` 先頭 8 桁 | **1 行 1 件で id を見つけるための道具**。成績や判断材料は `approval <id>` (詳細) の役目で、二重には持たない |
| 0 件 | `承認待ちはありません` | `activity` の `(なし)` と同じ作法 |
| 未終端 journal の節 | 出力の末尾に `-- 未終端の切替ジャーナル --` として `op_id` / `name` / `phase` / `approval_id`。**0 件なら節ごと出さない** | R3。材料は `journal_store.list_non_terminal(conn)` (reconcile が使っているものと同一) |
| `plugins_root` 未配線 | journal の節だけ省略し、approval の一覧は出す | 既存の fail-soft 作法 (`_dependent_strategies` `commands.py:499-518`) |

**遮断 8 との関係**: `approval list` は **holdout / in_sample の数値を一切出さない** (上表)。
そもそも遮断 8 は「改善 agent のプロンプトに holdout 情報を渡さない」規律であり、
人間向け表示は対象外 (`approval <id>` は既に holdout を人間に出している `commands.py:458-459`、
`cli.py:576-578` の `floor_rule_text(g, audience="human")` のコメント「人間は遮断 8 の対象外」と同じ区分)。
**この文字列が改善 agent に届く経路が無いことの確認 (全数)**: `Commands.dispatch` の戻り値は
`shell.run_shell` が端末へ書くだけで、`approval_requests.reason` のように
`backlog.last_result` → 改善プロンプトへ流れる経路を持たない
(`[[human-reject-reason-leaks-to-improve-prompt]]` の漏洩経路は `reason` 列であり、シェルの出力文字列ではない)。
**新しい文字列を `reason` 列や backlog に書かないこと**を本束の遮断条件とする (§5)。

**`approval retry <id>` の結果報告** (`commands.py:143-163`) — **v1.2 で lock 内 outcome 方式に変更 (r2 Important 4)**:

現行は `retry_approval` の後に**無条件で**「approval #N を再試行しました」と返す。
v1.1 は `approve` ハンドラ (検収 m5、`commands.py:102-110`) に倣って
**戻ってから status / journal / live を読み直す**設計にしていたが、**これは誤報を生む**:
`retry_approval` の `_plugin_locks` は return 時に解放済みなので、読み直しの前に
**別プロセスが同名 plugin の新しい候補を正規に配備して live をさらに進める**ことができる。
その approval は `approved` になった時点では自分の `new_target` を指しており IV-3 を満たしていたのに、
表示側は「⚠ approved ですが live が一致しません」と契約違反扱いしてしまう。
`foreign` 判定も lock 外の複数 read なので同じ穴を持つ。

**方針: lock の内側で確定した outcome を返し、シェルはそれを文言に写すだけにする。**

`approve_candidate` は **lock を抜ける前に** 次の値を確定し、`retry_approval` はそれをそのまま透過する:

| フィールド | 中身 |
|---|---|
| `outcome` | `deployed` / `deployed_after_rollback` / `already_decided` / `foreign_waiting` / `still_pending` / `legacy_plain_present` / `invalidated` のいずれか |
| `op_id` | その呼び出しで最終的に関与した journal 行 (`foreign_waiting` なら触らなかった行、`deployed_after_rollback` なら**新しい方**) |
| `rolled_back_op_id` | 0d-2c **または T11 の判定 (v1.7 / v1.8、§3.2)** で畳んだ**停止行**の `op_id` (それ以外は `None`)。**`deployed_after_rollback` はこの値の有無で決まる** — 契機が 2 つになっても組み立ての 1 箇所は変わらない |
| `name` / `target` | plugin 名と、`deployed*` のとき live が指すことを確認した `new_target` |
| `status` | **lock の内側で確定した approval の status** (r3 I1 で追加、r4 I1 で定義を精密化)。確定の仕方は 2 通りあり、どちらも lock 内: (a) **read** — 非 pending 判定のために `:1517-1519` で読んだ値 (`already_decided`)、(b) **decision 結果** — 同じ lock 内で成功した `apply_decision` に渡したリテラル (`invalidated`)。**(b) は再読しない** — `apply_decision` が例外なく commit された以上その値が DB の状態であり、再読は lock 内でも余計な往復にしかならない。シェルはこれを写すだけで、**lock 外では読み直さない** (この一点が r3 の是正の主旨) |
| `reason` | `still_pending` の理由 (下表の `return` 地点に 1 対 1) |

**`deployed_after_rollback` の作り方 (r2 追記)**: 新規経路 (`switch.py:1602` 以降) は
「直前に巻き戻しがあったか」を知らない。そこで **0d-2c がローカル変数
`rolled_back_op_id = <畳んだ op_id>` を立て、`op_id = None` と対にして下流へ持ち回る**。
outcome を組み立てる最後の 1 箇所がこの変数を読んで `deployed` と `deployed_after_rollback` を分ける。
**v1.7 で同じ変数を立てる契機が 2 つになった** (0d-2c = `switched` 行の `not_switched` /
T11 = 非 `switched` 行の前提崩れ) が、**組み立ても文言も `_approval_outcome_text` も 1 行も変わらない**
(§3.2「巻き戻した後の outcome」で文言が事実と合うことを断片ごとに確認済)。
(別案「`deployed` に一本化して `rolled_back_op_id` の有無だけで表現する」も等価だが、
シェルの文言が 2 種類に分かれる (下表) ので **outcome 名でも区別できる方が写すだけの実装になる**。)

**`return` 地点 → outcome の対応 (`approve_candidate` の全 `return` を列挙)**

| `return` 地点 | 条件 | outcome |
|---|---|---|
| `switch.py:1519-1522` | `status != "pending"` | `already_decided` — `status` の出所 = **read** (`:1517-1519` の `SELECT`) |
| `:1416` | `_is_superseded` (0c) | `invalidated` — `status` の出所 = **decision 結果** (同 lock 内で成功した `apply_decision(..., "invalidated")` のリテラル。再読しない) |
| 0d-2a、`_reverify_switched_journal` が `True` → `_finalize_decision` 後 | 切替済み行の完遂 | `deployed` (`rolled_back_op_id=None`)。`status` = **decision 結果** (`"approved"`) |
| 0d-2a、`_reverify_switched_journal` が `False` | 版も候補も無く `reverted` で閉じた | `still_pending` (`reason=reverify_failed`) |
| 0d-2b (新設) | 分類 `foreign` | `foreign_waiting` |
| `:1657` 付近 `CandidateMissingError` | 候補が無い | `still_pending` (`reason=candidate_missing`) |
| `:1667` 付近 `ValueError` (`check_candidate_snapshot` / `hashes_of`) | 候補の形が不正 | `still_pending` (`reason=snapshot_invalid`) |
| `:1683-1690` | payload と hash が不一致 | `still_pending` (`reason=hash_mismatch`) |
| `:1702-1717` | live が plain dir | `legacy_plain_present` |
| **`_advance_to_decided` が `False` を返す (v1.8、R14)** | `switch_required=0` で版 dir の照合が不成立 (§3.7) | `still_pending` (`reason=reverify_failed`) — 呼び出し元が `_close_own_unfinished_journal_if_any()` で自分の行を閉じてから返す。**既存の `reverify_failed` に合流するので文言表は変わらない** (AC-19a が通す) |
| 末尾 (`_advance_to_decided` 完了後) | 正常完了 | `rolled_back_op_id` が `None` なら `deployed`、非 `None` なら `deployed_after_rollback`。`status` = **decision 結果** (`"approved"`) |
| (上記以外の `still_pending` / `foreign_waiting` / `legacy_plain_present`) | 決定していない | `status` = **read** (`"pending"` — `:1517-1519` の値。決定していないので変わらない) |

**approval 行が存在しない場合は outcome を返さない (r3 I1 の裁定、r4 I3 で捕捉先を訂正)**:
現実装どおり `approve_candidate` が **`ValueError(f"approval {approval_id} not found")` を送出する**
(`switch.py:1499-1500`)。`retry_approval` はそれを透過する。
**捕捉するのは包括 `except Exception` ではなく、先行する `except (ValueError, KeyError)`**
(`commands.py:308-309`) で、**戻り文字列は `エラー: approval N not found` + 改行 + `_HELP` 全文**。
v1.3 は `commands.py:310` と書いていたが誤り (r4 I3)。**retry だけを別扱いにして 1 行契約にはしない** —
現行の表示を変えない方が、他のコマンドとの一貫性が保てる。
**v1.2 にあった「状態を確認できませんでした (approval 行が見つかりません)」の専用文言は削除した** —
outcome 列挙にも `return` 地点にも存在しない文言を表に置いていたのが誤りで、
`approval_not_found` という outcome を新設するより**既存の送出契約に揃える方が変更が小さい**
(`approve` ハンドラ・`reject_candidate` も同じ ID 不存在を例外で扱っており、作法が揃う)。

**例外はこの表の外 — どの `except` に落ちてどう表示されるか (r4 I3、実コードで確認した)**

| 例外 | 送出元 | `Commands.dispatch` のどの `except` | 戻り文字列 |
|---|---|---|---|
| `ValueError("approval N not found")` | `switch.py:1499-1500` | **`except (ValueError, KeyError)`** (`commands.py:308-309`) | `エラー: approval N not found` + **改行 + `_HELP` 全文** |
| `ValueError` (pin 解決失敗) | `:1558` | 同上 | `エラー: <resolver の文言>` + 改行 + `_HELP` |
| `UnresolvedJournalError` | `:1625-1630` | **`except Exception`** (`:310`、`Exception` 直系で `ValueError` ではない) | `エラー: plugin '<name>': an unresolved switch journal (op_id=..., approval_id=...) …` (`_HELP` は付かない) |
| `RuntimeError` (切替後再照合の不一致) | `:1354-1357` | `except Exception` | `エラー: plugin '<name>': live content_hash mismatch after switch …` |
| `OSError` (`switch_live` の失敗) | `:1338` | `except Exception` (`OSError` は `(ValueError, KeyError)` に入らない) | `エラー: <OS の文言>` |

**どれも traceback にはならない** (シェル経路)。CLI 経路の扱いは §3.4 (`_plugin_bless` ほか) が別に定める。
**表示を変えるのは §3.4 の CLI 側だけで、シェル側の既存の捕捉順序・文言形は 1 つも変えない。**

上記のいずれも `approve_candidate` で捕まえて `still_pending` に化けさせ**ない**。
理由: (i) 既存テストが `pytest.raises(RuntimeError, match="content_hash mismatch")` 等で
この送出を pin している、(ii) I/O 障害を「pending 留置」と同じ籠に入れると原因が消える。
**AC-7 (恒久失敗での連打) はこの送出経路で成立する** — DB/FS の終点 (旧行 `reverted` + 新行 `switched`) は同じ。

**戻り値の後方互換 (全数確認、v1.6 で 1 行訂正)**: `approve_candidate` / `retry_approval` は
**設計書 v1.2 で lock 内 outcome 方式に変えるまで** `None` を返していた。
呼び出し元は `commands.py` の approve ハンドラ / retry ハンドラ / reconcile (`switch.py`、`retry_approval` を呼ぶ) /
`retry_approval` 自身 (`approve_candidate` を呼ぶ) と、テスト 30 箇所あまり。
**v1.6 の時点で戻り値を使うのは retry ハンドラと approve ハンドラの 2 箇所**で、
reconcile と `retry_approval` の内部呼び出しは引き続き**戻り値を無視する**
(reconcile は無人経路なので報告先が無く、`retry_approval` は透過するだけ)。
テスト側は**すべて戻り値を使っていない文**なので、値を返すようにしても既存呼び出しは 1 つも壊れない。

**シェルの文言** (`approval #N を再試行しました: ` を共通の接頭辞にする。接頭辞を固定する理由は §7.1 —
既存テストの `assert "再試行" in out` を壊さずに済み、かつ「何を打ったか」が先頭に来るので読みやすい):

| `outcome` | 接頭辞に続く文言 |
|---|---|
| `deployed` | `配備まで完了しました (plugins/<name> → <target>)` |
| `deployed_after_rollback` | `中断していた切替 (op_id=<rolled_back_op_id>) を巻き戻してから再実行し、配備まで完了しました (plugins/<name> → <target>)` |
| `foreign_waiting` | `live が第三者に触られているため自動収束しません (op_id=<op_id>)。plugins/<name> の状態を確認してください` |
| `still_pending` | `approved になりませんでした (reason=<reason>)` |
| `legacy_plain_present` | `plugins/<name> が旧式のディレクトリのままです (先に afx plugin retire が要ります)` |
| `already_decided` / `invalidated` | `この承認は既に決着しています (status=<status>)` |

**`None` / 未知 outcome の fallback は置かない (v1.4 で方針変更、r4 I2)**:
v1.3 は既存 spy との互換のために「`結果を判別できませんでした`」という fallback 行を置いていたが、
これは **本体の `return` 漏れ (outcome を返し忘れた return) を「普通の応答」に化けさせる**。
本束の欠陥そのもの (「表示が実態と食い違う」) を新しい場所で再生産するので**撤回する**。

- シェルは既知 enum 以外を**文言にしない**。`outcome` が `None` / 未知値なら属性参照または
  明示の `raise` で例外になり、**`dispatch` の `except Exception` (`commands.py:310`) が
  `エラー: ...` を返す** (fail loud、接頭辞は付かない)。
- そのため **`tests/test_commands.py:541` の spy は「実物より緩い fake」** であり、
  **実物と同じ形の outcome を返すよう書き換える** ([[test-fixtures-from-real-transcripts]] と同じ規律 —
  手書きの偽形状は緑のまま本番で外れる)。→ **書き換える既存テストは 4 本**になる (§7.1。
  r4 時点では 3 本と数えていたが、実装プランの着手前検証で `tests/plugin/test_reconcile.py::
  test_reconcile_resolution_holds_the_dependency_locks` も red になることが実測された — v1.5)。
- 返し忘れ自体を落とす受入条件を新設した (**AC-14d**)。

**文言 → フィールドの突き合わせ (r3 Important 1、全行を 1 行ずつ確認した)**

| 文言に現れる値 | 出所 | 確認 |
|---|---|---|
| 接頭辞の `#N` (approval id) | **シェルが自分で受け取った引数** (`args[1]`) — outcome に持たせる必要はない | OK |
| `<name>` (`deployed` / `deployed_after_rollback` / `legacy_plain_present`) | `outcome.name` | OK |
| `<target>` (`deployed` / `deployed_after_rollback`) | `outcome.target` (`deployed*` のときだけ非 `None`) | OK |
| `<rolled_back_op_id>` (`deployed_after_rollback`) | `outcome.rolled_back_op_id` | OK |
| `<op_id>` (`foreign_waiting`) | `outcome.op_id` (触らなかった行) | OK |
| `<reason>` (`still_pending`) | `outcome.reason` | OK |
| `<status>` (`already_decided` / `invalidated`) | `outcome.status` | **v1.3 で追加**。v1.2 では出所が無かった (r3 の指摘) |
| (旧) 「approval 行が見つかりません」 | — | **文言ごと削除** (v1.3)。送出契約に統一 (上記) |
| (旧) `結果を判別できませんでした` | — | **文言ごと削除** (v1.4、r4 I2)。`None` / 未知は fail loud |

→ **文言表の全行が outcome のフィールド (と、シェルが自分で持つ approval id) だけで組み立てられることを確認した。
シェルは lock 外で DB も FS も読まない。** 7 種の outcome が 6 行の文言カテゴリに写る
(`already_decided` と `invalidated` は同じ 1 行に併記される)。

**「⚠ approved ですが live が一致しません」は廃止する** — lock 内で確定した事実だけを報告するので、
この文言が指していた「契約違反かもしれない状態」を表示側が判断する必要がなくなる
(IV-3 の検証は実装側の assert と AC の仕事)。

**`approve` ハンドラ (`commands.py:81-121`) も同じ outcome を使う** — **v1.6 で本束の範囲に入れた**
(2026-09-20 ユーザー裁定)。段 0 の変異スイープが「§3.5 が retry について『誤報を生む』として排した
lock 外の読み直しが、隣の `approve` にそのまま残っている」ことを報告したため。
**同じ欠陥クラスであり、文言生成を共用できるので小さく、別束にすると同じレビュー材料を 2 度作ることになる。**
詳細は **§3.6**。

### 3.6 件 3 (続き): 対話シェルの `approve <id>` も lock 内 outcome を写す (v1.6、2026-09-20 裁定)

#### 3.6.1 何が起きているか (動作目線)

`afx>` で `approve 12` と打つ。plugin kind ならシェルは `approve_candidate` を呼ぶ。
**現行は、その戻り値 (lock の内側で確定した `ApprovalOutcome`) を捨てて、lock が解放された後に
`approval_requests` を `SELECT status, reason` で読み直し、その結果から文言を作っている**
(`commands.py:100-110`)。これは §3.5 が `approval retry` について「誤報を生む」として排した方式そのものである:

- `approve_candidate` が `_plugin_locks` を抜けた後、**別プロセスが同じ approval を正規に処理する**ことがある
  (期限切れ sweep、別プロセスの CLI `bless`、もう一人の運用者のシェル)。
  読み直した `status` はその別処理の結果であり、**自分が打った操作の結果ではない**。
- 最も分かりやすい誤報: 自分の approve は候補欠損で `pending` に留まったのに、
  読み直しの直前に別プロセスが候補を置いて承認を完遂すると、シェルは **`approval #12 approved` と表示し、
  さらに activity に `approved #12 via shell` と、自分が下していない決定を書く**。
- 逆向きの誤報も起こる: 自分の approve が `deployed` で完遂したのに、読み直しの直前に別プロセスが
  同じ approval を `invalidated` に落とすと、「approved になりませんでした」と表示される。

**本束が直している欠陥 (表示と現物のずれ) と同じ形**なので、隣に残さない。

#### 3.6.2 決め (retry と同じ規律)

- シェルは `approve_candidate` が返す `ApprovalOutcome` を**文言に写すだけ**にする。
  **lock の外で DB も FS も読み直さない。**
- **文言生成は `approval retry` と共用する。** `commands.py` の `_retry_outcome_text` を
  **`_approval_outcome_text` に改名して一般化する** (中身は 1 行も変えない — 7 outcome → 6 文言、
  未知 / `None` は `ValueError` で fail loud)。docstring の「T5」は「T5 / T9」に改める。
- 接頭辞だけをコマンドごとに分ける (retry = 「再試行しました」、approve = 下表)。
- **表示 id は `args[0]` (文字列) のまま**にする — `retry` は `approval_id` (int) を使っており不揃いだが、
  `approve 007` のような入力で表示が `#007` から `#7` に変わってしまうのを避けるため、本束では揃えない (2026-09-20 裁定)。

#### 3.6.3 `approve <id>` で人間に何が表示されるか (outcome 別、全 7 種)

`<text>` = `_approval_outcome_text(outcome)` の出力 (§3.5 の文言表と**同一文字列**)。

| `outcome` | 戻り文字列 (逐語) | activity `approved` を書くか |
|---|---|---|
| `deployed` | `approval #<id> approved: 配備まで完了しました (plugins/<name> → <target>)` | **書く** |
| `deployed_after_rollback` | `approval #<id> approved: 中断していた切替 (op_id=<rolled_back_op_id>) を巻き戻してから再実行し、配備まで完了しました (plugins/<name> → <target>)` | **書く** |
| `foreign_waiting` | `approval #<id> は今回の操作では承認されませんでした (status=pending): live が第三者に触られているため自動収束しません (op_id=<op_id>)。plugins/<name> の状態を確認してください` | 書かない |
| `still_pending` | `approval #<id> は今回の操作では承認されませんでした (status=pending): approved になりませんでした (reason=<reason>)` | 書かない |
| `legacy_plain_present` | `approval #<id> は今回の操作では承認されませんでした (status=pending): plugins/<name> が旧式のディレクトリのままです (先に afx plugin retire が要ります)` | 書かない |
| `already_decided` | `approval #<id> は今回の操作では承認されませんでした (status=<status>): この承認は既に決着しています (status=<status>)` | 書かない |
| `invalidated` | `approval #<id> は今回の操作では承認されませんでした (status=invalidated): この承認は既に決着しています (status=invalidated)` | 書かない |

- **接頭辞に `(status=...)` を置く理由**: 既存テスト
  `tests/test_commands.py::test_approve_plugin_kind_reports_actual_outcome_not_always_approved` (`:127-157`) が
  **`"pending" in out`** と **`out != f"approval #{id} approved"`** の 2 つを pin している。
  `status` を接頭辞に置くと**この既存テストが 1 行も書き換えずに緑**になり、
  かつ「今この approval はどの状態か」という運用上いちばん知りたい値が先頭に来る。
  接頭辞を「承認されませんでした」とし、`_approval_outcome_text` の文言 (`still_pending` の
  「approved になりませんでした」等) とは異なる語にしたため、**`still_pending` で文言が重複することは無い**。
  `already_decided` / `invalidated` では `(status=...)` が接頭辞と `<text>` に 1 回ずつ現れるが、
  **情報は減っていない** (前段は「今の状態」、後段は「決着済みである」の理由付け) ので許容する。
- **`deployed*` だけが「承認が成立した」である。** `already_decided` で `status == "approved"` の場合
  (= 既に approved 済みの approval をもう一度 approve した) も **`approved:` の形にはしない** —
  この呼び出しは決定を下していないからである。**現行からの意図的な挙動変更** (§3.6.5)。

#### 3.6.4 変わらないもの (全数確認した)

| 経路 | 現行 | v1.6 |
|---|---|---|
| **非 plugin kind の approve** (`approvals.apply_decision` 直行、`commands.py:115-121`) | `approval #<id> approved` + activity | **不変**。`ApprovalOutcome` はここに入らない (`approve_candidate` を通らないため) |
| **存在しない id** (`approve 9999`) | `SELECT kind` が `None` → 非 plugin 枝 → `apply_decision` が `ValueError` → `エラー: approval 9999 は存在しません` + `_HELP` | **不変**。`approve_candidate` の `ValueError("approval N not found")` (`switch.py:1499-1500`) は **`approve` からは到達しない** (kind を読めない行は plugin 枝に入らない)。retry とはここが違う (retry は id だけで `retry_approval` を呼ぶので送出経路がある、§3.5) |
| **未配線** (`plugins_root` / `settings` が `None`) | `plugin approval backend (plugins_root/settings) が未配線です` | **不変** |
| **例外** (`UnresolvedJournalError` / `RuntimeError` / `OSError` / pin 解決失敗の `ValueError`) | §3.5 の「例外 → `except` → 戻り文字列」表と同じ | **不変**。`approve_candidate` で捕まえて outcome に化けさせない |
| **`reject <id>`** | 不変 | 不変 (本束では触らない) |
| `approval retry <id>` の文言 | §3.5 の表 | **不変** (接頭辞も文言も 1 文字も変えない) |

#### 3.6.5 現行から**変わる**もの (意図的、全数)

| # | ケース | 現行 | v1.6 | 判断 |
|---|---|---|---|---|
| 1 | 二重 approve (plugin kind、既に `approved`) | `approval #<id> approved` を返し、**activity に 2 本目の `approved` を書く** | `approval #<id> は今回の操作では承認されませんでした (status=approved): この承認は既に決着しています (status=approved)` / activity は書かない | **是正**。決定を下していない呼び出しが決定の記録を残すのは誤り。既存テストの pin は無い (`test_approve_already_decided` は非 plugin kind) |
| 2 | 失敗時の `reason=` の出所 | `approval_requests.reason` 列 (DB を読み直した値) | `still_pending` のときだけ `outcome.reason` (`candidate_missing` / `snapshot_invalid` / `hash_mismatch` / `reverify_failed`) | **是正**。旧表示の `reason` は **pending の行では常に `-`** で、実質「既に rejected / expired されていた場合の他人の理由」しか出していなかった。人間の却下理由の読み出し導線は `approval <id>` の詳細表示 (`_approval_detail` が `reason=` を出す、`commands.py`) が正であり、こちらは write-only にならない |
| 3 | 別プロセスの決定を自分の結果として報告する (§3.6.1) | 起こる | **起こらない** | 本束の主旨 |

#### 3.6.6 遮断・不変条件との関係

- **IV-4 (承認の自動化禁止) は不変** — 本節は表示と activity の話であり、承認の契機を増やさない。
- **遮断 8 は不変** — 新しい文字列を `approval_requests.reason` / `improvement_backlog.last_result` に書かない。
  `Commands.dispatch` の戻り値は端末に出るだけで改善プロンプトへ流れる経路を持たない (§3.5 の全数確認と同じ)。
- **IV-3 の検証は実装側の assert と AC の仕事** — 表示側は lock 内で確定した事実だけを写す (§3.5 と同じ)。

### 3.7 版 dir の hash 再照合を**切替の要否にかかわらず**通す (v1.8、R14)

**出所**: codex sol 設計レビュー r5 #3 (= 指揮者の問い 6 への回答)。ユーザー裁定 2026-09-20。

#### 3.7.1 何が起きているか (現物で確認した)

`_advance_to_decided` (`switch.py:1288-1360`) の流れ:

| 段 | 行 | `switch_required=1` | `switch_required=0` |
|---|---|---|---|
| 版作成 | `:1317-1322` | `create_version_dir` (候補の 3 ファイルから) | **同じく呼ぶ** |
| `versioned` | `:1323-1325` | advance | **同じ** |
| git 記録 → `recorded` | `:1327-1332` | advance | **同じ** |
| `switched` → `switch_live` → **再照合** | `:1334-1358` | `_version_dir_hashes_ok` で照合、**不一致なら `RuntimeError`** | **ブロックごとスキップ = 照合しない** |
| `_finalize_decision` | `:1359` | 到達 | 到達 |

**穴の機構は `create_version_dir` の冪等性にある** (`version_store.py:78-86` 逐語):

```python
final_dir = name_dir / artifact_hash
if final_dir.is_dir():
    return final_dir        # ← 既に在れば中身を作り直さない
```

→ **`switch_required=0` の枝では、版 dir は「この回に作ったもの」ではなく
「既に在ったもの」である**。第三者がその中身を in-place 編集していても、
`create_version_dir` は上書きせず、照合も走らないので、**中身が候補と違うまま `approved` になる**。

**v1.8b 訂正 (T13 実装時の実測、`tmp/wt/soh` HEAD `cd792f5` で確認)**:
上の表と「照合も走らないので中身が候補と違うまま approved になる」は**過大**だった。
実際には `history_git.record_version` (`history_git.py:135-138` / `:161-172`) が
`_advance_to_decided` の呼び出しのたびに**無条件で** (switch_required の値に関係なく、
上表の「git 記録 → `recorded`」の段で) 版 dir の実ファイルを読み直して git blob hash を取り、
渡された候補の `(content_hash, artifact_hash)` と独立に再照合し、不一致なら
`HistoryGitError("... index blob hash mismatch ...")` を送出する。
これは switch_required の分岐に入る**前** (`:1327` は `:1334` の `if switch_required:` の外) に
毎回走るので、「`switch_required=0` では版 dir の中身が一切検証されない」という上の記述は誤り。
**R14 (本節の照合、`_version_dir_hashes_ok`) が実際に塞ぐのは、
`record_version` の照合が通った後〜`_finalize_decision` の前に版 dir が書き換わる
TOCTOU の窓だけ**である (`record_version` の前に改竄されていれば `HistoryGitError` が先に
上がり、本節の照合には到達しない)。この訂正は R14 の必要性そのものは変えない —
TOCTOU の窓が実在する限り「無検証で approved になる」経路は残るため、
**T13 の実装は多層防御としてそのまま残す**。上表・「穴の機構」の説明・§0 R14・§5.2 の
「無検証」表現は、この意味で読み替えること。
`tests/plugin/test_switch_ops_hardening.py` の T13 テストが `_record_then_tamper_version_dir`
(= `record_version` を実体で呼んだ**直後**に版 dir を改竄する seam) で構成されている理由も
これに尽きる — 素朴に `create_version_dir` の直後で改竄すると `record_version` の照合が
先に `HistoryGitError` を投げてしまい、T13 が新設する分岐を検証できない。

**v1.7 の評価は不正確だった** — v1.7 は「(a) に限らず `switch_required=0` の正規経路すべてに
共通する既存の穴に戻るだけ」と書いたが、**変種 (a) に限っては違う**。
**現行 HEAD (T11 前) は変種 (a) を `_finalize_decision` の phase ガードで `ValueError` にしており、
そもそも `approved` に到達しない (fail closed)。T11 はこれを到達可能な `approved` 経路に変える。**
つまり **T11 単独では fail open の再導入**であり、T11 と同時に閉じる必要がある (codex r5 #3)。

#### 3.7.2 決め

1. **照合は 1 本化して必ず通す。** `new_target` の算出 (`:1337`) と
   `_version_dir_hashes_ok` の呼び出し (`:1348-1358`) を **`if switch_required:` の外へ出し、
   `_finalize_decision` (`:1359`) の直前に置く**。位置は**呼び出し元の lock の内側**
   (`approve_candidate` は `_plugin_locks` `:1516`、`bless_candidate` は `:1977`) であり、IV-6 を満たす。
2. **処置は「その行に自動収束経路があるか」で分かれる** (§0 R2 の「判定は 1 つの関数に寄せ、
   **処置は actor で分かれてよい**」と同じ形):

| 枝 | 不一致のときの行の状態 | 自動収束経路 | 処置 |
|---|---|---|---|
| `switch_required=1` | `switched` / live は `new_target` へ動いた | **通常は自動収束する** — 人間の直接 `approval retry` は `_unresolved_after_switch` を経由しない (0d が `existing_journal["approval_id"] == approval_id` を直接判定する経路、§3.2) ので即座に `classify_live` = `switched` → `_reverify_switched_journal` (`:1393-1481`) に到達する。**ただし reconcile 経由 (無人の起動時 reconcile) は限定つき**: `reconcile_switch_journals` (`:236-336`) の `switched` 分岐は `_reverify_switched_journal` へ渡す**前**に `_unresolved_after_switch` (`:338-371`) を呼んでおり (`:291-292`)、そこで `loader._discover_one` / `resolve_indicator_deps` が **`IndicatorResolutionError` 以外の例外** (壊れた版 dir が原因の `OSError` 等) を出すと、行単位の外側 `except Exception` (`:328-335`) が `switch_reconcile_row_failed` を記録するだけで **その回は `_reverify_switched_journal` に一度も到達しない** (決定的に壊れていれば次回以降の reconcile も同じ経路を繰り返す)。この場合の解除経路は人間の `approval retry` になる (codex sol r6 #2、v1.8a で限定を追記) | **現行どおり `RuntimeError`** (`:1354-1357`)。**1 行も変えない** — 既存 pin `tests/plugin/test_switch_paths.py:569` / `:1401` (`pytest.raises(RuntimeError, match="content_hash mismatch")`) を守る |
| `switch_required=0` | `recorded` / live は不変 | **無い** — reconcile は非 `switched` 行を飛ばす (`:271-277`)。ここで `RuntimeError` を投げると**非終端行が残って plugin 名が凍る** (§3.2 が閉じたばかりの欠陥を新しい場所で再生産する) | **`_advance_to_decided` が `False` を返し、`approve_candidate` が自分の未完行を閉じて `still_pending(reason="reverify_failed")`** を返す |

3. **修復 (候補からの版の作り直し) は行わない。** `_reverify_switched_journal` は
   `switched` 行に対して壊れた版を消して候補から再作成するが、**`switch_required=0` 枝では同じことをしない**。
   **理由**: (i) **ユーザー裁定の文言が「不一致なら承認を成立させず pending 留置」**であること (これが主たる根拠)、
   (ii) **来歴 (provenance) が違う**。`switched` 行は「**このシステムが切替の途中でその live を置いた**」
   ことの証拠であり、そこで版を作り直すのは**自分の操作を最後まで済ませる**ことにあたる。
   対して `switch_required=0` の枝の live は、**過去の正規の承認が置いたものかもしれないし、
   第三者が置いたものかもしれず、コードには区別がつかない**。ここで修復すると
   **第三者が置いた symlink を「承認済みの配備」に洗い替える**ことになる —
   これは R1 が `foreign` に対して定めた「何が正しいか機械には決められないので触らない」の一般形である。
   **収束経路はある** — 人間が壊れた版 dir を消して `approval retry` を打てば、
   `create_version_dir` が候補から作り直して成立する。**runbook に書く** (§7.2)。
4. **outcome は既存の `still_pending(reason="reverify_failed")` に合流する。**
   `reverify_failed` は 0d-2a の `_reverify_switched_journal` 失敗で既に使われており
   (§3.5 の `return` 地点表)、意味は同じ (「この approval が指す版が候補と一致しないので承認しなかった」)。
   → **outcome 列挙・文言表・`_approval_outcome_text`・AC-14a / AC-17a は 1 行も変わらない。**
5. **`_advance_to_decided` の戻り値を `None` → `bool` にする** (`True` = decided まで進んだ /
   `False` = 照合不成立で決定しなかった)。**既存の呼び出し元 3 箇所への影響を全数確認した**:

| 呼び出し元 | 現行 | v1.8 |
|---|---|---|
| `approve_candidate` (`:1728-1733`) | 戻り値を捨てる | **`False` なら `_close_own_unfinished_journal_if_any()` → `still_pending(reverify_failed)`** |
| `bless_candidate` (`:2080-2085`) | 戻り値を捨てる | **`False` なら `RuntimeError` を送出** (下記 3.7.3) |
| `tests/plugin/test_switch_ops_hardening.py:513` (AC-16a の入口ガード) | 戻り値を使わない | **無改変で緑** |

#### 3.7.3 `bless_candidate` への波及

bless も同じ `_advance_to_decided` を通るので、**照合は bless でも必ず走る** (これは望ましい)。
`switch_required=0` の bless = **同じ候補の再 bless で live が既にその版を指している**状態
(runbook §6.3 手順 5 が毎回通る経路)。

- **照合が通る通常系は不変** — 版 dir の中身が候補と一致していれば従来どおり `approved`。
  **既存テスト `tests/plugin/test_indicator_initial_set.py:866-870` (手順 5 の 2 回目の bless) は無改変で緑**
  (AC-19c がこれを明示的に観測する)。
- **照合が落ちたとき**: `RuntimeError` を送出し、CLI は rc=1 + `エラー: ` を出す (§3.4 の作法)。
  **bless は自分の未完行を閉じない**。
  **文言の決め (v1.8c、2 周目やり直し `/code-review high` r2b #3 の是正 = `b126dd2`)**:
  この分岐は `switch_required=0` (`_advance_to_decided` が `False` を返す枝) でのみ到達し、
  `switch_live` は一度も呼ばれていない。よって**「切替後」(after switch) とは言わない**
  (`switch_required=1` 側 `:1354-1357` の `RuntimeError` は文言もろとも既存 pin — 変更していない)。
  bless の文言は「版 dir の content_hash mismatch」とし、`content_hash mismatch` 部分文字列のみ
  既存 pin (AC-19d) を維持する。
  **理由**: bless には `_close_own_unfinished_journal_if_any` に相当する内部 helper が無く、
  閉じるために `_revert_one` を**6 箇所目**として足すと §3.3.2 の全数表と IV-6 / AC-9d を作り直すことになる。
  **到達の現実性**: bless の候補は `plugins/_human/<name>` で、bless はその場で読んで hash を取っている。
  版 dir が候補と食い違うのは**第三者が版 dir を in-place 編集した場合だけ**で、
  そのとき人間に必要なのは「勝手に直す」ことではなく「止まって知らせる」ことである。
  → **残余として §5 に明記**し、凍結の解除は R12 の案内 (`approval list` → `approval retry` / `reject`) と
  runbook (§7.2) で拾う。

#### 3.7.4 `_reverify_switched_journal` との関係 (重複しないか)

| | `_reverify_switched_journal` (`:1393-1481`) | 本節の照合 (`_advance_to_decided` 内) |
|---|---|---|
| 呼ばれる契機 | **0d-2a** — 既に `switched` の行を**再開**するとき | **その回に `recorded` / `switched` まで進めた**行を decide する直前 |
| 使う述語 | `_version_dir_hashes_ok` (**同じ関数**、確定-7 で共有済) | 同じ |
| 修復 | する (壊れた版を消して候補から再作成、activity `switch_reverify_version_mismatch`) | **しない** (3.7.2 の 3) |
| 失敗時 | `_revert_one` で閉じて `False` → `still_pending(reverify_failed)` | `switch_required=1` は `RuntimeError` / `switch_required=0` は `False` → 呼び出し元が閉じて `still_pending(reverify_failed)` |

→ **述語は共有済みで重複しない。契機が排他** (再開 vs この回の前進) なので、
**同じ呼び出しで 2 回照合が走ることはない**。0d-2a は `_advance_to_decided` を通らずに
直接 `_finalize_decision` を呼ぶ (`:1589-1598`) ためである。

#### 3.7.5 正常系が誤って落ちないこと

**照合が通る条件は「版 dir の 3 ファイルの hash と dir 名が候補の `(content_hash, artifact_hash)` と一致」**
(`_version_dir_hashes_ok` `:1362-1391`)。この回の `_advance_to_decided` は
**同じ `artifact_hash` で `create_version_dir` を呼んでいる**ので、
版 dir が無ければ候補から作られて必ず一致し、在れば (第三者が触っていない限り) 一致する。
→ **通常の「同じ候補の再承認 / 再 bless」は 1 件も落ちない。**
**AC-19c (正常系の回帰) と、既存テスト `test_runbook_post_gate_failure_converges_via_approval_retry` の
手順 5 が二重の網**になる。

---

## 4. 状態遷移と不変条件

phase は従来どおり `preparing → versioned → recorded → switched → decided` と、いつでも `reverted`。
**新しい phase は追加しない。**

| ID | 不変条件 |
|---|---|
| IV-1 | 非終端 (`decided`/`reverted` 以外) の journal 行は name ごとに高々 1 本 (部分 UNIQUE index、`db.py`)。0d-2c が行を増やしても、巻き戻し → 新規の順なので同時に 2 本にならない |
| IV-2 | phase の書込は次の FS 効果より**先** (journal-first)。本束は順序を変えない |
| IV-3 | **approval が `approved` になる瞬間に、その approval に対応する live が `new_target` を指している** ← 本束が回復する不変条件。**時点の条件**であり、その後に別の正規承認が live をさらに新しい版へ進めることを禁じるものではない (r2 Important 4 — v1.1 の書き方は「以後ずっと一致」とも読めた) |
| IV-4 | 人間の明示操作 (`approve` / `bless` / `approval retry`) が無ければ、`pending` の approval が `approved` になることはない。reconcile が完遂させるのは **live が既に新 target を指している行**に限る (= 人間の承認操作が切替まで到達済みの行) |
| IV-5 | 分類器は読み取り専用。分類と処置は分離する (分類器が FS を書き換えない) |
| IV-6 | **live symlink を書き換える全経路は、`plugins/.locks/<name>.lock` の `flock` の内側で読み直した journal 行と live に基づいてのみ操作し、journal の `conn.commit()` まで lock の内側で完了させる** (lock を取るだけでは不十分 — r1 Critical 1 の stale row。commit を外に出すと「巻き戻したのに他者からは非終端に見える」窓ができる — v1.6 §3.3.2 手順 4)。**例外は 2 つ**: (1) `force_revert_op_id` 分岐 (`_revert_under_lock(..., expect_class=None)`) は、行の再取得のみを行い live の分類は見ない — 「phase に依らず巻き戻す割込」という既存の意味論を保つため (§3.3.3)。(2) `reject_candidate` の自分の未完 journal を閉じる `_revert_one` (`switch.py:1866-1875`) は lock 内で journal 行を読み直す (`get_open_by_name`) が、**live の分類 (`classify_live`) は行わずに** `_revert_one` を呼ぶ — 本束はこの経路を直さない (既存の挙動のまま)。第三者が reject 直前に live を foreign symlink に差し替えていた場合、reject の巻き戻しがそれを上書きしうる。**ticket [reject-revert-without-live-classification] で追う** (v1.6a、1 周目 codex terra 指摘)。本束で reconcile の 3 箇所が揃い、下表のその他の全経路で成立する |

| IV-7 | **(v1.8、R14)** approval が `approved` になる瞬間に、**`new_target` の版 dir の中身が候補の `(content_hash, artifact_hash)` と一致し、dir 名自体も `artifact_hash` と一致している** (`_version_dir_hashes_ok`)。**切替の要否にかかわらず成立する** — IV-3 が**パス名**の一致を要求するのに対し、IV-7 は**中身**の一致を要求する。v1.7 までは `switch_required=1` の枝でしか成立していなかった (§3.7) |

#### live を書き換える全経路 (`_revert_one` / `switch_live` / `_atomic_symlink_swap` の呼び出し元を grep で全数)

| 経路 | 場所 | lock | lock 内で読み直すか | 本束で直すか |
|---|---|---|---|---|
| `_advance_to_decided` → `switch_live` (approve / bless の本線) | `switch.py:1338` (`_advance_to_decided` 内の `switch_live` 呼び出し) | `_plugin_locks` (approve_candidate `:1516` / bless_candidate `:1977`) | **はい** (live の形は approve_candidate `:1692-1699`、bless_candidate `:2005-2011` で lock 内、§3.3.5) | 直さない (現状で正しい) |
| `_reverify_switched_journal` → `_revert_one` (再検証失敗) | `switch.py:1471` | 0d の `_plugin_locks` の内側 (`:1516`) | はい (0d が lock 内で読んだ行をそのまま使う) | 直さない |
| `approve_candidate` の自分の未完 journal を閉じる `_revert_one` | `switch.py:1606` (0d-2c) / `:1647` (`_close_own_unfinished_journal_if_any`) | `_plugin_locks` の内側 (`:1516`) | はい (0d-2c は `get_open_by_name` `:1564` + `classify_live` `:1579`、`_close_own_unfinished_journal_if_any` は `journal_store.get` `:1645`) | 直さない (0d-2c の 1 本化先、§3.2)。**v1.7 / v1.8 の T11 の判定もこの `:1647` を再利用する**ので、`_revert_one` の呼び出し元は **5 箇所のまま増えない** (§3.3.2 の全数表と AC-9d はそのまま成立する) |
| `reject_candidate` の自分の未完 journal を閉じる `_revert_one` | `switch.py:1874` | `_plugin_lock` (`:1866`) | **行の再取得のみ、分類 (`classify_live`) はしない** (`get_open_by_name` を lock 内 `:1872`) | **直さない** — ticket [reject-revert-without-live-classification] で追う (v1.6a、IV-6 参照) |
| **reconcile: `force_revert_op_id` 分岐** | `switch.py:268` (`_revert_under_lock` 呼び出し、条件 `:260-262`) | **本束で追加** | — | **直す** (lock + 行の再取得。分類の一致は求めない — §3.3.3) |
| **reconcile: pin 破れの `_revert_one`** | `switch.py:295` (`_revert_under_lock` 呼び出し) | **本束で追加** | — | **直す** (lock + 行 + 分類) |
| **reconcile: `not_switched` の `_revert_one`** | `switch.py:318` (`_revert_under_lock` 呼び出し) | **本束で追加** | — | **直す** (lock + 行 + 分類) |
| `process_expired_approvals` | `switch.py:1920-1944` (per-row lock ブロック) | 生 `flock` (同じパス、`:1922-1923`) | はい (lock 内で `get_open_by_name` `:1925` と status を再確認 `:1930-1936`) | 直さない (現状の事実として記録) |
| `rollback_plugin` (live symlink を `_atomic_symlink_swap` で置換) | plugin deploy ops spec v1.1 | `_plugin_locks` | はい | 同 spec の `rollback_symlink` 契約に従う |
| `disable_plugin` (live symlink を `unlink`) | plugin deploy ops spec v1.1 | `_plugin_locks` | はい | 同 spec の `disable_symlink` 契約に従う |
| `retire_plugin` (plain live を `_retired/` へ `rename`) | plugin deploy ops spec v1.1 | `_plugin_locks` | はい | 同 spec の `retire_plain` 契約に従う。symlink は `disable_symlink` に委譲する |
| `materialize_plugin` (live を**読む**だけ、書き換えない) | `switch.py:1750-1775` | 無し | — | 直さない (書き換えないので IV-6 の対象外) |

**行番号照合 (旧 → 新、v1.6a)**: T4 (§3.3.2/§3.3.3) の実装で reconcile の 3 箇所は生の `_revert_one` から
`_revert_under_lock` 呼び出しへ変わっており、本表の旧番号は載せ替え前のコードを指したまま古くなっていた。
上表はすべて現物 `src/agentic_fx/plugin/switch.py` (worktree `tmp/wt/soh` HEAD) と照合済み。

---

## 5. 遮断と安全

- **遮断 8 (改善 agent に holdout を渡さない)**: 本束が触るのは CLI / 対話シェル / 起動時 reconcile の
  **人間向け経路のみ**。改善 agent のプロンプト生成 (`improve_loop`) には 1 行も触れない。
  新しい文字列を `approval_requests.reason` / `improvement_backlog.last_result` に**書かない**
  (書けば `last_result` 経由で改善プロンプトに漏れる — 既知の事故 `[[human-reject-reason-leaks-to-improve-prompt]]`)。
- **承認規律**: IV-4。本束は承認を自動化しない。`approval retry` が配備まで進めるのは
  **人間がその id を指定して打った場合だけ**で、無人の reconcile は従来どおり `pending` 留置に留まる。
- **fail closed**: `foreign` は両経路とも**何も触らない**。巻き戻し失敗は例外で上へ抜け、
  approval は `pending`、journal は非終端で残る (次回 reconcile が再評価)。
- **資金保護との関係**: plugin の配備状態は発注経路に直接は関わらないが、
  「approved なのに未配備」は運用者の認識と現物のずれなので、**表示と現物を一致させる**ことが本束の安全上の主張。
- **新しい外向きリクエスト・新しい sink・新しい入力経路は増えない**。
- **本束を通しても残る既知の残余 (v1.8 で更新)**:
  1. ~~`switch_required=0` の枝は版 dir の hash 再照合を通らない~~
     → **v1.8 の R14 (§3.7) で閉じた。** ticket `[switch-not-required-skips-hash-verify]` は起票しない。
  2. ~~`(old_kind, old_target)` の drift は検出しない~~
     → **v1.8 の R13 (§3.2) で閉じた。** ticket `[resume-stale-old-target-not-detected]` は起票しない。
  3. `reject_candidate` の巻き戻しは live を分類しない —
     ticket `[reject-revert-without-live-classification]` (IV-6 の例外 2、v1.6a)。**残る。**
  4. 決着済み (`already_decided` / `invalidated`) の approval に非終端 journal が残っていると
     名前は凍ったまま — 解除は `approval retry` / `reject` のみ (§3.2 の全分岐表 1 / 2)。**残る。**
  5. **(v1.8 新規)** `bless_candidate` は版 dir の照合が落ちたとき `RuntimeError` を送出するだけで
     **自分の未完行を閉じない** (§3.7.3)。`_revert_one` の呼び出し元を 6 箇所目に増やさないための
     意図的な選択で、解除は R12 の案内と runbook で拾う (`approval retry` の 0d は `kind` を見ずに
     `approval_id` だけで拾うため、bless の残余行も `approval retry` で解除できる — AC-19e)。**残る。**
  6. **(v1.8a 新規、codex sol r6 #2)** `switch_required=1` の `switched` 行の自動収束は
     **無人の起動時 reconcile 経由に限り限定つき** — `_unresolved_after_switch` が
     `IndicatorResolutionError` 以外の例外 (壊れた版 dir 由来の `OSError` 等) を出すと、
     その回は `_reverify_switched_journal` に到達しない (§3.7.2)。人間の直接 `approval retry` は
     この前段を経由しないので影響しない。**修復はしない** (fail closed 側の残余)。**残る。**
  いずれも **fail closed 側の残余** (誤配備・誤承認には至らない)。

---

## 6. 受入条件 (ID 付き、観測可能)

`AC-*` は新規テスト。既存テストとの対応は §7。

| ID | 観測 |
|---|---|
| **AC-1** | `switch_live` を 1 回だけ `OSError` にして bless → journal `switched` / live 不在 / approval `pending` を作り、`retry_approval` を 1 回呼ぶと: **`plugins/<name>` が `.versions/<name>/<artifact_hash>` を指す symlink になり**、approval が `approved`、journal は **`reverted` の行 1 本と `decided` の行 1 本の計 2 本** (probe の逆転。現行は approved + live 不在) |
| **AC-2** | AC-1 と同じ状態に `reconcile_switch_journals` を掛けると、journal `reverted` / approval `pending` / live 旧状態 (**現行と同じ = 不変であることの pin**) |
| **AC-3** | live が `new_target` でも `old_target` でもない先を指す (`foreign`) 行に対し、(a) `retry_approval` (b) `reconcile_switch_journals` のどちらを掛けても **live が 1 バイトも変わらず**、approval は `pending`、journal は非終端のまま。activity は (a) が `switch_retry_unrecognized_live_target`、(b) が既存の `switch_reconcile_unrecognized_live_target` (**actor が判別できるよう別イベント名にする** — 同名にすると「再起動で出たのか人間の retry で出たのか」が log から読めない) |
| **AC-4** | 変異: 0d の分類を落として「`switched` なら常に完遂」に戻すと **AC-1 が red** (= 2026-08-16 設計書 §5 の変異「`switched` の復旧を『常に完遂』にする」の killer が 0d 側にも立つ) |
| **AC-5** | 変異: 分類器の比較を `readlink` から `resolve()` に変えると、**`plugins_root` の外を指す絶対パスで張った live symlink** のケースが red (raw では `foreign`、`resolve()` 化すると `switched` に化ける)。<br>**v1.5 訂正 (実装プランの着手前検証で実測)**: 当初書いていた「版 dir を消した dangling 状態」では red にならない — `Path.resolve()` は非 strict なので dangling でも同じ文字列を返し、`./` 付きの綴りも `as_posix()` が単一ドットを畳んでしまうため、raw と `resolve()` の分岐が割れない |
| **AC-6** | **主契約 (正実装の観測)**: AC-1 の状態で **journal 行が 2 本**になり、巻き戻された行は `reverted` の**まま**、`decided` になるのは**別の新しい `op_id`** の行であること。<br>**変異の終点 (v1.2 で最終形に訂正、r2 Important 1)**: §3.2 の 2 段ガードを入れた実装から `op_id = None` だけを落とすと、`_advance_to_decided` の**入口ガードが FS より前に `ValueError`** を投げる → 終点は「旧行 `reverted` のまま / 新行は作られない / approval `pending` / **live は不変**」。**「1 行が `decided` に上書きされ approval が `approved`」にはならない** (それはガードを入れる前の挙動 — probe `test_P1_...` はガード無しの実測)。入口ガードを外して `_finalize_decision` のガードだけにすると、`switch_live` が先に走るため「live だけ新 target へ進む」終点になる (probe `test_Q1a_...` 実測) — **この差が入口ガードを主防御にする根拠** |
| **AC-7** | `switch_live` を**恒久的に**失敗させた状態で `approval retry` を 2 回打つと、毎回「`reverted` 1 本 + 新しい `switched` 1 本」になり、**非終端行は常に 1 本** (IV-1)、approval は `pending` のまま |
| **AC-8** | AC-1 の成功後にもう一度 `approval retry` を打つと **no-op** (approval は `approved` のまま、journal 行は増えない、live 不変) |
| **AC-9a** | reconcile の巻き戻し 3 箇所 (`force_revert` / pin 破れ / `not_switched`) が `plugins/.locks/<name>.lock` を保持していることの pin (`_plugin_lock` の spy、`test_reconcile.py:443` の流儀)。かつ `live == new_target` → `retry_approval` の枝では**外側の lock を取っていない**こと (取れば自己デッドロック — 既存 pin `test_plugin_lock_is_not_reentrant_within_one_process` と整合) |
| **AC-9b-i** | **stale row 競合 (r1 Critical 1 の killer、両方が変わるケース)**: barrier で順序を固定する — (1) reconcile が行 M を `not_switched` と分類する、(2) reconcile が **`_plugin_lock` を呼ぶ直前**で止め、その間に競合者 (別スレッド + 別コネクション) が**同じ lock を取って** M を `reverted` で閉じ、新しい行 N で配備を完遂し approval を `approved` にし、**lock を解放する**、(3) reconcile を再開して lock を取らせる。**seam は `_plugin_lock` の呼び出し** (monkeypatch する) — 取得後に barrier を置くと競合者が同じ lock を取れない。**観測**: live は `new_target` を指したまま、approval は `approved`、journal は M=`reverted` / N=`decided`、activity に `switch_reconcile_skipped_stale_row`。**変異**: 「lock を足しただけ (再取得も再分類もしない)」実装で live symlink が消えて red (probe `test_P2_...` が故障形を実測済み)。**注: このケースでは手順 2 と手順 3 が相互に冗長** — 片方だけ落としてももう片方が検出する (r2 Important 2)。片側ずつの killer は 9b-ii / 9b-iii が担う |
| **AC-9b-ii** | **分類の再確認 (手順 3) だけを落とす変異の killer**: 行 M の phase は `switched` のまま、**live だけ**を第三者が別 target へ張り替える (probe `test_Q2_partial_race_cases` で構成可能を確認: `phase before=switched now=switched (同じ)` / 分類は `not_switched` → `foreign`)。**観測**: reconcile は `foreign` として**何も触らない** (live は第三者の target のまま、journal 非終端、approval `pending`)。**変異**: 手順 3 を落とすと、lock 前の `not_switched` の判断で `_revert_one` が走り、**第三者の symlink を消してしまう**ので red |
| **AC-9b-iii** | **行の再取得 (手順 2) だけを落とす変異の killer**: live の分類は `not_switched` のまま、**phase だけ**が競合者によって `reverted` に変わる (= 競合者が巻き戻しだけして配備まで進まなかった場合。probe で構成可能を確認)。**観測**: reconcile は終端行として skip し、activity に `switch_reconcile_skipped_stale_row` が出る。**変異**: 手順 2 を落とすと終端行に対して `_revert_one` が再実行され、**`switch_reverted` activity が二重に記録される**ので red (`updated_at` も実クロックなら書き換わるが、**probe は FixedClock だったので不変だった** — 観測は activity 行の重複で取る)。<br>**正直な限界 (probe 実測)**: このケースの実害は**監査記録の二重化と終端行への書込**であって、**FS も approval も壊れない** (`_revert_one` は live が既に旧状態なら FS no-op)。手順 2 は「FS の安全」ではなく「終端行を不変の監査記録として保つ」ための要件である — **この位置づけを設計として明示する** (9b-i の冗長性の指摘 r2 Important 2 に対する回答) |
| **AC-9c** | `force_revert_op_id` を指定した reconcile が lock を取り、行を再取得してから巻き戻すこと。既存 `tests/plugin/test_switch_journal.py:321-350` (switched live の除去・復元) が**書き換えなしで緑のまま**であること |
| **AC-9d** | **巻き戻しの commit が lock の内側で完了していること (v1.6、S0-54 / S0-55 / S0-75 の killer)**。(a) reconcile が `not_switched` 行を巻き戻した後、**同じ DB ファイルへの別コネクション**から読むと当該行が `reverted` である (S0-54: `_revert_under_lock` の `conn.commit()` を落とすと、ActivityLog はファイル出力で DB を触らず、`not_switched` 枝の後に commit する箇所も無いので未 commit のまま残り red)。(b) `_plugin_lock` の解放**直前**に別コネクションから読んだ時点で既に `reverted` である (S0-55: commit を `with` の外へ出すと、解放直前の観測では未 commit のまま = `switched` で red)。(c) `approval retry` が 0d-2c で巻き戻した後、候補欠損で `still_pending` を返して戻ってきた時点で、別コネクションから読むと停止行が `reverted` である (S0-75: 0d-2c の `conn.commit()` を落とすと、`CandidateMissingError` → `_close_own_unfinished_journal_if_any` は `op_id is None` で即 return し commit しないので、未 commit のまま red)。**本体コードの変更は伴わない — 現実装は 5 箇所すべて lock 内 commit であることを §3.3.2 で全数確認済で、AC-9d はそれを固定する pin である** |
| **AC-10** | 未終端 journal が残った状態で `uv run afx plugin bless <name> --from _human` → **rc=1**、stderr に `op_id=` と `approval_id=` と次の 1 手、**traceback が出ない** |
| **AC-11** | `uv run afx plugin materialize <name>` が containment 違反で失敗するとき rc=1 と `エラー: ` 形式 (`_plugin_materialize` の中で処理される) |
| **AC-12a** | `afx> approval list` が pending を id 昇順で列挙し、0 件なら `承認待ちはありません`。未終端 journal があれば末尾の節に `op_id` / `name` / `phase` / `approval_id`、無ければ節ごと出ない |
| **AC-12b** | `approval list 5` が 5 件に制限される。`approval list` の既定が 20 件。**`approval list 999` は 200 件で打ち切られ、打ち切りの断り書きが出る** (上限が実装されていないと red) |
| **AC-12c** | `approval list 0` / `approval list -1` / `approval list abc` が `usage: approval list [n]` を返し、**一覧を出さず例外も出さない**。`approval 999` (既存の詳細表示) と `approval retry <id>` が**この追加で壊れない** |
| **AC-13** | `approval list` の出力に holdout / in_sample の数値が**含まれない** |
| **AC-14a** | `approval retry` の戻り文言 (§3.5 の文言表の**全 6 行**。**outcome は 7 種**で、`already_decided` と `invalidated` が 1 行に併記されるため行数は 6 — r4 Minor 1 の訂正) をそれぞれの到達状態で観測する。特に **`foreign_waiting` のときに「配備まで完了しました」と言わない**こと、`foreign_waiting` と `still_pending` が**別の文言**になること、`already_decided` / `invalidated` が **`outcome.status` を写した値**を出すこと (lock 外で読み直した値ではない)。<br>**存在しない approval id に対する `approval retry`** は outcome ではなく **`ValueError("approval N not found")` の送出**で、戻り文字列は **`エラー: approval N not found` + 改行 + `_HELP` 全文** (先行する `except (ValueError, KeyError)` に捕まる — r4 I3。逐語で assert する) |
| **AC-14d** | **outcome の網羅性 (r4 I2)**: (1) **AST 検査** — `approve_candidate` と `retry_approval` の関数本体に **bare `return` / `return None` が 1 つも無い**こと (`ast.parse` で `Return` ノードを走査し、`value is None` または `Constant(None)` を落とす)。<br>**但し書き (v1.5、実装プランの着手前検証で実測)**: 走査は**入れ子関数の本体には入らない**。`approve_candidate` は内部 helper `_close_own_unfinished_journal_if_any` を持ち、**入れ子関数は `approve_candidate` 自身の `return` 契約の対象外**なので、その本体の `return` は拾ってはいけない。素朴な `ast.walk` はこれを拾って偽 red になるため、**自分の本体だけを辿る走査** (テスト側の `_walk_own_body`) を使う。<br>**v1.7 訂正**: v1.5 は除外の理由を「helper は `-> None` の手続きだから」と書いていたが、**v1.7 で helper の戻り値は `-> int | None` (閉じた `op_id`) になる** (§3.2「1 本化」) ので、この理由は使えない。正しい理由は上記の「入れ子関数だから」であり、**`_walk_own_body` の実装は変えなくてよい**。(2) **各 `return` 地点を実際に通すテスト**が、戻り値が outcome 型であり `outcome` が**既知 enum 値**であることを assert する (§3.5 の `return` 地点表の全行に 1 テスト以上を対応させる)。(3) シェルは未知 / `None` の outcome を**文言にしない** — 与えると例外になり `エラー: ...` が返る (fail loud、接頭辞が付かないことも assert) |
| **AC-14b** | **後続配備との競合 (r2 Important 4 の killer)**: barrier で、`retry_approval` が lock を解放した**直後・シェルが文言を組み立てる前**に、別スレッド + 別コネクションが同名 plugin の**別の候補を正規に bless して live をさらに進める**。**観測**: retry の報告は **`配備まで完了しました (… → <この retry の target>)` のまま**で、「⚠ live が一致しません」を出さない。**変異**: lock 解放後に live を読み直して分類する実装 (v1.1 の案) に戻すと red |
| **AC-14c** | `approve_candidate` / `retry_approval` が outcome を返すようになっても、**戻り値を使っていない既存の呼び出し元 = 本体コード 2 箇所** (reconcile → `retry_approval` / `retry_approval` → `approve_candidate`) **+ テスト 30 箇所あまり**が**書き換えなしで緑**。**v1.6 訂正**: v1.5 は本体「4 箇所」と書いていたが、retry ハンドラ (v1.2 から) と approve ハンドラ ((A) から) が戻り値を**使う**側に移ったので本体は 2 箇所 |
| **AC-15** | 既存の `tests/plugin/test_switch_journal.py` / `test_switch_paths.py` / `test_materialize_retire.py` / `tests/fixtures/test_wiring_envs.py` / `tests/test_service_app.py` が**1 本も書き換えずに緑**。書き換えるのは §7.1 の **4 本だけ** (`test_indicator_initial_set.py` の 2 本 + `test_commands.py:541` の spy + `test_reconcile.py::test_reconcile_resolution_holds_the_dependency_locks`) で、**同ファイルの他のテストは不変** (`test_reconcile.py` は v1.5 で「無改変」の側から外した — 下記 §7.1)。<br>**v1.8 の注**: ここでいう「書き換え」は**既存の期待値を変えること**を指す。**T14 は `tests/plugin/test_switch_paths.py` の 2 本に pin を 1 行ずつ「追加」するだけ**で、既存の assert を 1 つも消さず変えないので、**4 本には数えない**。対象は `test_approve_candidate_snapshot_invalid_stays_pending_with_reason` (`:433`) と `test_approve_candidate_hash_mismatch_stays_pending_with_reason` (`:461`) |
| **AC-16a** | **2 段ガードの負例**: (1) `_advance_to_decided` に終端行 (`reverted` / `decided`) の `op_id` を渡すと **FS を触る前に** `ValueError`、live も journal も不変。(2) `_finalize_decision` に期待 phase 以外の行を渡すと `ValueError`、journal 行の phase が変わらない |
| **AC-16b** | **`switch_required=0` の正規経路の E2E (r2 Important 3)**: live が既に候補の `new_target` を指している状態から**同じ候補をもう一度 bless (または approve)** すると、journal は `switch_required=0` で作られ `recorded` から `decided` へ進み、approval が `approved` になる (probe `test_Q3_...` の実測: `_finalize_decision` 到達時 `(op_id=2, phase='recorded', switch_required=0)`)。**変異**: ガードを常に `phase == "switched"` と実装すると、この E2E が `ValueError` で red (既存の `test_runbook_post_gate_failure_converges_via_approval_retry` の手順 5 = 2 回目の bless も同時に red になる — 二重の網) |
| **AC-17a** | **`approve <id>` (kind=plugin) が lock 内 outcome を文言に写すこと (v1.6、§3.6)**。`approve_candidate` を差し替えた spy が 7 種の outcome を返すとき、戻り文字列が §3.6.3 の表の逐語になる。**`deployed` / `deployed_after_rollback` だけが `approval #<id> approved: ` の接頭辞**を持ち、他は `approval #<id> は今回の操作では承認されませんでした (status=<status>): ` の接頭辞を持つ |
| **AC-17b** | **activity の書込は `deployed*` のときだけ** (v1.6)。`still_pending` / `foreign_waiting` / `legacy_plain_present` / `already_decided` / `invalidated` のいずれでも `APPROVAL approved` の行が増えない。**`already_decided` かつ `status == "approved"` (二重 approve) でも増えない** (§3.6.5 の 1) |
| **AC-17c** | **後続決定との競合 (AC-14b の approve 版、v1.6 の主 killer)**。`approve_candidate` が `still_pending(candidate_missing)` を返した**直後・シェルが文言を組み立てる前**に、**別コネクションの競合者が同じ approval を `approved` にする** (`approvals.apply_decision(conn2, id, "approved", ...)`。これは期限切れ sweep / 別プロセスの CLI / もう一人の運用者の決定を代表させたもの)。**観測**: シェルの報告は **`approval #<id> は今回の操作では承認されませんでした (status=pending): approved になりませんでした (reason=candidate_missing)` の逐語のまま**で、activity にも `approved` が増えない。**変異**: lock 解放後に `SELECT status, reason` で読み直す実装 (= v1.5 までの approve ハンドラ) に戻すと red |
| **AC-17d** | **未知 / `None` outcome は文言にしない** (AC-14d(3) の approve 版)。`approve_candidate` の spy が `None` を返すと `エラー: ...` になり、**接頭辞が付かない** (fail loud) |
| **AC-16c-1** | **(a) 保存 `switch_required=1` / 再計算 `False` の 3 phase** (v1.7、§3.2)。停止 phase = `preparing` / `versioned` / `recorded` の 3 通りで journal を止め、第三者が live をちょうど `new_target` へ向けた状態から `approval retry` (または `approve`) を **1 回**打つと、3 通りとも: approval が **`approved`**、journal が **2 本** (停止行 `reverted` + **別の新しい `op_id`** が `decided`)、**新しい行の `old_kind='symlink'` / `old_target == new_target` / `switch_required == 0`**、**live は 1 バイトも変わらない** (第三者が向けた `new_target` のまま)、戻り値が `outcome="deployed_after_rollback"` かつ `rolled_back_op_id == 停止行の op_id`。**現行は 3 通りとも `ValueError` で永久に詰まる** (probe `test_probe_a_b_stuck_when_third_party_points_live_at_new_target` が実測) |
| **AC-16c-2** | **(c) 逆向き (保存 `switch_required=0` / 再計算 `True`)** (v1.7。**v1.8 で 3 phase に拡張** — codex r5 #5)。`switch_required=0` の行を **`preparing` / `versioned` / `recorded` の 3 通り**で止め、第三者が live を消した状態から `approval retry` を 1 回打つと、3 通りとも: **新しい行の `switch_required == 1`**、live が `new_target` を指す symlink になり、approval が `approved`、journal 2 本。**現行は `advance_switch_journal` の `switch_required=0` ガード (`switch.py:150-153`) で `ValueError`** (probe `test_probe_c_reverse_stored_zero_recomputed_true` は `recorded` の 1 通りで実測)。**3 phase に広げる理由**: 実装が `phase == "recorded"` のときだけ判定する退化を殺すため (codex r5 #5) |
| **AC-16c-3** | **回帰防止 (食い違いが無いときは従来どおり `op_id` を再利用する)** (v1.7。**v1.8 で 3 phase に拡張**。**v1.8a で `switch_required` の両方 (0 と 1) に明記**、codex sol r6 #3)。**`preparing` / `versioned` / `recorded` の 3 通り × `switch_required` の両方 (0 と 1)** で止めた行を、**live を一切触らずに** `approval retry` すると、いずれの組も: journal は **1 本のまま**で、**`decided` になるのは停止行と同じ `op_id`**、`rolled_back_op_id is None`、outcome は **`deployed`** (`deployed_after_rollback` ではない)、activity に `switch_resume_precondition_changed` が **出ない**。**`switch_required=0` の行は `advance_switch_journal(phase="switched")` を呼ばない**ので止め方が `switch_required=1` とは異なる (§11-a の注と整合、`_fail_advance_at("switched")` ではなく `_finalize_decision` の `_boom` で止める)。**この AC が「常に巻き戻す」への退化を殺す唯一の網** (他の AC は全部緑のままになる) |
| **AC-16c-4** | **監査の観測** (v1.7。**v1.8b で実フィールドに訂正**)。AC-16c-1 の実行で activity に **`switch_resume_precondition_changed`** が **1 本** (`name=` / `op_id=` / `phase=` / **`stored=(…) now=(…)`** / `stored_switch_required=` / `recomputed=` を含む — `switch.py:1731-1738`) 残り、その**直後**に `_revert_one` の `switch_reverted` が並ぶ (= 2 行になる。「ちょうど 1 行」ではない)。巻き戻した行は終端 `reverted` の**まま**で、後から `decided` に上書きされない (T2 の入口ガードと合わせた二重の網) |
| **AC-16c-5** | **lock 内で完結すること (IV-6)** (v1.7)。AC-16c-1 の巻き戻しが `_plugin_locks` の内側で起き、**commit も lock の内側で完了している** — AC-9d と同じ観測装置 (`_phase_from_another_connection`) で、`approve_candidate` が戻る前・かつ lock 解放前に**別コネクションから停止行が `reverted` に見える**。**`_revert_one` の呼び出し元は 5 箇所のまま増えていない** (`grep -n "_revert_one(" src/agentic_fx/plugin/switch.py` が 5 件) |
| **AC-16c-6** | **plain 分岐でも自分の未完行が閉じる** (v1.7。**v1.8 で 3 phase に拡張、かつ判定の統合で専用分岐は不要になった** — §3.2)。**`preparing` / `versioned` / `recorded` の 3 通り**で止まった行に対し、第三者が live を **plain ディレクトリ**に置き換えた状態で `approval retry` を打つと: 戻り値は **`legacy_plain_present` のまま** (文言・フィールドとも不変)、かつ **非終端 journal が 0 本**になり、**続けて別 approval の `approve` / `bless` を打っても `UnresolvedJournalError` にならない**。**現行は行が非終端のまま残り名前が永久に凍る**。**v1.8 では専用の分岐ではなく、`old_kind` の不一致 (journal は `plain` を取りえない) として 1 つの判定が拾う** |
| **AC-16c-7** | **巻き戻しの commit と新 journal 行の作成の間で落ちたときの収束** (v1.8、codex r5 #4)。AC-16c-1 と同じ状態を作り、**`begin_switch_journal` を 1 回だけ失敗させて** `approval retry` を打つ: (i) その時点で停止行は **`reverted` (終端)**、**非終端行は 0 本**、approval は `pending`、live 不変。(ii) 失敗注入を外して**もう 1 回** `approval retry` を打つと、`get_open_by_name` が `None` なので**素の新規 approve 経路**を通り、journal は **計 2 本** (旧 `reverted` + 新 `decided`)、approval は `approved`。**このときの outcome は `deployed`** (`rolled_back_op_id is None` — 巻き戻したのは**前回の呼び出し**なので、今回の呼び出しは巻き戻しをしていない)。§3.2 のクラッシュ点表「`R` の後・`S3` の前」行を実際に通す |
| **AC-16c-8** | **`old_target` の drift を検出すること (v1.8、R13 の主契約)**。**保存値も再計算値も `switch_required=1` のまま**で、`old_kind='symlink'` の行の live を第三者が **`old_target` でも `new_target` でもない第 3 の先 `Y`** へ張り替えた状態から `approval retry` を打つと: 巻き戻しが起き、journal は **2 本** (旧 `reverted` + 新 `decided`)、**新しい行の `old_target == Y`**、outcome は `deployed_after_rollback`、live は `new_target`。**v1.7 の述語 (`switch_required` の一致だけ) ではこの drift を検出できず、行が再利用されて `old_target` が古いまま残る** — 後の巻き戻しが第三者の `Y` ではなく古い値を復元してしまう (R13 の存在理由そのもの) |
| **AC-19a** | **版 dir の照合が `switch_required=0` でも走ること (v1.8、R14 / IV-7 の主契約)**。`switch_required=0` で `recorded` まで進む状態を作り (live が既に候補の `new_target` を指している同一候補の再 approve)、**版 dir の中身を第三者が in-place 編集**してから `approve` / `approval retry` を打つと: approval は **`pending` のまま**、戻り値は **`still_pending(reason="reverify_failed")`**、**自分の未完行は閉じられて非終端 0 本** (名前が凍らない)、**live は 1 バイトも変わらない**。**現行 (v1.7 まで) は照合を通らず `approved` になる** |
| **AC-19b** | **照合の位置 (v1.8)**。AC-19a の状態で **`_finalize_decision` が 1 度も呼ばれない** (spy で観測) — 照合は decide の**前**にある。かつ **`switch_required=1` 枝の既存の扱いは不変**: 切替後に版を壊すと従来どおり `RuntimeError("... content_hash mismatch ...")` が上がり、既存 pin `tests/plugin/test_switch_paths.py:569` / `:1401` が**無改変で緑** |
| **AC-19c** | **正常系の回帰 (v1.8)**。版 dir を触らない**同じ候補の再 approve / 再 bless** は従来どおり `approved` になる (`switch_required=0` / `recorded` → `decided`)。**AC-16b と既存 `test_runbook_post_gate_failure_converges_via_approval_retry` の手順 5 が二重の網**。**変異**: 照合の述語を `False` 固定 (常に不一致) にすると、この AC と AC-16b と既存テストが同時に red |
| **AC-19d** | **bless への波及 (v1.8、§3.7.3)**。`switch_required=0` の bless で版 dir が壊れていると **`RuntimeError`** が上がる。**`bless_candidate` を直接呼んだ場合は `RuntimeError` がそのまま上がる**ことを観測する。**v1.8b 訂正**: 「CLI は rc=1 + `エラー: ` (traceback ではない)」は現物と合わない — `_plugin_bless` (`cli.py:600`) の `except` は `(ValueError, plugin_sandbox.SandboxError)` のみで `RuntimeError` を捕らない (外側の包括 catch `cli.py:781-784` にも `RuntimeError` は無い) ため、**CLI 経由では traceback が出る** (`switch_required=1` の同じ `RuntimeError` は本束以前から同じ挙動 — 新しい後退ではない)。CLI の表示を rc=1 化する是正は本束の範囲外 (Global Constraints が本束で足す `except` を 3 つに限定しており、T13 の担当は `switch.py` のみ) — 別途 ticket **[cli-bless-runtime-error-traceback]** で追う。**このとき bless は自分の未完行を閉じない** (設計どおりの残余) ことを観測し、**解除手順として `reject_candidate` で成立する**ことまでを 1 本で通す (`reject_candidate` は `existing_journal["approval_id"] == approval_id` の判定 (`kind` を見ない、`switch.py:1921`) で bless の残余行も自分の未完行として拾い `_revert_one` で閉じる) |
| **AC-19e** | **(v1.8a 新規、codex sol r6 #1) bless の残余が `approval retry` でも解除できること**。AC-19d と同じ状態 (bless の `recorded` 行が非終端で残る) を作ったあと、`reject` ではなく **`approval retry <approval_id>` を打つ**と: `retry_approval` は `approve_candidate` を透過呼出しし (`:1816-1829`)、0d の `existing_journal["approval_id"] == approval_id` 判定 (`:1567`) は **`kind` フィールドを見ない**ため bless が作った行も approve の 0d が拾う。**v1.8b 訂正**: 「版 dir の中身が一致していれば `decided`/`approved`、一致しなければ `still_pending(reverify_failed)`」は**一致しない側が現物と合わない** — `_advance_to_decided` は `record_version` (§3.7.1) を毎回無条件で呼び直すため、**版 dir を直さずに retry すると、T13 の switch_required=0 分岐に到達する前に `record_version` 自身が改竄済みの版 dir を独立に再照合して `history_git.HistoryGitError("... index blob hash mismatch ...")` を送出する**。この例外は `switch.py`・`retry_approval`・呼び出し元のどこにも catch されず上へ抜け、**残余行は非終端のまま残る** (`still_pending` への収束はしない。plugin 名は凍ったまま)。解ける条件は**版 dir を正しい中身に戻してから `approval retry` を打つ**、または `reject <id>` の 2 つ (`still_pending` 経由の自動解除ではない)。**版 dir を直した側は従来どおり `decided`/`approved` まで完遂し、非終端行は残らない** — こちらは訂正なし |
| **AC-18** | **`afx plugin retire` の案内 (R12)** (v1.7)。未終端 journal が残った状態で `uv run afx plugin retire <name>` → **rc=1**、stderr に `op_id=` と **`approval list`** と **`approval retry`** が出て、**traceback が出ない**。bless (AC-10) と**同じ 2 行目**であること。`(ValueError, OSError)` 側の既存の失敗は **rc=1 + `エラー: ` のまま不変** (節を割っても捕捉集合が変わらないことの pin) |

---

## 7. 変更ファイル一覧

| ファイル | 変更 |
|---|---|
| `src/agentic_fx/plugin/switch.py` | 分類器の新設 (公開関数) / `reconcile_switch_journals` の載せ替え + **巻き戻し 3 箇所の flock 化と stale row 再検証** (§3.3) / `approve_candidate` 0d の R1 化 + `op_id = None` / `_close_own_unfinished_journal_if_any` の 1 本化とコメント更新 / **`_advance_to_decided` 入口 + `_finalize_decision` の 2 段 phase ガード** (§3.2) / **`approve_candidate` / `retry_approval` が lock 内で確定した outcome を返す** (§3.5) / 新 activity イベント `switch_retry_unrecognized_live_target` と `switch_reconcile_skipped_stale_row` |
| `src/agentic_fx/plugin/switch.py` (v1.7 / **v1.8**) | **T11 (判定は 1 箇所)**: `switch_required` の 1 行を live の形の読み取り直後 (`:1700` の直後) へ繰り上げ (`new_target` は既に `:1700` にあり不動、**v1.8a 訂正**、codex sol r6 D)、**3 つ組 `(switch_required, old_kind, old_target)` の食い違い判定**を `old_kind == "plain"` 分岐より**前**に置く。activity `switch_resume_precondition_changed` → `_close_own_unfinished_journal_if_any()` → `rolled_back_op_id` / `op_id = None`。**helper の戻り値を `None` → `int | None` に変える**。**新しい `return` 地点も新しい `_revert_one` 呼び出し元も増やさない** (v1.8: plain 分岐専用の呼び出しも不要になった) |
| `src/agentic_fx/plugin/switch.py` (**v1.8、R14**) | **T13**: `new_target` の算出と `_version_dir_hashes_ok` の照合を `if switch_required:` の**外**へ出し、`_finalize_decision` の直前で**必ず**通す。`switch_required=1` の不一致は**現行どおり `RuntimeError`**、`switch_required=0` の不一致は **`_advance_to_decided` が `False` を返す**。`approve_candidate` は `False` で自分の行を閉じて `still_pending(reverify_failed)`、`bless_candidate` は `RuntimeError` を送出 (§3.7) |
| `src/agentic_fx/backtest/cli.py` | `_plugin_bless` に `UnresolvedJournalError`、`_plugin_materialize` に `ValueError`、**`_plugin_retire` の `UnresolvedJournalError` を別節に割って「次の 1 手」を添える** (v1.7 / R12) |
| `src/agentic_fx/commands.py` | `approval list` / `approval retry` の結果報告 / **`approve <id>` (kind=plugin) の結果報告** (v1.6、§3.6) — いずれも**受け取った outcome を文言に写すだけで、lock 外での再読み・再分類はしない** / `_retry_outcome_text` → **`_approval_outcome_text`** への改名 (中身は不変) / `_HELP` |
| `tests/plugin/test_switch_ops_hardening.py` (新規) | AC-1〜AC-9c、**AC-9d** (v1.6、別コネクション観測)、AC-16a / AC-16b。**AC-9b は barrier 付きの競合テスト**なので、既存の multi-process 流儀 (`tests/plugin/_flock_worker.py`) かスレッド + 別コネクションで書く |
| `tests/plugin/test_switch_ops_hardening.py` (v1.7 / v1.8 / **v1.8a** で追記) | **AC-16c-1〜AC-16c-7** (v1.8: -2 / -3 / -6 は 3 phase parametrize、-7 = crash cut を追加) / **AC-19a〜AC-19e** (v1.8 = -a〜-d、R14。**v1.8a で -e 追加** — bless の残余が `approval retry` でも解除できることの pin)。probe `tmp/review-20260920-soh/r2/cr1-probe/test_probe_cr1.py` のヘルパと 3 phase の parametrize を**転写し、assert を目標状態へ反転**して red の種にする |
| `tests/backtest/test_cli.py` または新規 | AC-10 / AC-11 / **AC-18** (v1.7) |
| `tests/test_commands.py` | AC-12a〜AC-12c / AC-13 / AC-14a〜AC-14d / **AC-17a〜AC-17d** を**追記**。**`:541` の spy だけ書き換える** (§7.1) |
| `docs/operations/indicator-initial-set-deploy-2026-09-19.md` | 改訂 (下記) |
| `docs/superpowers/specs/archive/2026-08-16-phase2-10-improve-loop-design.md` | §5.1-1 に「retry の `not_switched` 処置」を 1 段落追記 (既存規則の具体化。規則自体は変えない) |

### 7.1 既存テストへの影響 (全数、v1.1 で作り直し)

**洗い出しの方法** (推測しない): `grep -rn "再試行\|approval #\|UnresolvedJournalError\|switched" tests/ --include=*.py`
に加え、`dispatch("approval` / `retry_approval` / `reconcile_switch_journals` / `_revert_one` の呼び出しを全数。
ヒットした 1 本ずつを開いて**完全一致 (`==`) か部分一致 (`in`) か**を確認した。

**書き換える (4 本。v1.5 で 3 → 4)**

| テスト | 現状が pin しているもの | 扱い |
|---|---|---|
| `tests/plugin/test_indicator_initial_set.py::test_runbook_post_gate_failure_converges_via_approval_retry` (`:854-855`) | `cmds.dispatch(f"approval retry {id}") == f"approval #{id} を再試行しました"` — **完全一致** | **書き換え**。§3.5 の新文言 (接頭辞 + `: 配備まで完了しました (...)`) に更新。**docstring の phase 別表 (`:794-806`) も更新対象** — `switched` 行の「journal 終端・approval `approved` だが**配備されない**」「再 bless **必須**」は本束で偽になる。`[retry-switched-approves-without-deploy]` を「指揮者へ申告済みの観測」と書いた段落も削除する。本体の `versioned` 経路のアサーション (`:857-876`) は**不変** |
| `tests/plugin/test_indicator_initial_set.py::test_runbook_cli_bless_after_post_gate_failure_raises_traceback` (`:996-1033`) | CLI から `UnresolvedJournalError` が素通りして traceback になること (テスト自身の docstring が「直ったら書き換えること」と明記 `:1006-1008`) | **書き換え**。`pytest.raises` → `rc == 1` + stderr の `op_id=` / `approval_id=` |
| `tests/test_commands.py:541-565` (`test_approval_retry_dispatches_to_switch_retry_approval`) | `retry_approval` を **`None` を返す spy** に差し替え、`calls == [(42, "shell")]` / `"再試行" in out` / activity `retry` | **書き換え** (v1.4、r4 I2)。**spy が実物より緩い** (実物は必ず outcome を返す) ため、`None` fallback を置かない方針では `AttributeError` になる。spy を**実物と同じ形の outcome を返す fake** に直す ([[test-fixtures-from-real-transcripts]])。`calls` と activity のアサーションは不変、`"再試行" in out` も新文言の接頭辞で成立する |
| `tests/plugin/test_reconcile.py::test_reconcile_resolution_holds_the_dependency_locks` (`:473`) | `acquired == sorted({"rsi_pullback", "rsi"})` — **取得した lock 名の列を完全一致**で pin | **書き換え** (v1.5、実装プランの着手前検証で実測)。§3.3.3 の 3 箇所目 (pin 破れの巻き戻し) が `_plugin_lock` を 1 本増やすため、末尾に巻き戻し用の `"rsi_pullback"` が付く。この pin の主旨 (**解決が依存 lock の内側であること**) は不変で、期待値を `[*sorted({"rsi_pullback", "rsi"}), "rsi_pullback"]` に更新するだけ。**同ファイルの他のテストは不変** |

**`None` を返す spy の全数確認 (v1.4)**: `retry_approval` / `approve_candidate` を差し替えているテストは
`grep -rn 'setattr(.*\(retry_approval\|approve_candidate\)'` で 2 件のみ —
`tests/test_commands.py:558` (上記、書き換え対象) と `tests/plugin/test_switch_journal.py:214` (`_boom`、
**例外を送出する fake** なので戻り値契約に依存しない)。
`tests/plugin/test_switch_journal.py:83` の lambda は `None` を返すが、**呼び出し元は reconcile** であり
reconcile は戻り値を無視する契約 (§3.5) なので**不変**。

**不変 (1 本ずつ確認した根拠付き)**

| テスト | 何を見ているか | 不変である根拠 |
|---|---|---|
| `tests/test_commands.py:569` (未配線) | `"未配線" in out` | 未配線の早期 return は変えない |
| `tests/test_commands.py:127-157` (`test_approve_plugin_kind_reports_actual_outcome_not_always_approved`) | `out != f"approval #{id} approved"` / `"pending" in out` | **v1.6 で `approve` ハンドラを変更するが、このテストは無改変で緑のまま。** 根拠: 候補欠損は `still_pending`(`status="pending"`) を返すので、新文言は `approval #<id> は今回の操作では承認されませんでした (status=pending): approved になりませんでした (reason=candidate_missing)` になり、**`"pending" in out` は `status=pending` で成立**、`out != "approval #<id> approved"` も成立する。**接頭辞に `(status=...)` を置いたのはこの互換のためでもある** (§3.6.3) |
| `tests/test_commands.py:113-125` (`test_approve`) | `"approved" in out` / DB が `approved` / activity | **非 plugin kind** (`kind="tech_plugin"`) なので `approve_candidate` を通らない。§3.6.4 の 1 行目 |
| `tests/test_commands.py:187-201` (`test_approve_nonexistent`) | `"存在しません" in out` | `SELECT kind` が `None` の行は plugin 枝に入らないので、`approve_candidate` の `ValueError("approval N not found")` には到達しない。§3.6.4 の 2 行目 |
| `tests/test_commands.py:599 / :615 / :637 / :653 / :681 / :698 / :714 / :732 / :750 / :772 / :780` (`approval <id>` の詳細表示 11 本) | `approval #<id>` の詳細出力 | `approval list` の dispatch 条件は `args[0] == "list"` で、`isdigit()` 分岐と衝突しない (§3.5)。`approval 999` (`:780`) も不変 |
| `tests/loops/test_floor_leak_guard.py:135` | `approval <id>` の詳細に holdout が出る / 漏れない | 同上。`approval list` は数値を出さない (AC-13) |
| `tests/plugin/test_switch_paths.py:433` / `:461` (`snapshot_invalid` / `hash_mismatch` の留置) | `row["status"]` (DB) と `outcome.outcome` / `outcome.reason` | **期待値は不変**。**T14 (v1.8) が `assert outcome.status == "pending"` を 1 行「追加」するだけ** (2 周目ローカル LLM T2-01 — `status` を `"approved"` に潰す変異が SURVIVED する) |
| `tests/plugin/test_switch_paths.py:367-397` (`approve_raises_unresolved_journal_error_for_different_approval_id`) | `pytest.raises(switch.UnresolvedJournalError)` | **例外型も送出条件も変えない** (変えるのは CLI の捕捉側だけ) |
| `tests/plugin/test_switch_paths.py:1195` (`bless_raises_unresolved_journal_error_when_open_journal_exists`) | 同上 | 同上 |
| `tests/plugin/test_materialize_retire.py:70` | `pytest.raises(switch.UnresolvedJournalError)` (retire) | `retire_plugin` は本束では 1 行も変えない |
| `tests/plugin/test_materialize_retire.py:236` | legacy plain → retire → `approval retry` の E2E | retire 後は journal 無し = 素の新規経路 |
| `tests/plugin/test_switch_paths.py:770 / :807 / :1023 / :1077` (0d の `switched` 系 4 本) | 再検証・候補からの再作成・tamper 検出 | ヘルパ `_simulate_crash_after_switch_before_decide` (`:735-767`) は **`switch_live` 完了後**に止めるので live は `new_target` = 分類 `switched` = 0d-2a (現行と同じ経路) |
| `tests/plugin/test_switch_paths.py:635` (`switch_live_runs_after_switched_phase_is_committed`) | journal-first の write-ahead 不変条件 | 順序は変えない (§1 非スコープ) |
| `tests/plugin/test_switch_paths.py:677` / `:1119` / `:1160` | `recorded` からの retry / `_close_own_unfinished_journal_if_any` の 2 経路 | `phase != 'switched'`。1 本化しても非 switched 行の扱いは同じ |
| `tests/plugin/test_switch_paths.py:1583 / :1604 / :1635` | `_plugin_locks` の sorted / unique / 依存集合 | 巻き戻しは 1 名のみ `_plugin_lock` を取るので順序規約に触れない |
| `tests/plugin/test_switch_journal.py:238` | reconcile の `absent` disjunct 2 | 分類器がこの条件を逐語で保つ (§3.1) |
| `tests/plugin/test_switch_journal.py:321-350` | `force_revert_op_id` の switched live 除去・復元 | 公開シグネチャと意味論を変えない。lock と行の再取得を足すだけ (AC-9c が明示的に守る) |
| `tests/plugin/test_reconcile.py:382 / :423` | reconcile の `switched` 2 枝 (pin 破れ → revert / 健全 → decided) | 載せ替えは挙動不変。lock と再検証を足しても、競合が無い単一プロセスのテストでは再取得結果が同じ |
| ~~`tests/plugin/test_reconcile.py:443`~~ | ~~`_unresolved_after_switch` が依存 lock を握ること~~ | **v1.5 で「不変」から「書き換え」へ移した** (上表)。主旨 (解決が依存 lock の内側) は不変だが、`acquired` の**完全一致**の期待値が 1 本増える |
| `tests/fixtures/wiring_envs.py:327` / `tests/fixtures/test_wiring_envs.py:212-236` | `stage_switched_journal` (live symlink を `new_target` へ差し替えてから `switched`) | 作るのは分類 `switched` の行なので 0d-2a / reconcile の既存枝 |
| `tests/test_service_app.py:3368 / :3467 / :3486 / :3513 / :3537` | `build_app` が reconcile → sweep → expire の順に呼ぶこと / 例外分離 | 呼び出し順・引数・例外方針を変えない |
| `tests/store/test_plugin_switch_journal.py` | store 層の `insert` / `set_phase` ほか | **`journal_store.set_phase` に手を入れない** (ガードは `_advance_to_decided` / `_finalize_decision` 側、§3.2) |
| `tests/plugin/test_indicator_initial_set.py:866-870` (`test_runbook_post_gate_failure_converges_via_approval_retry` の手順 5 = 2 回目の bless) | 同一候補の再 bless が成功し approval 行が 1 本増えること | **不変。かつ `switch_required=0` / `recorded` → `_finalize_decision` の正規経路を実際に踏む唯一の既存テスト** (probe `test_Q3_...` で確認) — §3.2 のガードを「常に `switched`」と誤実装すると**この既存テストが red になる** (AC-16b の二重の網)。**ただしこのテストは §7.1 の書き換え対象 2 本のうちの 1 本でもある**ので、書き換え後もこの手順を残すこと |

### 7.2 runbook の改訂 (`docs/operations/indicator-initial-set-deploy-2026-09-19.md`)

| 箇所 | 現状 | 改訂 |
|---|---|---|
| L56-57 / L108-127 | 「(B) では Python traceback が出る」 | **rc=1 + `エラー: ` の 1 行**に差し替え (AC-10) |
| L146-153 の phase 別表 | `switched` 行 = 「journal 終端・approval は `approved` だが**配備されない**」「手順 5 の再 bless が**必須**」 | **`switched` 行を「retry で配備完了」に改める**。再 bless は**不要**になる (`foreign` のときだけ人間判断) |
| L155-164 | `[retry-switched-approves-without-deploy]` の既知の観測事項としての説明 | **削除** (本束で解消)。代わりに「`foreign` は自動収束しない」を残す |
| **L167-169** (v1.1 で追加、r1 Important 4) | 「いずれの phase でも、**手順 5 (もう一度 bless する) を必ず実行する**」「`switched` では**必須の配備手順**になる」 | **改訂**。本束の後は `switched` でも `approval retry` が配備まで完了するので、手順 5 は**どの phase でも確認 (no-op)** になる。旧手順のままだと不要な再 bless を要求し、**approval 行を 1 本無駄に増やす** (同ファイル「共通の規則」の表が自認している副作用)。「`foreign` (live が第三者に触られている) のときだけ人間が判断する」に置き換える |
| 「approval id の入手」節 | 「同じ bless をもう一度実行して例外文言から読む」「`sqlite3 -readonly` で見る」 | **`afx> approval list` を第一手**に差し替え (例外文言と直接 SQL は代替手段として残す) |
| **「plugin 名が凍ったとき」(v1.7 で新設)** | 記述なし | **1 節を足す**: `bless` / `retire` / 別 approval の `approve` が `UnresolvedJournalError` で拒否されたら、**`approval list` → `approval retry <approval_id>`**。retry は (i) 切替が途中で止まった行、(ii) **再開の前提 (`switch_required`) が resume 時点で崩れた行** (§3.2、第三者が live を触った場合) のどちらも 1 回で収束させる。**起動時 reconcile では解けない** — 非 `switched` 行は飛ばす仕様なので、サービスを再起動しても凍結は解けない。**`foreign` (live が第三者に触られた `switched` 行) のときだけ人間が判断する** |
| **「版 dir の中身が候補と合わないとき」(v1.8 で新設)** | 記述なし | **1 節を足す**: `approve` / `approval retry` が `approved になりませんでした (reason=reverify_failed)` を返す、または `bless` が `エラー: ... content_hash mismatch ...` で rc=1 になったら、**`plugins/.versions/<name>/<artifact_hash>/` の中身が候補と食い違っている** (第三者による in-place 編集の疑い)。**機械は自動で作り直さない** (§3.7 の裁定)。人間が (i) 版 dir の内容を確認し、(ii) 壊れていれば**その版 dir を消して** `approval retry` を打つ (`create_version_dir` が候補から作り直す)。bless 経路では未終端行が残るので **`approval list` → `approval retry` / `reject`** で先に収束させる |
| L162-165 (`preparing` 等は再起動で終端しない / `switched` は reconcile が扱う) | 現状のまま正しい | **不変** (実コードの skip `switch.py:271-277` は変えない) |

---

## 8. 要裁定事項

なし (§0 の R1〜R8 と、**§0 の R9 / R10 / R11 / R12 (2026-09-20 追加裁定)** で確定済み)。

**v1.7 の申告 1 点 (`[resume-stale-old-target-not-detected]`) は v1.8 で解消した** —
codex sol r5 #2 が同じ論点に「強い述語を採るべき、新たに壊れる正常系は見当たらない」と回答し、
**ユーザー裁定 R13 で 3 つ組の述語を採用した** (§3.2)。ticket は起票しない。
**v1.7 の残余 1 (`[switch-not-required-skips-hash-verify]`) も R14 で閉じる** (§3.7)。

**v1.7 で既存テストの書き換えは増えない (確認した)**: T11 は「前提が崩れていない再開」の挙動を
1 バイトも変えない (AC-16c-3 が回帰防止として pin する) ので
`tests/plugin/test_switch_paths.py:677 / :1119 / :1160` (`recorded` からの retry) は不変。
T12 は **CLI の `_plugin_retire` の失敗経路を踏む既存テストが 1 本も無い**
(`grep -rn "_plugin_retire\|\"retire\"" tests/` = 0 件) ため不変。**v1.8 でも増えない (確認した)**: R13 は「前提が崩れていない再開」を変えない。R14 は `switch_required=1` の枝を 1 行も変えないので既存 pin `tests/plugin/test_switch_paths.py:569` / `:1401` (`RuntimeError`) はそのまま、`switch_required=0` の正常系 (`test_runbook_post_gate_failure_converges_via_approval_retry` 手順 5 / AC-16b) は版 dir が候補と一致するので照合を通る。`_advance_to_decided` の戻り値変更は、直接呼ぶ唯一の既存テスト `tests/plugin/test_switch_ops_hardening.py:513` が戻り値を使っていないので無影響。**§7.1 の書き換えは 4 本のまま。** **T14 (v1.8) が `tests/plugin/test_switch_paths.py` の 2 本に pin を「追加」するのは、既存の期待値を 1 つも変えないので書き換えに数えない** (AC-15 の注)。

起草中に上がった 1 点 (`tests/test_commands.py:541` の戻り文字列アサーションが §3.5 で壊れないか) は
**現物を読んで解消した** — §3.5 の共通接頭辞により既存アサーションは通る (§7.1)。
**書き換える既存テストは §7.1 の 4 本 (v1.6a 訂正)** —
`test_runbook_post_gate_failure_converges_via_approval_retry` (旧文言との完全一致 + docstring の phase 別表)、
`test_runbook_cli_bless_after_post_gate_failure_raises_traceback` (それ自身が書き換えを指示している)、
`tests/test_commands.py:541` (`test_approval_retry_dispatches_to_switch_retry_approval` — `None` を返す spy が
実物より緩いため実物と同じ outcome を返す fake に直す、r4 I2)、
`tests/plugin/test_reconcile.py::test_reconcile_resolution_holds_the_dependency_locks` (`acquired` の完全一致 pin に
巻き戻し用の 1 本が増える、実装プランの着手前検証)。
v1.1 時点は「1 本」(r2 Minor 1 で「2 本」に訂正)、v1.4/v1.5 でさらに「3 本」→「4 本」に訂正され (§1 は v1.5 で
既に 4 本に同期済み)、本節だけ「2 本」のまま取り残されていた — **正は 4 本** (§1 / §7.1 と同期)。

なお **R7 (件 4 = 退役の既定)** は別束の設計時に改めて伺う — 本束では扱わない。

---

### 8.1 設計レビュー r1 の処置 (**v1.2 注**: 本表中の AC-9b は v1.2 で 9b-i / 9b-ii / 9b-iii に、AC-16 は 16a / 16b に分割した) (codex sol、`tmp/design-switch-ops/codex-design-r1.md`、C1 / I4 / M0)

**5 件とも採用** (ユーザー裁定 2026-09-19)。sol は全件「未検証 (静的読解)」と明記していたので、
**5 件とも実コードで事実確認し、2 件は probe で裏を取った**。

| # | 指摘 | 事実確認の結果 | 処置 |
|---|---|---|---|
| C1 | reconcile が lock 外で読んだ行/live で巻き戻すと、別プロセスの retry 完遂後に「approved だが未配備」を再生産する | **再現した** (`probe/test_probe_r1.py::test_P2_...`: competitor 完遂後に stale row で `_revert_one` → live 消失・approval approved のまま) | §3.3 を全面改稿。R5 を「lock + **lock 内での行の再取得と分類の再確認**」へ。IV-6 を書き直し、AC-9b (barrier 競合テスト) を新設 |
| I1 | `force_revert_op_id` 分岐の `_revert_one` が lock 対象から漏れ、書き換え箇所は 3 | **そのとおり** (`switch.py:174`。grep で `_revert_one` の呼び出し元は reconcile 内 3・reconcile 外 3 の計 6) | §3.3.3 を 3 箇所の表に訂正。force revert は「行の再取得」まで適用し、**分類の一致は求めない** (phase 無視の割込という既存の意味論を保つ)。§4 に「live を書き換える全経路」の表を新設 (reconcile 外 3 + expire + retire + materialize も現状の事実として記録)。AC-9c |
| I2 | `op_id = None` を落としても `ValueError` にならない (advance は全スキップ、`_finalize_decision` が `set_phase` で `reverted → decided` を直接書く) | **そのとおり** (`probe/test_probe_r1.py::test_P1_...`: 例外なし / 行 1 本 / `decided` / 配備は成功) | §3.2 の根拠を訂正し、必須理由を「停止行を監査記録として残す」に。AC-6 を「行数 2・旧行 `reverted`・新 `op_id` が `decided`」の観測へ書き直し。**追加で `_finalize_decision` の phase ガードを採用** (`set_phase` の呼び出し元 3 箇所を全数確認し、単調性 API を迂回する 1 箇所にだけ置く。store 層には置かない)。AC-16 |
| I3 | `args == ["list"]` では `approval list <n>` が到達不能、`<n>` の観測も無い | **そのとおり** (`commands.py:62-75` の parse) | §3.5 に dispatch 条件と `<n>` の扱いの表を新設 (既定 20 / 上限 200 / 0・負数・非数値は `usage:`)。AC-12a/b/c |
| I4 | 書き換える既存テストは 1 本でなく 2 本 (`test_runbook_post_gate_failure_converges_via_approval_retry` が旧文言と完全一致)、runbook L167-169 も改訂対象 | **そのとおり** (`tests/plugin/test_indicator_initial_set.py:854-855` が `==`、runbook L167-169 が「再 bless 必須」) | §7.1 を **grep 全数から作り直し** (完全一致か部分一致かを 1 本ずつ確認)。§7.2 に L167-169 を追加。AC-15 に同ファイルを明示 |

### 8.2 設計レビュー r2 の処置 (codex sol、`tmp/design-switch-ops/codex-design-r2.md`、C0 / I4 / M1)

**5 件とも採用** (ユーザー裁定 2026-09-19)。sol は全件「未検証 (静的読解)」なので、
**4 件を probe (`tmp/design-switch-ops/probe/test_probe_r2.py`、`4 passed`) で裏取りした**。

| # | 指摘 | 事実確認の結果 | 処置 |
|---|---|---|---|
| I1 | AC-6 の変異終点がガード込みの最終形と矛盾 | **そのとおり**。さらに probe で**ガードの置き場所の差**を実測 — `_finalize_decision` に置くと `switch_live` が先に走り「approval `pending` / live だけ新 target」が残り、**次回 reconcile も拾わない** (行が終端で `list_non_terminal` に載らない)。`_advance_to_decided` の入口に置くと **FS 効果ゼロ**で止まる | §3.2 に「ガードを置く位置」節を新設し **2 段構え**を採用 (入口 = 主防御、`_finalize_decision` = 0d-2a 経路の唯一の防御 + 多層)。AC-6 を最終形の終点に書き直し、主契約 (2 行観測) は残した |
| I2 | AC-9b は片側変異を殺せない (競合者が両方変えるため冗長) | **そのとおり**。probe で片側ケースの構成可能性を確認 — (ii) phase 同じ / live だけ変化 は構成できる、(iii) 分類同じ / phase だけ変化 も構成できるが、**その実害は「`switch_reverted` の二重記録と終端行への書込」であって FS も approval も壊れない** (`_revert_one` は live が既に旧状態なら FS no-op) | AC-9b を **i / ii / iii の 3 本**に分割。(iii) については「手順 2 は FS の安全ではなく**終端行を不変の監査記録として保つ**ための要件」と位置づけを明示 (冗長という指摘への正直な回答) |
| I3 | AC-16 が `switch_required=0` の正規 `_finalize_decision` 経路を観測していない | **そのとおり、かつ経路は実在する**。probe で `_finalize_decision` 到達時の `(op_id, phase, switch_required)` = `[(1,'switched',1), (2,'recorded',0)]` を実測。到達条件 = **live が既に同じ `artifact_hash` を指す状態での再 bless / 再 approve** (`switch_required = not (old_kind=='symlink' and old_target==new_target)`、`:1553` / `:1888`) — runbook 手順 5 が毎回通る | AC-16b を新設 (E2E + 「常に `switched`」誤実装の killer)。ガードの `recorded` 側は**必要**と確定。§7.1 に、既存テスト `:866-870` がこの経路を踏む唯一の既存テストであることを記録 |
| I4 | retry の結果分類が lock の外にあり、後続の正規配備を IV-3 違反と誤報しうる | **そのとおり** (`retry_approval` の `_plugin_locks` は return 時に解放済み、`switch.py:1642-1654`) | §3.5 を **lock 内 outcome 方式**へ全面変更 (`approve_candidate` / `retry_approval` が `outcome` / `op_id` / `target` / `reason` を返し、シェルは写すだけ)。「⚠ live が一致しません」は**廃止**。IV-3 に「approved になる**瞬間**の条件」と時点を明記。§3.1 の「`commands.py` から import」要件を**削除**。AC-14a/b/c。戻り値の後方互換は呼び出し元 4 + テスト 30 箇所あまりを全数確認 (すべて戻り値を使っていない文) |
| M1 | 書き換えるテスト本数が §1 / §8 と §7.1 で食い違う | **そのとおり** (§1 と §8 に v1.0 の「1 本」が残っていた) | 2 本へ統一。同種の取り残しを全数 grep で確認し、他に「2 箇所」(→ 3 箇所)・「AC-15」の参照ずれは残っていないことを確認した |

### 8.3 設計レビュー r3 の処置 (codex terra、`tmp/design-switch-ops/codex-design-r3.md`、C0 / I1 / M0)

terra は v1.2 の改訂箇所に限定して静的読解し、**2 段 phase ガードと正規再開経路の矛盾 / `switch_required=0` 経路の遮断 /
0d-2c 後の `op_id`・rollback の持越し / AC-6・AC-9b-i/ii/iii・AC-14b・AC-16b の相互参照漏れは
「見当たらない」**と明記した (これらは v1.1 → v1.2 の主要な是正箇所なので、収束の確認として記録する)。

| # | 指摘 | 事実確認の結果 | 処置 |
|---|---|---|---|
| I1 | lock 内 outcome の戻り値だけでは文言の全分岐を作れない — (a) `already_decided` / `invalidated` が要求する `status` がフィールド表に無く、lock 外の再読は同節が禁じている (b) 「approval 行が読めない」文言は outcome 列挙にも `return` 地点表にも無く、現実装は `return` ではなく `ValueError` を送出する (`switch.py:1378-1381`) | **両方そのとおり** (実コードで確認 — `:1378-1381` は `row is None` で `raise ValueError(f"approval {approval_id} not found")`)。v1.2 の文言表は、戻り値に無い情報を 2 行で要求していた | (a) **`status` をフィールドに追加** (lock 内で読んだ値。`already_decided` は `:1399` の読み、`invalidated` は `apply_decision` 直後の値)。(b) **専用文言を削除し、送出契約に統一** (`approval_not_found` outcome は新設しない — `approve` ハンドラ・`reject_candidate` も ID 不存在を例外で扱っており作法が揃う)。outcome 列挙 / `return` 地点表 / 例外の一覧 / 文言表 / AC-14a をこの形に揃えた。**あわせて文言表の全行について「その値が outcome のどのフィールドから来るか」の突き合わせ表を §3.5 に新設**し、全行が outcome だけで組み立てられることを確認した。**この突き合わせの副産物として、既存テスト `tests/test_commands.py:541` の spy が `None` を返すため、シェルに `None` / 未知 outcome の fallback が必要**であることが判明したので、文言表に 1 行追加した (無いと既存テストが `AttributeError` で red) (`#N` はシェルが自分で受け取った引数、`M` のような曖昧な記法は `<op_id>` に修正) |

### 8.4 設計レビュー r4 の処置 (codex terra、`tmp/design-switch-ops/codex-design-r4.md`、C0 / I3 / M1)

**4 件とも採用**。いずれも契約の記述の精度に関する指摘で、設計の骨格 (分類器 / 案 C / 2 段ガード / lock 内 outcome) は動いていない。

| # | 指摘 | 事実確認の結果 | 処置 |
|---|---|---|---|
| I1 | `invalidated` の `status` は「lock 内で読んだ値」ではなくリテラルで、出所契約と記述が一致しない | **そのとおり** (`switch.py:1397-1417` — lock 内の再読は非 pending 判定の `:1398-1401` だけ) | `status` の定義を「**lock の内側で確定した値** = (a) read か (b) 同じ lock 内で成功した `apply_decision` の結果」に精密化。`return` 地点表の**全行に出所 (read / decision 結果) を明記**。「lock 外で読み直さない」は不変 |
| I2 | `None` / 未知 outcome の fallback が、本体の `return` 漏れを普通の応答に化けさせる | **そのとおり**。本束が直そうとしている「表示が実態と食い違う」を新しい場所で再生産する | **方針変更 — fallback を撤回**。シェルは既知 enum 以外を文言にせず fail loud。`tests/test_commands.py:541` の spy は「実物より緩い fake」なので**実物と同じ outcome を返すよう書き換える** (§7.1、**書き換え 2 本 → 3 本**。→ **v1.5 で 4 本**)。**AC-14d を新設** (AST で bare `return` / `return None` が無いことの検査 + 全 `return` 地点を通すテストが outcome 型と enum 値を assert + 未知/`None` が文言にならないこと)。`None` を返す spy の全数確認も §7.1 に記録 |
| I3 | approval 不在の `ValueError` の捕捉先が実コードと違う (包括 `except Exception` ではなく先行する `except (ValueError, KeyError)`、表示に `_HELP` が付く) | **そのとおり** (`commands.py:292-295` — `except (ValueError, KeyError)` は `f"エラー: {...}\n{_HELP}"` を返す) | §3.5 の記述を訂正し、**例外 → `except` → 戻り文字列の対応表**を新設 (`ValueError` / `UnresolvedJournalError` / `RuntimeError` / `OSError` の 5 行)。AC-14a を**実際の戻り文字列** (`エラー: approval N not found` + 改行 + `_HELP`) に合わせた。**retry だけ別扱いの 1 行契約にはしない** (現行の表示を変えない) |
| M1 | AC-14a の「outcome 6 種」が列挙 (7 種) と不一致 | **そのとおり** | 「**outcome 7 種 / 文言カテゴリ 6 行**」(`already_decided` と `invalidated` は 1 行に併記) と明記。fallback 行は I2 で削除 |

### 8.5 2 周目 `/code-review high` の処置 (v1.7、`tmp/review-20260920-soh/r2/code-review.md`)

`main..switch-ops-hardening` 全体に対する 10 件のうち、**本束で是正するのは #1 と #5 の 2 件**
(2026-09-20 ユーザー裁定)。#1 は**指揮者側の probe で再現を実測**した
(`tmp/review-20260920-soh/r2/cr1-probe.md`、`tmp/review-20260920-soh/r2/cr1-probe/test_probe_cr1.py` = `4 passed`)。

| # | 指摘 | 事実確認の結果 | 処置 |
|---|---|---|---|
| #1 | `_finalize_decision` の phase ガードが行の**作成時**の `switch_required` を読むため、非 `switched` phase で止まった行を再開すると、その回に再計算された値と食い違って approve / retry が永久に詰まる | **再現した (Important)**。停止 phase `preparing` / `versioned` / `recorded` の 3 通りとも詰まり、reconcile・expire・再起動のいずれでも解けない。`reject` だけが抜け道で、しかも live は第三者の状態のまま残る。**逆向き (保存 0 / 再計算 1) は `advance_switch_journal` の既存ガードで詰まる別経路**で、これは本束以前からの欠陥。なお**本束以前の挙動は「正しく finalize できていた」のではなく fail open** (第三者が置いた symlink の中身を無検証で approved にしていた) — **ガードを戻す方向の是正は採らない** | **案 3 を採用** (§0 R11)。§3.2 に「#### 再開の前提が崩れていたら…」を新設 — 0d の**全分岐表**で判定を置く 2 箇所 (plain 分岐の手前 / `switch_required` 再計算の直後) を特定し、`_close_own_unfinished_journal_if_any` に 1 本化、outcome は既存の `deployed_after_rollback` に合流、activity に専用イベント。§3.2 のクラッシュ点表に T11-B の段を追加。§3.5 の `rolled_back_op_id` の契機を 2 つに。§4 の全経路表に「呼び出し元は 5 箇所のまま」を追記。§5 に残余 2 件。**AC-16c-1〜6 を新設** |
| #5 | bless に足した「次の一手」が `_plugin_retire` の同型ハンドラ (`cli.py:628`) に無い — 同じ原因に違う案内 | **そのとおり**。`retire_plugin` の例外文言は `op_id=` のみで **`approval_id=` を含まない** (`switch.py:1795-1798`) ため、案内の第一手が `approval list` であることに意味がある | §3.4 に retire の行と文言を追加 (**既存の 1 節を 2 節に割るだけで捕捉集合は不変**)。**AC-18 を新設** (§0 R12) |
| #2 (`reject_candidate` が `classify_live` を通らない) | 既知 | 既に ticket `[reject-revert-without-live-classification]` (IV-6 の例外 2、v1.6a)。**本束では直さない** |
| #3 / #4 / #6 / #7 / #8 / #9 / #10 | compare-and-set の共通化 / `except ValueError` の広さ / outcome 構築のコピペ / `status` の Literal 化 / `approvals.pending` の再利用 / `payload_json` パースの重複 / 冗長な DB 読み | いずれも altitude・reuse 系で**正しさの risk は無い** (レビュアー自身の要約もそう述べている) | **本束では扱わない** (2026-09-20 ユーザー裁定 = 採用は #1 と #5 のみ) |

### 8.6 設計レビュー r5 の処置 (v1.8、codex sol、`tmp/review-20260920-soh/r2/design/codex-out.md`、C0 / I5)

v1.7 の T11 / T12 に限定した設計レビュー。一次トリアージは
`tmp/review-20260920-soh/r2/design/codex-triage.md` (**確定 4 / 誤検知 1**)。

| # | 指摘 | 事実確認の結果 | 処置 |
|---|---|---|---|
| #1 | activity 記録が失敗すると食い違った journal を閉じられない | **誤検知**。`src/agentic_fx/activity.py:32-65` の `ActivityLog.write` は **「例外を送出しない」契約が明文化**されており (docstring に N1 / N2 の是正履歴)、整形処理も含めて `try/except Exception` で全て捕捉し、失敗時は技術ログへ warning するだけ。呼び出し元 (`_revert_one` / T11 の判定) が依存する「`activity.write` は投げない」は**既存の不変条件として現物に存在する**。codex は材料に `activity.py` を含めていなかったため見落とした | **対応不要**。本表に判定と根拠を記録する (再提起されたときの参照点) |
| #2 | 判定述語を `(switch_required, old_kind, old_target)` に強めるべき | **確定 (技術的根拠あり)**。`old_target` は監査情報ではなく `_revert_one` の補償データ。v1.7 は同じ drift を「既知の残余 2」として認識した上で R11 の範囲外としていたが、codex は**指揮者が投げた問い 4 への回答**として「強い述語を採るべき、新たに壊れる正常系は見当たらない」と判定 | **採用 (ユーザー裁定 R13)**。§3.2 の述語を 3 つ組に。**副産物として判定が 1 箇所に畳めた** (plain は `old_kind` の不一致として自動的に拾われるので、v1.7 の T11-A 専用分岐が不要になった)。`old_target` の保存形式を現物で確認し**正規化不要**を明記。AC-16c-1〜7。ticket は起票しない |
| #3 | T11 と同時に hash 再照合を入れないと fail-open を再導入する | **確定**。v1.7 の「既存の穴に戻るだけ」という評価は**変種 (a) に限っては不正確** — **現行 HEAD (T11 前) は変種 (a) を `ValueError` で遮断しており到達不能**、T11 はそれを**到達可能な `approved` 経路に変える**。比較対象を「本束以前」ではなく「現行 HEAD」に取るのが正しい | **採用 (ユーザー裁定 R14)**。**§3.7 を新設** — 照合を `if switch_required:` の外へ出して必ず通す / 処置は収束可能性で分岐 / **修復はしない (裁定の文言どおり pending 留置)** / outcome は既存 `reverify_failed` に合流 / bless への波及と残余。**IV-7 を新設**。AC-19a〜d。ticket は起票しない |
| #4 | 巻き戻しの commit と新 journal 行の作成の間のクラッシュ収束が AC で固定されていない | **確定 (テストカバレッジの穴)**。§3.2 のクラッシュ点表は「`R` の後・`S3` の前」行でナラティブに説明しており主張自体は正しい (`get_open_by_name` が `None` → 素の新規経路) が、**それを実際に通す AC が無かった** | **採用**。**AC-16c-7 を新設** (`begin_switch_journal` を 1 回だけ失敗させ、2 回目の retry で計 2 行・`approved`・**今回の outcome は `deployed`** まで観測する) |
| #5 | AC の phase 行列が逆向き (c) と plain で `recorded` 固定になっている | **確定**。AC-16c-1 は 3 phase を明示しているのに AC-16c-2 / AC-16c-6 は `recorded` の 1 通りだけで、**実装が `phase == "recorded"` のときだけ判定する退化を殺せない** | **採用**。**AC-16c-2 / AC-16c-3 / AC-16c-6 を 3 phase parametrize に広げた** (AC-16c-3 は回帰防止なので同じく 3 通りで押さえる) |

## 9. 変更履歴

| 日付 | 版 | 変更 | 理由 | commit |
|---|---|---|---|---|
| 2026-10-18 | v1.10 | plugin deploy ops 設計書への参照を v1.1 に更新 | 参照更新のみ | |
| 2026-10-16 | v1.9 | plugin deploy ops spec を normative reference とし、R6 と live 書換え全経路表を disable / rollback / `retire_plain` 契約へ接続 | deployed plugin の disable / rollback / retire / revoke を統合するため | |
| 2026-09-20 | v1.8c | **2 周目やり直し `/code-review high` r2b (`tmp/review-20260920-soh/r2b/code-review.md`、5 件) の処置を記録**: **#1・#2 = 既知**、ticket **[cli-bless-runtime-error-traceback]** の範囲 (本束では対処しない) / **#5 = R14 の意図どおりの設計** (誤検知ではなく仕様確認) / **#3・#4 を採用**し `b126dd2` で是正済み — **#3**: `bless_candidate` の `switch_required=0` 枝 (`_advance_to_decided` が `False` を返したとき) の `RuntimeError` 文言が `after switch` (切替後) と言っていたのは事実と不一致 (`switch_live` を一度も呼んでいない) だったので「版 dir の content_hash mismatch」に訂正 (`content_hash mismatch` 部分文字列の既存 pin (AC-19d) は維持、`switch_required=1` 側の文言・pin は無改変) / **#4**: `cli.py` の `_plugin_bless` / `_plugin_retire` に重複していた収束手順案内2行を `_UNRESOLVED_JOURNAL_RECOVERY_HINT` 定数へ切り出し。**加えて codex sol r2b の設計レビューは C0/I0/M0** (確定なし)。§3.7.3 に文言の決めを追記 (この行) / 本是正の pin (`tests/plugin/test_switch_ops_hardening.py::test_ac19d_*` への assert 追加) と `_UNRESOLVED_JOURNAL_RECOVERY_HINT` 直上コメントの `T6`→`T6 / T12` 訂正は本 commit と同時に別 commit で追加 | ユーザー裁定 (**#3・#4 は維持**) を受けた記録是正。是正コード自体は `b126dd2` (別セッションによる先行実装、TDD・変異確認なしのため本束で pin と手戻し確認を補完) | `b126dd2` |
| 2026-09-20 | v1.8b | **T11 (`4df5207`) / T13 (`cd792f5`) 実装時の実測で判明した設計記述の誤りを訂正** (docs のみ、実装は変更なし): **(1)** §3.7.1 / §0 R14 — `history_git.record_version` は switch_required に関係なく毎回、版 dir の実ファイルを候補の `(content_hash, artifact_hash)` と独立に照合しており (`history_git.py:135-138` / `:161-172`)、「`switch_required=0` は無検証で approved」は過大。**R14 (`_version_dir_hashes_ok`) が実際に塞ぐのは `record_version` の照合後〜`_finalize_decision` 前の TOCTOU の窓**だけ (多層防御として実装は残す) / **(2)** AC-19d — CLI は `_plugin_bless` の except が `RuntimeError` を捕らないため **traceback が出る** (rc=1 ではない)。訂正した観測は `bless_candidate` への直接呼び出しに絞り、CLI の rc=1 化は ticket **[cli-bless-runtime-error-traceback]** へ切り出し (本束の範囲外) / **(3)** AC-19e — 版 dir を直さずに `approval retry` すると `still_pending(reverify_failed)` にはならず、`_advance_to_decided` の switch_required=0 分岐に到達する前に `record_version` 自身が `HistoryGitError` を送出して残余行は非終端のまま残る。解除は「版 dir を直してから retry」または `reject` の 2 つ / **(4)** T11 変異表 (実装プラン T11-M11/M12) の killer を実測に合わせ訂正: M11 (3 つ組→`old_kind` のみ) の killer は `test_ac16c8_*` のみ、M12 (→`old_target` のみ) の killer は `test_ac16c6_*` のみ (プランが書いていた `test_ac16c1_*`/`test_ac16c2_*` は実測では red にならなかった)。M6 (`_close_own_unfinished_journal_if_any` の `conn.commit()` 削除) は T11 の再開判定経路では直後の `begin_switch_journal(commit=True)` に吸収されて等価、M9 (`bool()` を落とす) は sqlite の int 0/1 と Python の bool 比較が等価なため等価 — いずれも実測 (フルスイート + `-k ac16c`/`ac9d`) で確認 / **(5)** activity イベント `switch_resume_precondition_changed` の実フィールドを `stored=(…) now=(…) stored_switch_required=… recomputed=…` (`switch.py:1731-1738`) に訂正 (§3.2 本文・AC-16c-4)。**設計判断・実装は 1 つも変えない** (docs 訂正のみ) | 実装プラン T11/T13 の担当による着手前検証・実測報告 (worktree `tmp/wt/soh` HEAD `cd792f5` で全項目を現物照合)。M11/M12/M6/M9 は `tests/plugin/test_switch_ops_hardening.py -k ac16c` / `-k ac9d` を実際に走らせて再確認 | — |
| 2026-09-20 | v1.8a | **codex sol 設計レビュー r6 (C0 / I3 / M1) の docs 是正**: **#2 (確定、Important)** §3.7.2 の表と §5 の残余に「`switch_required=1` の `switched` 行の自動収束は無人 reconcile 経由に限り限定つき」を追記 — `reconcile_switch_journals` の `switched` 分岐は `_reverify_switched_journal` へ渡す前に `_unresolved_after_switch` (`:338-371`) を呼んでおり (`:291-292`)、そこが `IndicatorResolutionError` 以外の例外を出すと per-row `except Exception` (`:328-335`) が握って `_reverify_switched_journal` に到達しない (人間の直接 `approval retry` はこの前段を経由しないので影響しない)。処置 (`RuntimeError` のまま) は変えない / **#1 (設計済みの蒸し返しに近いが AC 網羅性は新規、Important)** bless の `recorded` 残余行が `approval retry` (→ `approve_candidate` の 0d、`existing_journal["approval_id"] == approval_id` は `kind` を見ない `:1567`) で解除できることを **AC-19e** として新設し §5 残余 5 に注記 / **#3 (Important、AC 網羅性)** **AC-16c-3** を `switch_required` の両方 (0 と 1) × 3 phase に明記 (§11-a の既存注と整合) / **#4 (Minor、file:line 誤citation)** `new_target` の算出は `:1335` ではなく `:1337`、`_reverify_switched_journal` の hash 照合呼び出しは `:1424-1426`、`approve_candidate` の `new_target` は `:1717` ではなく `:1700` に訂正。**§3.2 の「判定を置く位置」を r6 D の現物照合 (`new_target` は既に plain 分岐の前 `:1700` にあり、繰り上げ対象は `switch_required` の 1 行だけ) に合わせて書き換え** (v1.8 までは「2 行を繰り上げる」と誤記していた) | codex sol 設計レビュー r6 (`tmp/review-20260920-soh/r2/design-r6/codex-out.md`、一次トリアージ `codex-triage.md` = 確定 2 / 蒸し返し 1 (ただし AC 網羅性は新規) / 要確認 1 (プラン側で対応))。`switch.py:236-336` / `:338-371` / `:1290-1360` / `:1424-1426` / `:1567` / `:1632-1649` / `:1692-1719` / `:1816-1829` を現物で確認 | — |
| 2026-09-20 | v1.8 | **codex sol 設計レビュー r5 (C0 / I5) の確定 4 件を反映 + ユーザー裁定 2 点**: §0 に **R13 (判定述語を 3 つ組 `(switch_required, old_kind, old_target)` に強める)** と **R14 (版 dir の hash 再照合を切替の要否にかかわらず必ず通す)** (依頼文の R12 / R13 は v1.7 で R12 が埋まっているため **R13 / R14** に採番、理由を §0 に明記) / §3.2 の述語を 3 つ組へ書き換え、**`old_target` の保存形式を全経路で確認して「正規化しない」を明記**、**判定を 1 箇所 (plain 分岐より前) に統合** (v1.7 の T11-A は `old_kind` 不一致として自動的に拾われるので**不要になった**)、「既知の残余」2 件を**どちらも本束で閉じる**表に差し替え / **§3.7 を新設** (R14 — `create_version_dir` の冪等性が穴の機構であることの現物確認 / 照合は 1 本化・処置は収束可能性で分岐 (`switch_required=1` は現行どおり `RuntimeError`、`=0` は `_advance_to_decided` が `False` → 呼び出し元が行を閉じて `still_pending(reverify_failed)`) / **修復はしない** / `bless_candidate` への波及と残余 / `_reverify_switched_journal` と重複しないことの確認 / 正常系が落ちないことの根拠) / **IV-7 を新設** (approved の瞬間に版 dir の**中身**が候補と一致する) / §5 の残余を更新 (2 件を閉じ、bless の残余 1 件を追加) / **AC-16c-2 / -3 / -6 を 3 phase parametrize に拡張、AC-16c-7 (rollback commit と新行作成の間のクラッシュ) と AC-19a〜d を新設** (AC は 38 → 44 項目) / §7 変更ファイル表 / §7.2 runbook に「版 dir の中身が候補と合わないとき」/ §8 の申告 1 点を解消 + **v1.8 でも既存テストの書き換えが増えないことを全数確認** / §3.5 の `return` 地点表に **`_advance_to_decided` が `False`** の行を追加 (AC-14d の網羅性を保つ) / **AC-15 と §8 に「T14 の pin 追加は書き換えに数えない」の注** / **§8.6 新設** (codex #1 は誤検知 = `ActivityLog.write` は例外を送出しない契約 `activity.py:32-65`、判定と根拠を記録) | codex sol 設計レビュー r5 (`tmp/review-20260920-soh/r2/design/codex-out.md`、一次トリアージ `codex-triage.md` = 確定 4 / 誤検知 1) と 2026-09-20 ユーザー裁定 2 点。`version_store.py:78-86` / `switch.py:1288-1360` / `:1692-1700` / `activity.py:32-65` を現物で確認 | — |
| 2026-09-20 | v1.7 | **2 周目 `/code-review high` の #1 (probe で再現、Important) と #5 を是正する設計を追加**: §0 に **R11 / R12** / §3.2 に「**#### 再開の前提が崩れていたら巻き戻して新しい `op_id` で流し直す**」を新設 (0d の**全分岐表**・案 1/2/3 の比較と採用根拠・判定を置く 2 箇所 (T11-A = plain 分岐の手前 / T11-B = `switch_required` 再計算の直後)・`_close_own_unfinished_journal_if_any` への 1 本化 (戻り値 `None` → `int | None`)・outcome は既存 `deployed_after_rollback` に合流 (文言が事実と合うことを断片ごとに確認)・**reconcile は触らない**判断・**`bless_candidate` は再開経路を持たないので波及しない**ことの確認・既知の残余 2 件) / §3.2 のクラッシュ点表に T11-B の段 / §3.4 に retire の行と文言 (**節を割るだけで捕捉集合は不変**) / §3.5 の `rolled_back_op_id` の契機を 2 つに / §4 の全経路表に「`_revert_one` の呼び出し元は 5 箇所のまま」/ §5 に残余 4 件 / **AC-16c-1〜6 と AC-18 を新設** (AC は 31 → 38 項目) / AC-14d の但し書きの理由を「入れ子関数だから」に訂正 / §7 変更ファイル表 / §7.2 runbook に「plugin 名が凍ったとき」の節 / §8 に申告 1 点 (ticket `[resume-stale-old-target-not-detected]`) と「**既存テストの書き換えは 4 本のまま**」の確認 / **§8.5 新設** | 2 周目 `/code-review high` (`tmp/review-20260920-soh/r2/code-review.md`) の #1 / #5。**#1 は指揮者側の probe で再現を実測** (`tmp/review-20260920-soh/r2/cr1-probe.md`、probe 本体 `r2/cr1-probe/test_probe_cr1.py` = `4 passed`)。採用 = 案 3、是正範囲 = #1 と #5 のみ (2026-09-20 ユーザー裁定)。行番号は現物 `tmp/wt/soh` HEAD `b753dbd` と照合済 | — |
| 2026-09-20 | v1.6a | 1 周目 codex (terra/medium) の指摘 3 件を反映: **§8 の「書き換える既存テストは 2 本」が §1/§7.1 の現行「4 本」と食い違っていたのを訂正** (4 本の内訳を明記) / **IV-6 の「唯一の例外は `force_revert_op_id`」を訂正** — `reject_candidate` (`switch.py:1866-1875`) も lock 内で journal 行は読み直すが live の分類 (`classify_live`) はせずに `_revert_one` を呼ぶ既存経路であり、これも例外に数える (本束では直さず ticket 化) / **§4 全経路表の行番号を全数照合し訂正** (reconcile 3 箇所は T4 で生 `_revert_one` から `_revert_under_lock` 呼び出しへ変わっており旧番号のままだった。同様の drift が §3.3.3/§3.3.4/§3.3.5 にも残っているが本束のスコープ外 — 別途申告)。ticket `[reject-revert-without-live-classification]` は本 commit では起票しない (置き場候補 `.superpowers/sdd/plan10-plan/tickets.md` が `.gitignore:34` で除外され worktree にも存在しないため — 指揮者へ申告、テキストは報告に添付) | 2026-09-20 [switch-ops-hardening] 1 周目 codex (terra/medium)、`tmp/review-20260920-soh/r1/codex-triage.md`。実コード `switch.py` で全数照合 | — |
| 2026-09-19 | v1.0 | 初版 (設計案 v0.1 の全裁定 R1〜R8 を反映。分類器の契約表・クラッシュ点の全数表・二重実行の排他調査・既存テスト全数表・runbook 改訂表を追加) | `tmp/design-switch-ops/design.md` v0.1 のユーザー承認を受けた spec 化 | `66b4248` |
| 2026-09-20 | v1.6 | 段 0 (指揮者の変異スイープ) が報告した**設計判断 2 点**のユーザー裁定を反映: **(A) シェルの `approve <id>` も lock 内 `ApprovalOutcome` を文言に写す**形へ (§3.6 新設 / §3.5 末尾の「本束では変更しない」を撤回 / §1 スコープ / §7 変更ファイル表 / AC-17a〜AC-17d 新設 / §7.1 の該当行を「不変の根拠」付きで書き直し / §3.5 の後方互換「本体 4 箇所」→「本体 2 箇所 + テスト」と AC-14c を訂正)。文言生成は `_retry_outcome_text` を `_approval_outcome_text` に改名して共用し、接頭辞に `(status=...)` を置くことで**既存テストの追加書き換えを 0 本に抑えた**。**(B) 巻き戻しの `conn.commit()` を lock の内側で完了させることを明文化** (§3.3.2 手順 4 / IV-6 / **AC-9d 新設**)。`_revert_one` の呼び出し元 5 箇所を全数確認し、**本体コードの変更は不要**であることを記録。AC は 26 → 31 項目 | `tmp/review-20260920-soh/stage0.md` §3 (S0-54 / S0-55 / S0-75 が未 pin)・§6 (設計判断 2 点) の報告に対する 2026-09-20 ユーザー裁定。実コード `commands.py:86-117` / `switch.py` の `_revert_one` 呼び出し元 5 箇所で事実確認 | — |
| 2026-09-19 | v1.5 | 実装プランの着手前検証 (隔離環境での実測) で分かった 3 件を反映: **書き換える既存テストを 3 本 → 4 本**へ訂正 (`tests/plugin/test_reconcile.py::test_reconcile_resolution_holds_the_dependency_locks` が `acquired` の完全一致 pin なので §3.3.3 の 3 箇所目で lock が 1 本増えると red — §1 / §3.5 / §7.1 / AC-15 を同時に訂正し、§7.1 の「不変」表からも外した) / **AC-14d に「入れ子関数の本体には入らない走査」の但し書き** (`_close_own_unfinished_journal_if_any` の bare `return` を素朴な `ast.walk` が拾って偽 red になる) / **AC-5 の変異 killer を「絶対パスで張った symlink」に訂正** (dangling では `Path.resolve()` が非 strict で同じ文字列を返すため red にならない) / §3.3.3 の `force_revert` 行に「`foreign` な live も巻き戻し対象になる」帰結を記録 (着手前検証 D、設計変更なし) | 実装プラン v1.0 の「spec と食い違った点」3 件を指揮者裁定により全件プラン側の実測で採用 | — |
| 2026-09-19 | v1.4 | 設計レビュー r4 の 4 件を採用: `status` の出所を「lock 内で**確定**した値 (read / decision 結果)」に精密化し `return` 地点表の全行に明記 (I1) / **`None`・未知 outcome の fallback を撤回**し fail loud + **AC-14d (網羅性)** を新設、`tests/test_commands.py:541` の spy を書き換え対象に (書き換え 2 本 → **3 本**) (I2) / 例外 → `except` → 戻り文字列の対応表を新設し AC-14a を実文字列に (I3) / outcome 7 種・文言 6 行の訂正 (M1)。AC は 25 → 26 項目 | `tmp/design-switch-ops/codex-design-r4.md` (C0 / I3 / M1)。`commands.py:292-295` と `switch.py:1397-1417` を実コードで確認 | — |
| 2026-09-19 | v1.3 | 設計レビュー r3 (I1) を採用: outcome に **`status`** を追加し `already_decided` / `invalidated` の文言の出所を確定 / 「approval 行が読めない」の専用文言を**削除**し `ValueError` 送出契約へ統一 (outcome 列挙・`return` 地点表・例外一覧・文言表・AC-14a を同時に整合) / **文言 → outcome フィールドの突き合わせ表**を §3.5 に新設 (全 6 行を 1 行ずつ確認) | `tmp/design-switch-ops/codex-design-r3.md` (C0 / I1 / M0)。実コード `switch.py:1378-1381` で approval 不在時の送出を確認 | — |
| 2026-09-19 | v1.2 | 設計レビュー r2 の 5 件を全採用: phase ガードを **2 段構え**へ (入口 = FS より前、`_finalize_decision` = 0d-2a の唯一の防御) と AC-6 の終点訂正 (I1) / AC-9b を i・ii・iii に分割し (iii) の位置づけを明示 (I2) / `switch_required=0` の正規経路を AC-16b として E2E 化 (I3) / retry の結果報告を **lock 内 outcome 方式**へ、IV-3 に時点を明記、分類器の `commands.py` import 要件を削除 (I4) / 書き換えテスト本数を 2 本に統一 (M1)。AC を 19 → 25 項目に | `tmp/design-switch-ops/codex-design-r2.md` (C0 / I4 / M1)。5 件とも実コードで確認、4 件を `tmp/design-switch-ops/probe/test_probe_r2.py` で実測 | — |
| 2026-09-19 | v1.1 | 設計レビュー r1 の 5 件を全採用: §3.3 を stale row 再検証プロトコルへ全面改稿 (C1) / live 書き換え経路を 3 箇所へ訂正し §4 に全経路表 (I1) / §3.2 の `op_id = None` の根拠を probe で訂正し `_finalize_decision` の phase ガードを追加採用 (I2) / §3.5 に dispatch 条件と `<n>` の表 (I3) / §7.1 を grep 全数から作り直し書き換え対象を 2 本に、§7.2 に runbook L167-169 を追加 (I4)。AC を 15 → 19 項目に | `tmp/design-switch-ops/codex-design-r1.md` (C1 / I4 / M0)。5 件とも実コードで事実確認、C1 と I2 は `tmp/design-switch-ops/probe/test_probe_r1.py` で再現を実測 | — |
