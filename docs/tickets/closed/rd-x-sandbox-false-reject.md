---
id: rd-x-sandbox-false-reject
title: 改善 sandbox 検査の誤拒否
status: 是正済
priority: 低
kind: 保守
opened: 2026-12-05
closed: 2026-12-29
related: []
---
# [rd-x-sandbox-false-reject] 改善 sandbox 検査の誤拒否

**状態**: 是正済 / **優先**: 低 / **種別**: 保守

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

1. `run_plugin_tests` は、枠を取る前に `plugin.py` と `test_plugin.py` へ最終の検査と同じ検査をかける。`run_backtest` も `plugin.py` に同じ検査をかけ、親は `started: false` を返す。
2. 違反のときは test・backtest の枠と `trial_count` を使わない。道具の呼び出しの総数と、候補のエラーの連続には数える (同じ違反を繰り返す agent を止めるため)。成功や進捗としては記録しない。
3. 返す `error` は固定の 1 語にし、理由の code・行・名前・書き換え方は別の欄に分ける。文に行や名前を混ぜると毎回違うエラーに見え、連続失敗の停止が効かなくなる。検査の関数が理由・行・名前を分けて返すように直し、例外の文は path を含むので渡さない。名前は長さを切り、制御文字を除く。
4. 検査は緩めない。`df["open"]` で書けるので困らず、属性の `open` を許すと `pd.io.common.open` のような呼び出しまで通る。

test: 違反のある候補で枠が減らない / 同じ違反の繰り返しで連続失敗の停止が効く / 構文エラーと import の違反も返る / 応答に path が出ない / 最終の検査と同じ判定になる (同じ関数を呼ぶ)。

## 修正内容

- 2026-12-29: 自己試験と backtest の前に sandbox の検査を行い、違反の file・行・名前と直し方を返す。検査の合否の規則は変えていない

## 経緯

- 2026-12-05: 起票。
- 2026-12-29: 優先: 低 — 今も起きるかを確かめ、案を書いた。11-22 より後は 4 件だけなので優先を下げる
- 2026-12-29: レビューを受け、数える枠と返す形を決めた
- 2026-12-29: 状態: 実装中 — 案の了承、着手
- 2026-12-29: 是正内容 — 自己試験と backtest の前に sandbox の検査を行い、違反の file・行・名前と直し方を返す。検査の合否の規則は変えていない
