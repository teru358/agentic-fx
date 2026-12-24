---
id: test-fetchers-leaks-fake-httpx-get
title: test_fetchers.py の後に、偽の httpx.get が残る
status: 見送り
priority: 低
kind: 不具合
opened: 2026-12-20
closed: 2026-12-24
related: []
---
# [test-fetchers-leaks-fake-httpx-get] test_fetchers.py の後に、偽の httpx.get が残る

**状態**: 見送り / **優先**: 低 / **種別**: 不具合

## 現象

tests/datafeed/test_fetchers.py の後に tests/test_init_and_guard.py::test_init_completes_offline_with_unreachable_bridge を同じ process で回すと失敗する (単独では緑、以前からある)。autouse の mock.patch で httpx.get を差し替えた上に monkeypatch.setattr を重ねる test が 4 件あり、終了の順で偽物が書き戻される。本体の動作には影響しない。直すなら、重ねる test でも同じ道具 (monkeypatch か patch のどちらか) に揃える。

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-20: 起票。
- 2026-12-24: 見送り理由 — rd-x-test-infra に統合。直すまで残る
