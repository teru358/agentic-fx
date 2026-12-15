---
id: live-storage-source-mapping-scattered
status: 設計待ち
priority: 低
opened: 2026-09-28
closed: null
related: []
backfilled: true
source_section: 未完了
kind: 保守
---
# [live-storage-source-mapping-scattered]

**状態**: 設計待ち / **優先**: 低 / **種別**: 保守

## 現象・原因・処置案 (tickets.md からの移行、原文)

**[live-storage-source-mapping-scattered] 起票 2026-09-28 (中、整理)**: primary → ライブ保存名 (`mt5` → `mt5-live`) の写像が 8 箇所に散在 (service.py 611/792/1218/1232、ingest.py:27、scheduler.py:443、price_provider.py:48、store/ohlcv.py:77)。`store/ohlcv.py` に `live_storage_source(primary)` を 1 本置いて全数を寄せる (ライブ専用、`_table` の LIVE/IMPORT 分離は変えない)。astra 助言 2026-09-28

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-25: 種別: 保守 — 種別を付与
- 2026-10-29: 優先: 低 — 2026-10-29 棚卸し: 整理 (中から引き下げ提案)
- 2026-12-05: 見送り理由 — 束 rd-b10-history-auto-sync に統合して閉じる
- 2026-12-15: 状態: 設計待ち — rd-b10 の実装では扱わなかったので、個別のチケットに戻す (2026-12-15)
