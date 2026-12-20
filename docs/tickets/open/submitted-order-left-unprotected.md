---
id: submitted-order-left-unprotected
title: 送信済みのまま落ちた成行が保護も回収もされない
status: 設計待ち
priority: 中
kind: 不具合
opened: 2026-12-16
closed: null
related: []
---
# [submitted-order-left-unprotected] 送信済みのまま落ちた成行が保護も回収もされない

**状態**: 設計待ち / **優先**: 中 / **種別**: 不具合

## 現象

成行の発注で SUBMITTED の確定と約定の確定の間に process が落ちるか書込みに失敗すると、注文が SUBMITTED に残る。途中状態の回収は PROTECTION_PENDING だけ、結果不明の照合は UNKNOWN と CLOSING だけなので拾われず、SL/TP を監視しないままリスク枠を占める (core/executor.py の SUBMITTED への遷移)。以前からある問題。

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-16: 起票。
