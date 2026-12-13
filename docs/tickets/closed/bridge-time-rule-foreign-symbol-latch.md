---
id: bridge-time-rule-foreign-symbol-latch
title: 休止中の銘柄の古い tick で時刻規則のずれが latch する
status: 是正済
priority: 高
kind: 不具合
opened: 2026-12-13
closed: 2026-12-13
related: [rd-b10-history-auto-sync]
---
# [bridge-time-rule-foreign-symbol-latch] 休止中の銘柄の古い tick で時刻規則のずれが latch する

**状態**: 是正済 / **優先**: 高 / **種別**: 不具合

## 現象

bridge の時刻検査が要求された銘柄の tick も採るため、最後の tick が 1 時間の倍数だけ古い銘柄を要求し、同じ時に probe の tick が採れないと mismatch が latch し、全銘柄の quote と足が 503 になる

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-13: 規則より遅れた tick は、同じ銘柄の tick が動いて同じ幅だけ遅れているのを 50 分以内にもう一度見たときだけ食い違いとして使う。どの銘柄も同じに扱う。その銘柄を初めて見た観測は数えない。bridge の test 528 passed、防御ごとの変異で失敗を確認。反映には bridge の再起動が要る

## 経緯

- 2026-12-13: 起票。
- 2026-12-13: 状態: 実装中 — 設計は 2026-12-13-reference-history-auto-fetch-design.md の §3.1
- 2026-12-13: 是正内容 — 規則より遅れた tick は、同じ銘柄の tick が動いて同じ幅だけ遅れているのを 50 分以内にもう一度見たときだけ食い違いとして使う。どの銘柄も同じに扱う。その銘柄を初めて見た観測は数えない。bridge の test 528 passed、防御ごとの変異で失敗を確認。反映には bridge の再起動が要る
