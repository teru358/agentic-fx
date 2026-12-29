---
id: rd-x-sandbox-false-reject
title: 改善 sandbox 検査の誤拒否
status: 設計待ち
priority: 低
kind: 保守
opened: 2026-12-05
closed: null
related: []
---
# [rd-x-sandbox-false-reject] 改善 sandbox 検査の誤拒否

**状態**: 設計待ち / **優先**: 低 / **種別**: 保守

## 現象

目的: df.open や to_datetime など、列・型変換の正当な使用を AST 検査が拒否して改善 mission が gate_failed になる問題。事前検査も含む。

含む差分 ID と要点 (出典: 差分表):
- 正本の差分表 (B1〜B13) には無い実務上の束。個別の内容は下の吸収元を参照

前提の束: なし

危険: 個別の吸収元の注記に従う

正本の節: §8.3 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

吸収したチケット (2 件、各 id と現象の要点):
- plugin-ast-open-attribute-false-positive (plugin AST 検査が df.open (OHLCV 列の属性参照) を reject する): improve mission 2656 (2026-10-31) が gate_failed: test_plugin.py: attribute …
- sandbox-to-datetime-and-staging-precheck (改善 sandbox: to_datetime 拒否と test_plugin.py の事前検査欠如): mission 2037 は backtest 3 回 ok の後、最終 gate で test_plugin.py の pd.to_datetime…

## 原因

## 処置案・裁定

2026-12-29 の確認 (利用者の了承待ち):

- `pd.to_datetime` などの型変換は、もう拒否しない。`df.open` は今も拒否する。改善の prompt には禁止名と `df["open"]` で読むことを書いてある。
- この検査で落ちた候補は、2026-10-26 以降の 777 件の記録のうち 25 件。prompt を直した 11-22 より後は 4 件で、最後は 12-16。
- 残る穴は、改善 agent が最終の検査まで違反に気づけないこと。`write_staging_file` は検査せず、`run_plugin_tests` は違反があっても通り、`run_backtest` は `backtest_failed` とだけ返す。

案:

1. `run_plugin_tests` は、回数を減らす前に `plugin.py` と `test_plugin.py` へ最終の検査と同じ検査をかける。違反なら、file 名・行・名前・書き換え方を返し、回数を使わない。
2. `run_backtest` も、`plugin.py` の違反では同じ文を返す。
3. 返す文は、決まった型に候補自身の名前だけを入れる。例外の文は staging の path を含むので渡さない。
4. 検査は緩めない。`df["open"]` で書けるので困らず、属性の `open` を許すと `pd.io.common.open` のような呼び出しまで通る。

test: 違反のある候補で回数が減らない / 応答に path が出ない / 最終の検査と同じ判定になる (同じ関数を呼ぶ)。

## 修正内容

## 経緯

- 2026-12-05: 起票。
- 2026-12-29: 優先: 低 — 今も起きるかを確かめ、案を書いた。11-22 より後は 4 件だけなので優先を下げる
