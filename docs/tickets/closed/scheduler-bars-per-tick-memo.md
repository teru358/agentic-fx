---
id: scheduler-bars-per-tick-memo
title: 凍結: 複数ペア化すると tick ごとの価格取得が注文数に比例して増える
status: 是正済
priority: 低
opened: 2026-09-06
closed: 2026-12-29
related: [pair-rules-vs-data-availability, reference-symbols-as-indicator-inputs]
backfilled: true
source_section: 完了ログ
kind: 保守
---
# [scheduler-bars-per-tick-memo]

**状態**: 是正済 / **優先**: 低 / **種別**: 保守

## 現象・原因・処置案 (tickets.md からの移行、原文)

**[scheduler-bars-per-tick-memo]** (2026-09-06 /code-review): live tick が open 行・pending 行ごとに `bars_fn(pair)` (ネットワーク fetch + upsert commit) を 2N+M+1 回呼ぶ (`core/scheduler.py:416/938/989/1023`)。tick 先頭で pair ごと 1 回 fetch して dict で配る設計。live 性能、Important。 **裁定 2026-09-06: 現状 (pairs=[USDJPY]) はそのまま。ただし複数ペア取引の前提条件 — pairs を 2 つ以上にする前に必ず実装する (fetch 回数が pair × 注文数で線形増、外向き予算)。[pair-rules-vs-data-availability] / EURUSD 有効化と束で。**

## 修正内容

- 2026-12-29: 前提が解消済み。scheduler の足は DB から読み (service.py の db_latest_1m_bar)、外部からの足の取得は ingest が銘柄と足の幅ごとに行うので、注文の数に比例しない。2026-12-29 に実サービスの部品を模擬の bridge で各 30 tick 動かした平均: 足は 1 銘柄あたり 1.1 回/tick で、注文 0・1・2 件とも同じ。気配を含む合計は、2 銘柄で建玉 1 + 指値 1 のとき 6.2 回/tick

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-02: 状態: 実装待ち、優先: 中、題名: 複数ペア化すると tick ごとの価格取得が注文数に比例して増える — 仕分け (2026-10-02、現物で成立を確認): pairs を 2 つ以上にする前に必ず実装する前提条件 (2026-09-06 裁定)。現状 1 ペアでは実害なし。 根拠: scheduler.py:621,635,711,1318 が行ごとに bars_fn を呼ぶ。tick 先頭で pair 単位に配る仕組みは無い。
- 2026-10-25: 種別: 保守 — 種別を付与
- 2026-10-29: 関連: [pair-rules-vs-data-availability, reference-symbols-as-indicator-inputs] — 2026-10-29 棚卸し: 関連を束ねる先に張る
- 2026-12-24: 優先: 低、題名: 凍結: 複数ペア化すると tick ごとの価格取得が注文数に比例して増える — 凍結 (設計 2026-12-23-harness-operations-design.md): 複数ペアに広げるとき
- 2026-12-29: 是正内容 — 前提が解消済み。scheduler の足は DB から読み (service.py の db_latest_1m_bar)、外部からの足の取得は ingest が銘柄と足の幅ごとに行うので、注文の数に比例しない。2026-12-29 に実サービスの部品を模擬の bridge で各 30 tick 動かした平均: 足は 1 銘柄あたり 1.1 回/tick で、注文 0・1・2 件とも同じ。気配を含む合計は、2 銘柄で建玉 1 + 指値 1 のとき 6.2 回/tick
