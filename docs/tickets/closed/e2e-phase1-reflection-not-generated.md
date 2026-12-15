---
id: e2e-phase1-reflection-not-generated
title: test_e2e_phase1 の tick 4 で reflection が 0 件 (main で恒常的に赤)
status: 是正済
priority: 中
opened: 2026-10-25
closed: 2026-12-15
related: [scheduler-tick-watchdog-health-check-test-fails]
kind: 不具合
---
# [e2e-phase1-reflection-not-generated] test_e2e_phase1 の tick 4 で reflection が 0 件 (main で恒常的に赤)

**状態**: 是正済 / **優先**: 中 / **種別**: 不具合

## 現象

`tests/test_e2e_phase1.py::test_phase1_full_cycle` が main (55d64ab0 時点) で単独実行でも毎回 `assert len(refl) == 1` (tick 4 の reflection 生成) で落ちる (2026-10-25、2 回再現、負荷なし)。CLI 整理の判定束で検出。直近の関連 commit は 96d8ff78 (停滞 tick の記録順) 以降の可能性。原因未調査。

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-15: 起票時の「毎回落ちる」は今の main では再現しない (当時の原因は特定していない)。残っていた低頻度の失敗は core-conn-read-outside-lock の是正で消え、通しの test は 120 回で失敗 0 (2026-12-15)

## 経緯

- 2026-10-25: 起票。
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-12-15: 是正内容 — 起票時の「毎回落ちる」は今の main では再現しない (当時の原因は特定していない)。残っていた低頻度の失敗は core-conn-read-outside-lock の是正で消え、通しの test は 120 回で失敗 0 (2026-12-15)
