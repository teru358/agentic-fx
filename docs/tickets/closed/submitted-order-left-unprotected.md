---
id: submitted-order-left-unprotected
title: 送信済みのまま落ちた成行が保護も回収もされない
status: 是正済
priority: 中
kind: 不具合
opened: 2026-12-16
closed: 2026-12-23
related: []
---
# [submitted-order-left-unprotected] 送信済みのまま落ちた成行が保護も回収もされない

**状態**: 是正済 / **優先**: 中 / **種別**: 不具合

## 現象

成行の発注で SUBMITTED の確定と約定の確定の間に process が落ちるか書込みに失敗すると、注文が SUBMITTED に残る。途中状態の回収は PROTECTION_PENDING だけ、結果不明の照合は UNKNOWN と CLOSING だけなので拾われず、SL/TP を監視しないままリスク枠を占める (core/executor.py の SUBMITTED への遷移)。以前からある問題。

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-23: 発注結果を 1 つの transaction で確定し、途中で落ちた注文を tick で回収して照合へ渡す。12-23 に配備し、取引判断の完了と建玉の保護の水位の前進を実機で確認。設計は 2026-12-23-stranded-orders-and-close-rate-design.md

## 経緯

- 2026-12-16: 起票。
- 2026-12-23: 状態: 実装中 — 設計を利用者が承認。docs/superpowers/specs/2026-12-23-stranded-orders-and-close-rate-design.md
- 2026-12-23: 状態: 実装中 — 実装・レビュー・全体の判定が完了。残る赤は以前からの 2 件だけ (opencode の子プロセス回収、bridge 不達の初期化は単独で緑)。残り: 本番への配備
- 2026-12-23: 是正内容 — 発注結果を 1 つの transaction で確定し、途中で落ちた注文を tick で回収して照合へ渡す。12-23 に配備し、取引判断の完了と建玉の保護の水位の前進を実機で確認。設計は 2026-12-23-stranded-orders-and-close-rate-design.md
