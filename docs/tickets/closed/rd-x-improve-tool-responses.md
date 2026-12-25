---
id: rd-x-improve-tool-responses
title: 改善 tool 応答と失敗の見せ方
status: 是正済
priority: 中
kind: 保守
opened: 2026-12-05
closed: 2026-12-25
related: []
---
# [rd-x-improve-tool-responses] 改善 tool 応答と失敗の見せ方

**状態**: 是正済 / **優先**: 中 / **種別**: 保守

## 現象

目的: harness 障害を環境制約の事実と誤認する・予算拒否の二重計上・無視される警告・壊れた引数への誘導不足を、tool エラー応答の規約として整える。

含む差分 ID と要点 (出典: 差分表):
- 正本の差分表 (B1〜B13) には無い実務上の束。個別の内容は下の吸収元を参照

前提の束: なし

危険: 個別の吸収元の注記に従う

正本の節: §8.2、§8.4 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

吸収したチケット (5 件、各 id と現象の要点):
- harness-failure-becomes-fact: (中) harness 由来の失敗 (timeout 等) をモデルが「環境制約 fact」として note 化し続ける (#24/#28/#29) …
- legacy-oc-qwen3-8-toolcall (モデルが壊れた引数でツールを連打し予算を焼く): m20 primary 960 秒の中身 (transcript 初観測): tool_use 94 件中 82 失敗 (87%)。afx_analy…
- legacy-oc-tool-not-found (存在しない候補名を読むときの誘導が足りない): m24/m26 で `read_staging_file`/`read_plugin_source` の `not found` が 7-11 回 (…
- refused-errors-double-count: (中、run9 観測 C) 予算拒否は terminal streak と tool_error streak の両方に入り `refused=10 …
- tier-a-directive-ignored (自己テストの連続失敗の警告が無視され続け、止める仕組みが無い): (重要、run9 観測 A) Tier A の repeated_failure directive は 9 回連続で無視された。Tier A には …

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-25: 失敗の応答に原因の区分 (予算・引数・候補・afx の障害) を付け、障害を事実として記録しないよう添える。予算の拒否は refused だけに数える。引数の間違いに必須の引数と型、名前の間違いに使える名前を添える。自己テストの警告に停止の仕組みは足さない (正本 §8.4 の裁定)。同 5 節

## 経緯

- 2026-12-05: 起票。
- 2026-12-25: 是正内容 — 失敗の応答に原因の区分 (予算・引数・候補・afx の障害) を付け、障害を事実として記録しないよう添える。予算の拒否は refused だけに数える。引数の間違いに必須の引数と型、名前の間違いに使える名前を添える。自己テストの警告に停止の仕組みは足さない (正本 §8.4 の裁定)。同 5 節
