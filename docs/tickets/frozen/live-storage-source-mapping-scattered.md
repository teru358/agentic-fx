---
id: live-storage-source-mapping-scattered
title: 価格源からライブ保存名への写像が 8 箇所に散在する
status: 凍結
priority: 低
opened: 2026-09-28
closed: null
related: []
backfilled: true
source_section: 未完了
kind: 保守
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [live-storage-source-mapping-scattered]

**状態**: 凍結 / **優先**: 低 / **種別**: 保守

## 現象・原因・処置案 (tickets.md からの移行、原文)

**[live-storage-source-mapping-scattered] 起票 2026-09-28 (中、整理)**: primary → ライブ保存名 (`mt5` → `mt5-live`) の写像が 8 箇所に散在 (service.py 611/792/1218/1232、ingest.py:27、scheduler.py:443、price_provider.py:48、store/ohlcv.py:77)。`store/ohlcv.py` に `live_storage_source(primary)` を 1 本置いて全数を寄せる (ライブ専用、`_table` の LIVE/IMPORT 分離は変えない)。astra 助言 2026-09-28

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: 整理だけで、動作は変わらない
- 2026-12-30: 再開の条件 — 価格源か保存名を足すとき

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-25: 種別: 保守 — 種別を付与
- 2026-10-29: 優先: 低 — 2026-10-29 棚卸し: 整理 (中から引き下げ提案)
- 2026-12-05: 見送り理由 — 束 rd-b10-history-auto-sync に統合して閉じる
- 2026-12-15: 状態: 設計待ち — rd-b10 の実装では扱わなかったので、個別のチケットに戻す (2026-12-15)
- 2026-12-24: 優先: 低 — 凍結 (設計 2026-12-23-harness-operations-design.md): 動作は変わらない
- 2026-12-24: 題名: 凍結: 価格源からライブ保存名への写像が 8 箇所に散在する — 一覧で見分けるため題名に印を付けた
- 2026-12-30: 凍結 (前の状態: 設計待ち)
