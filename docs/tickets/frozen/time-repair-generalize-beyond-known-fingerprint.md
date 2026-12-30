---
id: time-repair-generalize-beyond-known-fingerprint
title: repair と cache 誤り行検出を他の利用者の履歴へ一般化する
status: 凍結
priority: 低
kind: 保守
opened: 2026-11-03
closed: null
related: [market-hours-fixed-21utc-ignores-dst, mt5-bridge-applies-current-offset-to-all-history]
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [time-repair-generalize-beyond-known-fingerprint] repair と cache 誤り行検出を他の利用者の履歴へ一般化する

**状態**: 凍結 / **優先**: 低 / **種別**: 保守

## 現象

v1 の repair と cache の誤り行検出はこの DB の既知 fingerprint と定数の鍵集合に限る。他の利用者の +3 固定履歴は exit 3 で直らない。取り込み時期の記録か bridge との全量照合で一般化する案。設計 docs/superpowers/specs/archive/2026-11-02-utc-time-rules-dst-design.md §3.4・§6

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: 他の利用者の履歴向け
- 2026-12-30: 再開の条件 — 他の利用者の環境で同じ誤りの行が見つかったとき

## 経緯

- 2026-11-03: 起票。
- 2026-12-05: 見送り理由 — 束 rd-b10-history-auto-sync に統合して閉じる
- 2026-12-15: 状態: 設計待ち — rd-b10 の実装では扱わなかったので、個別のチケットに戻す (2026-12-15)
- 2026-12-24: 優先: 低、題名: 凍結: repair と cache 誤り行検出を他の利用者の履歴へ一般化する — 凍結 (設計 2026-12-23-harness-operations-design.md): 他の利用者向け
- 2026-12-30: 凍結 (前の状態: 設計待ち)
