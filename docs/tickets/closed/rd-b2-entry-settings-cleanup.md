---
id: rd-b2-entry-settings-cleanup
title: 純粋な入口・設定整理 (help・旧 alias・設定キー)
status: 是正済
priority: 高
kind: 保守
opened: 2026-12-05
closed: 2026-12-07
related: [rd-b4-holdout-removal-full-period-floor]
---
# [rd-b2-entry-settings-cleanup] 純粋な入口・設定整理 (help・旧 alias・設定キー)

**状態**: 是正済 / **優先**: 高 / **種別**: 保守

## 現象

目的: help と設定の迷いを減らす。通常は資金保護に触れない。旧設定の扱いは明示する。

含む差分 ID と要点 (出典: 差分表):
- D09 (§13.1): 旧順序 ops alias と旧サービス停止入口を機能別入口・systemd 案内へ揃える (M)
- C23 (§13.1): 通常 help 約10項目 / 全件 help の二段へ (M、前提 D09・C02)
- D10 (§14): 指定の廃止キーをモデル・移行・example から除去。holdout 関連2キーは B4 の動作撤去後 (M)
- C27 (§14): example を「変えるもの」「上級・既定のまま」に分け risk・保護を上段へ (S)

前提の束: D10 の holdout キーだけ B4 の後

危険: 通常は資金保護に触れない。旧設定の扱いを明示する。規模 3M+1S・約7 file。

正本の節: §13.1、§14 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

優先 (第1期): 束の定義と順序は差分整理の「一緒に入れる束」「推奨の順序」による。

吸収したチケット (8 件、各 id と現象の要点):
- ctl-improve-return-on-accept (afx ctl improve は受理で返り、完了を待たない): `afx ctl improve` が job 受理後に完了を 45 秒待ち、「待ち時間の上限に達しました… state=running」で終わる (…
- help-and-settings-example-two-tier (help と設定例を「普段使う」と「全部・上級」の 2 段に分ける): CLI は 73 操作、settings example は末端 147 キーあり、運用者が把握しきれない。7 週の操作台帳で実績のある形は約 20、…
- improve-add-quotes (improve add がクォートを剥がさず表示が崩れる): cosmetic: `improve add` がクォートを剥がさない (`commands.py:189`)。[sweep-empty-dirs] …
- improve-add-tokenizer-collapses-whitespace: (低、2026-09-21 設計レビュー r2): シェルの tokenizer (`line.strip().split()` → `" ".joi…
- improve-targeted-run: (中、ユーザー要望 2026-09-12「戦略作成の準備として CLI から indicator を準備させる経路」) 現状は `improve ad…
- legacy-e2e-model (backend を切り替えるたびにモデル名の手編集が要る): `runner.<lane>.model` が backend 非分離 — backend 切替のたびにモデル名の手編集が要る (chatgpt=co…
- settings-hot-reload-safe-keys (設定の一部を daemon 再起動なしで反映する (安全なキーに限定)): config/settings.yaml は daemon 起動時に 1 回だけ読まれ (service.py の load_settings)、im…
- verify-backend-isolated-via-service (隔離付きの backend 疎通確認を service 経由 (ops API / afx ctl) で提供する): 運用者の shell で叩く afx improve verify-backend は service の mission cgroup host が…

## 原因

## 処置案・裁定

設計 C3 (2026-12-06 利用者承認) の要点:
- 通常 help は `afx --help`・`afx help`・`afx ctl help` で同じ約 10 行 (目的ごと)。全件は `afx help all` / `afx ctl help all`。保護の回復行は B8・B9 まで通常 help に残す。
- 旧順序 ops と `afx improve` の互換通知を削除。`reconf` と ctl の別名 5 件は残す。対話 shell の stop は D07 へ。
- 廃止キー 11 個 (holdout 2 個は B4) を除去し版 7。版の合わない設定では daemon は終了コード 78 で止まり、`afx init` (移行だけ) か afx の更新を案内する。
- 設定例は「変えるもの」を上、「上級・既定のまま」を下へ。個人設定は並べ替えない。
- `afx ctl improve` は受理で返る。
- 配備は B2b に限り 停止 → merge → 移行 → 起動 を同時に行い、Dunia で先に通す。

## 修正内容

- B2a: 旧入口 `afx improve` と旧語順 `afx ops <verb> <feature>` を削除し、`reconf` は parser の別名に。通常 help を記録から生成し `afx --help`・`afx help`・`afx ctl help` を同じ通常 help、`help all` を全件に。ctl の help は root 解決の前に答える。kill switch 解除後の案内に次の入口。`afx ctl improve` は受理で返り `afx ctl jobs get <id>` を案内。運用文書を通常 help と help all に合わせ、screen 前提の仮運用文書を archive へ。
- 2026-12-07: B2b: 廃止キー 11 個を設定から外して版 7 に。migration 6→7 は YAML node の範囲で廃止キーだけを消し (flow 形・news 節・空になる節・CRLF・再実行に対応、anchor/alias/merge と削除対象の親の複数行 flow は無変更で拒否)、移行の前後で廃止キー以外の値を照合する。daemon は起動時に版を判定し、古い・新しすぎる・読めない設定を終了コード 78 で止め、検証済みの設定を build_app に渡す。afx status・afx check・ローカル CLI (backtest・history・news・plugin・analyze、plugin list/versions を除く) は版の不一致を見分けて afx init か afx の更新を案内する。対話の afx init は版が古ければ「設定の移行だけ」を既定にし、差分の確認 → 元の mode の backup → 置換だけを行う (通常 file でなければ止める)。比較の mode は baseline=shadow、indicator=warn に固定。設定例を「変えるもの」と「上級・既定のまま」に並べ替え。test は廃止キーを model_copy で書くと落ちる guard を持つ。

## 経緯

- 2026-12-05: 起票。
- 2026-12-06: 状態: 実装中 — 設計 C3 (sol r1・opus r2・sol r3) を利用者承認。B2a (D09・C23・improve の受理で返る) と B2b (D10・C27・版 7 の移行・起動時の版検査・移行だけの init) に分けて実装。吸収した 8 件のうち help-and-settings-example-two-tier と ctl-improve-return-on-accept を含め、残り 6 件は外す (各チケットに理由と移管先)。kill switch 作動通知は変えない (2026-11-13 裁定 R2)
- 2026-12-06: B2a 完了 (codex r1 → /code-review high r2 → codex 閉鎖、判定緑)。B2b は実装・レビュー中。
- 2026-12-07: 是正内容 — B2b: 廃止キー 11 個を設定から外して版 7 に。migration 6→7 は YAML node の範囲で廃止キーだけを消し (flow 形・news 節・空になる節・CRLF・再実行に対応、anchor/alias/merge と削除対象の親の複数行 flow は無変更で拒否)、移行の前後で廃止キー以外の値を照合する。daemon は起動時に版を判定し、古い・新しすぎる・読めない設定を終了コード 78 で止め、検証済みの設定を build_app に渡す。afx status・afx check・ローカル CLI (backtest・history・news・plugin・analyze、plugin list/versions を除く) は版の不一致を見分けて afx init か afx の更新を案内する。対話の afx init は版が古ければ「設定の移行だけ」を既定にし、差分の確認 → 元の mode の backup → 置換だけを行う (通常 file でなければ止める)。比較の mode は baseline=shadow、indicator=warn に固定。設定例を「変えるもの」と「上級・既定のまま」に並べ替え。test は廃止キーを model_copy で書くと落ちる guard を持つ。
