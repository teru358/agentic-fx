---
id: test-dispatcher-join-budget-order-dependent
title: runners の join budget の test が束の中でだけ赤になる
status: 見送り
priority: 低
kind: 不具合
opened: 2026-11-29
closed: 2026-12-05
related: [rpc-dispatcher-join-budget-test-flaky-under-load]
---
# [test-dispatcher-join-budget-order-dependent] runners の join budget の test が束の中でだけ赤になる

**状態**: 見送り / **優先**: 低 / **種別**: 不具合

## 現象

tests/runners/test_worker_runner.py::test_dispatcher_join_budget_uses_largest_rpc_timeout[0.1-5.2] が tests/runners 全体の束では 3 回続けて赤 (merge 6・7・8 の判定、2026-11-28〜29)、単独では毎回緑。/tmp と負荷に余裕がある状態でも束で再現したので、負荷より前の test の残り (thread・時計・monkeypatch) への順序依存が疑わしい。判定のたびに既知の赤として読み替える手間と、本物の退行を見落とす余地がある。

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-11-29: 起票。
- 2026-12-05: 見送り理由 — 束 rd-x-test-infra に統合して閉じる
