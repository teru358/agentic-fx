---
id: rd-b3-similarity-to-warning
title: 類似性判定を強制拒否から警告へ
status: 是正済
priority: 高
kind: 保守
opened: 2026-12-05
closed: 2026-12-06
related: []
---
# [rd-b3-similarity-to-warning] 類似性判定を強制拒否から警告へ

**状態**: 是正済 / **優先**: 高 / **種別**: 保守

## 現象

目的: 完全コピー以外の候補を拒否せず、調査・観測へ進める。比較計算と警告は残す。

含む差分 ID と要点 (出典: 差分表):
- D05 (§9.2): 完全コピー以外の logic・成績・同族・類似性・基準線比較による強制拒否 / 降格を廃止 (M、約4 file)

前提の束: なし

危険: 資金保護には触れない。候補数・計算負荷は増え得る。規模 1M。

正本の節: §9.2 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

優先 (第1期): 束の定義と順序は差分整理の「一緒に入れる束」「推奨の順序」による。

吸収したチケット (0 件、各 id と現象の要点):
- なし

## 原因

## 処置案・裁定

2026-12-06 利用者承認 (設計 C1、sol レビュー 2 周)。正本 C5 (§9.2・§14)。

- 拒否を残すのは完全コピー (noop_copy: docstring を除いた AST + pin を除く config の一致)、床、同名更新の tf・pairs 変更、土台の解決不能、staging の欠落、承認時の配備照合だけ。
- 警告へ: 論理一致・同族・成績一致 (observation への降格をやめ承認依頼へ)、indicator の出力完全一致 (2026-10-31 の裁定 J4〜J6 を上書き)・単調変換・承認時の再判定、同名の配備版に劣る (baseline enforce)、比較用の読取失敗 (`comparison_unavailable`)、indicator 比較相手の fixture 構築失敗 (`duplicate_unavailable`、全 lane)。
- 比較は早期 return せず累積し、警告コードは固定語彙を重複除去で全部保存。照合先は `quality_matches` (最大 16 行 + 省略件数) として `gate_lines` 経由で人間の承認画面にだけ出す。
- agent には `approval_pending:<id>;warn=<要素>,…` の厳密な文法で警告コードを返し、投影は許可集合と配備名照合で絞る。論理一致・成績一致の照合先を agent に渡さない遮断は不変。
- 旧 outcome・旧 last_result の行は読めるまま、DB schema は変えない。
- 設定 `improve.indicator_duplicate_mode`・`improve.baseline_gate` は B2 の移行で除去。B3 では `enforce` を読んだら起動時に設定警告を出す。

## 修正内容

- 2026-12-06: 類似性・比較の強制拒否を警告へ (正本 §9.2)。完全コピー (A)・同名更新の契約 (J)・土台解決不能・staging 欠落・配備ガード timeout・承認時の配備操作中・DB 書込み失敗・候補自身の probe 失敗は拒否を維持。indicator の出力完全一致・単調変換・承認時再判定・論理一致・同族・成績一致・比較用の読取失敗・比較相手の fixture 構築失敗・同名版に劣る候補は承認依頼に警告として載る (gate_warnings と人間専用の quality_matches、CLI・ops・web 共通の gate_lines)。agent には approval_pending;warn= の固定語彙だけを返し、E/G の照合先は渡さない。enforce 値は起動時に廃止の警告。レビュー codex 1 周・/code-review high・codex 閉鎖。判定 tests 全体・afx-ops 緑 (既存の環境依存 3 件を除く)。

## 経緯

- 2026-12-05: 起票。
- 2026-12-06: 状態: 実装中 — B3 実装に着手
- 2026-12-06: 是正内容 — 類似性・比較の強制拒否を警告へ (正本 §9.2)。完全コピー (A)・同名更新の契約 (J)・土台解決不能・staging 欠落・配備ガード timeout・承認時の配備操作中・DB 書込み失敗・候補自身の probe 失敗は拒否を維持。indicator の出力完全一致・単調変換・承認時再判定・論理一致・同族・成績一致・比較用の読取失敗・比較相手の fixture 構築失敗・同名版に劣る候補は承認依頼に警告として載る (gate_warnings と人間専用の quality_matches、CLI・ops・web 共通の gate_lines)。agent には approval_pending;warn= の固定語彙だけを返し、E/G の照合先は渡さない。enforce 値は起動時に廃止の警告。レビュー codex 1 周・/code-review high・codex 閉鎖。判定 tests 全体・afx-ops 緑 (既存の環境依存 3 件を除く)。
