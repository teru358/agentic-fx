---
id: plugin-ast-open-attribute-false-positive
title: plugin AST 検査が df.open (OHLCV 列の属性参照) を reject する
status: 見送り
priority: 低
kind: 不具合
opened: 2026-10-31
closed: 2026-12-05
related: []
---
# [plugin-ast-open-attribute-false-positive] plugin AST 検査が df.open (OHLCV 列の属性参照) を reject する

**状態**: 見送り / **優先**: 低 / **種別**: 不具合

## 現象

improve mission 2656 (2026-10-31) が gate_failed: test_plugin.py: attribute open is not allowed。sandbox.py の _DENY_NAMES (open / eval / exec …) が ast.Attribute の attr にも適用されるため、DataFrame の open 列を属性で読む df.open が builtin open() と同じ理由で落ちる。agent には理由が伝わらず試行 1 回が無駄になる。案: (a) 改善 prompt と例に「列は df["open"] で読む (属性 .open は不可)」を 1 文、(b) または Attribute では open を許す (call でない属性参照に限る) — 境界コードなので (a) を先に。

## 原因

## 処置案・裁定

## 修正内容

- 2026-11-22: 案 a を入れた。改善 prompt の禁止名の説明に「属性参照 (`df.open` など) にも及ぶ。列は `df["open"]` のように添字で読む」を足し、test_plugin_prompt_explains_forbidden_attribute_names で固定。案 b (sandbox 側で列の属性参照を許す) は隔離の変更なので未着手のまま残す。

## 経緯

- 2026-10-31: 起票。
- 2026-12-05: 見送り理由 — 束 rd-x-sandbox-false-reject に統合して閉じる
