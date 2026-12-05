---
id: safe-error-schemeless-host-port-not-redacted
title: _safe_error が scheme の無い host:port/path を伏せない
status: 見送り
priority: 低
kind: 不具合
opened: 2026-11-22
closed: 2026-12-05
related: [safe-error-url-regex-misses-ipv6-host]
---
# [safe-error-schemeless-host-port-not-redacted] _safe_error が scheme の無い host:port/path を伏せない

**状態**: 見送り / **優先**: 低 / **種別**: 不具合

## 現象

`_safe_error.safe_text` は `scheme://` で始まる URL だけを `<url>` にする。例外の文面に scheme の無い `host:8812/path?key=V` の形が載ると、内部の host・path・値がそのまま activity・ctl・通知へ出る (`_SECRET_RE` が知る名前 `apikey`・`token`・`secret` の値だけは伏せる)。2026-11-22 の `/code-review high` (URL の伏せ字の角括弧の直し) の指摘。

## 原因

scheme の無い形を一律に伏せると、時刻 (`12:30`)・比率 (`3:1`)・file の行番号 (`a.py:12`) なども誤って潰す。どの形を host:port とみなすかの規則が無い。

## 処置案・裁定

案: host とみなす形 (英数・`-`・`.` を含む名前、または IPv4・角括弧の IPv6) + `:` + 数字の port + `/` か `?` が続くもの、に限って伏せる。誤検出の例を fixture にして決める。

## 修正内容

## 経緯

- 2026-11-22: 起票。
- 2026-12-05: 見送り理由 — 束 rd-x-secret-redaction に統合して閉じる
