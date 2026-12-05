---
id: one-line-error-string-input-not-redacted
title: one_line_error は文字列の入力を URL・秘密の伏せ字に通さない
status: 見送り
priority: 低
kind: 不具合
opened: 2026-11-22
closed: 2026-12-05
related: [safe-error-url-regex-misses-ipv6-host, safe-error-schemeless-host-port-not-redacted]
---
# [one-line-error-string-input-not-redacted] one_line_error は文字列の入力を URL・秘密の伏せ字に通さない

**状態**: 見送り / **優先**: 低 / **種別**: 不具合

## 現象

`src/agentic_fx/_safe_error.py` の `one_line_error(value)` は、例外なら `safe_error_text` (URL と秘密の伏せ字) を通すが、文字列はそのまま空白を詰めて切るだけ。外部由来の文字列を渡す呼び出しがあれば、URL や鍵がそのまま出る。2026-11-22 の閉鎖確認 (codex sol) の指摘。

## 原因

文字列の入力は呼び出し側で既に安全な固定文という前提と見られるが、docstring にも型にも書かれていない。

## 処置案・裁定

案: 文字列も `safe_text` に通す。呼び出し元 (git grep `one_line_error(`) で文字列を渡す箇所を列挙し、出力の変わる test が無いか確かめてから入れる。

## 修正内容

## 経緯

- 2026-11-22: 起票。
- 2026-12-05: 見送り理由 — 束 rd-x-secret-redaction に統合して閉じる
