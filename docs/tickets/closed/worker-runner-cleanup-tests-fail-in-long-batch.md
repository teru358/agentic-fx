---
id: worker-runner-cleanup-tests-fail-in-long-batch
title: 改善 worker の後片付けの test が長い束の中でだけ落ちる
status: 見送り
priority: 低
kind: 不具合
opened: 2026-12-22
closed: 2026-12-24
related: []
---
# [worker-runner-cleanup-tests-fail-in-long-batch] 改善 worker の後片付けの test が長い束の中でだけ落ちる

**状態**: 見送り / **優先**: 低 / **種別**: 不具合

## 現象

tests/runners/test_worker_runner_cleanup.py は単独では 30 件緑だが、約 300 file の束の最後に回すと 6〜9 件が落ちる (worker 役の子 process が cleanup の期限の frame を受け取った記録が無い、ACK が届かず SIGKILL)。main (2026-12-22) でも同じく落ちるので既存。順序依存か負荷による時間切れかは未確認。束の判定で本物の失敗を見落とす恐れがある

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-22: 起票。
- 2026-12-24: 見送り理由 — rd-x-test-infra に統合。直すまで残る
