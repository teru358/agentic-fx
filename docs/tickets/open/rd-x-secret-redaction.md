---
id: rd-x-secret-redaction
title: 秘密・URL の伏せ字の抜け
status: 設計待ち
priority: 高
kind: 保守
opened: 2026-12-05
closed: null
related: [harness-operations]
---
# [rd-x-secret-redaction] 秘密・URL の伏せ字の抜け

**状態**: 設計待ち / **優先**: 高 / **種別**: 保守

## 現象

目的: 文字列入力や scheme 無しの host:port/path が伏せ字を通らない抜けを塞ぐ。伏せる側を優先する。

含む差分 ID と要点 (出典: 差分表):
- 正本の差分表 (B1〜B13) には無い実務上の束。個別の内容は下の吸収元を参照

前提の束: なし

危険: 個別の吸収元の注記に従う

正本の節: §2.2 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

吸収したチケット (2 件、各 id と現象の要点):
- one-line-error-string-input-not-redacted (one_line_error は文字列の入力を URL・秘密の伏せ字に通さない): `src/agentic_fx/_safe_error.py` の `one_line_error(value)` は、例外なら `safe_erro…
- safe-error-schemeless-host-port-not-redacted (_safe_error が scheme の無い host:port/path を伏せない): `_safe_error.safe_text` は `scheme://` で始まる URL だけを `<url>` にする。例外の文面に schem…

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-05: 起票。
- 2026-12-24: 優先: 高、関連: [harness-operations] — 設計 2026-12-23-harness-operations-design.md の仕分けで先に続ける: 秘密。ハーネスへ渡す読取の伏せ字にも効く
