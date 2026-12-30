---
id: mt5-import-window-before-data-start
title: --from がデータ開始より前だと importer が停止する
status: 凍結
priority: 低
opened: null
closed: null
related: []
backfilled: true
source_section: 未完了
kind: 不具合
frozen: 2026-12-30
frozen_from: 裁定待ち
---
# [mt5-import-window-before-data-start]

**状態**: 凍結 / **優先**: 低 / **種別**: 不具合

## 現象・原因・処置案 (tickets.md からの移行、原文)

[mt5-import-window-before-data-start] `--from` がデータ開始より前だと bridge が最古バー 1 本を要求窓外で返し importer が fail-closed で停止 (`バー time=... が要求窓 [...] の外`)。運用回避は最古日以降を指定。importer 側で「窓外の最古バーを空扱い」にするかは要判断。小

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: 初回の取込だけに関わる
- 2026-12-30: 再開の条件 — 新しい銘柄の取込で止まったとき

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-02: 状態: 裁定待ち、優先: 低、題名: --from がデータ開始より前だと importer が停止する — 仕分け (2026-10-02、現物で成立を確認): 窓外の最古バーを空扱いにするかの判断が要る。運用回避は最古日以降を指定。 根拠: mt5_import.py:152-157 が窓外のバーで ValueError を出す fail-closed のまま。
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-12-05: 見送り理由 — 束 rd-b10-history-auto-sync に統合して閉じる
- 2026-12-15: 状態: 裁定待ち — rd-b10 の実装では扱わなかったので、個別のチケットに戻す (2026-12-15)
- 2026-12-24: 優先: 低、題名: 凍結: --from がデータ開始より前だと importer が停止する — 凍結 (設計 2026-12-23-harness-operations-design.md): 初回取込
- 2026-12-30: 凍結 (前の状態: 裁定待ち)
