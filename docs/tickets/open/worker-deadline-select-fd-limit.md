---
id: worker-deadline-select-fd-limit
title: worker への片付け期限の送信が、fd 番号 1024 以上で失敗する
status: 設計待ち
priority: 低
kind: 不具合
opened: 2026-12-27
closed: null
related: []
---
# [worker-deadline-select-fd-limit] worker への片付け期限の送信が、fd 番号 1024 以上で失敗する

**状態**: 設計待ち / **優先**: 低 / **種別**: 不具合

## 現象

`runners/worker_runner.py` の `send_deadline` は `select.select` で書込み可を待つ。fd 番号が 1024 以上だと ValueError になり、期限が届かず worker が SIGKILL される (fd が原因という点は推定で、数は未計測)。`tests/test_service_app.py` の後に同じ process で `tests/runners/test_worker_runner_cleanup.py` を回すと 9 件落ち、単独では通る。本番の daemon は fd の上限が 1024 なので今は起きない。直し方の案: `select.poll` に替える。

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-27: 起票。
