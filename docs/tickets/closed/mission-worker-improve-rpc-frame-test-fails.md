---
id: mission-worker-improve-rpc-frame-test-fails
title: mission_worker の improve RPC frame test が main で落ちる
status: 見送り
priority: 低
kind: 不具合
opened: 2026-11-03
closed: 2026-12-24
related: []
---
# [mission-worker-improve-rpc-frame-test-fails] mission_worker の improve RPC frame test が main で落ちる

**状態**: 見送り / **優先**: 低 / **種別**: 不具合

## 現象

tests/test_mission_worker.py::test_every_improve_rpc_crosses_child_frame_and_parent_wrapper が main で落ちる。原因は未調査

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-11-03: 起票。
- 2026-12-24: 見送り理由 — rd-x-test-infra に統合。直すまで残る
