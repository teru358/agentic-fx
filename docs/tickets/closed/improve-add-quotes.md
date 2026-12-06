---
id: improve-add-quotes
title: improve add がクォートを剥がさず表示が崩れる
status: 見送り
priority: 低
opened: null
closed: 2026-12-05
related: [sweep-empty-dirs]
backfilled: true
source_section: 未完了
kind: 不具合
---
# [improve-add-quotes]

**状態**: 見送り / **優先**: 低 / **種別**: 不具合

## 現象・原因・処置案 (tickets.md からの移行、原文)

[improve-add-quotes] cosmetic: `improve add` がクォートを剥がさない (`commands.py:189`)。[sweep-empty-dirs] cosmetic: sweep 後に空の `_staging/{34,38,40}` が残る

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-02: 状態: 実装待ち、優先: 低、題名: improve add がクォートを剥がさず表示が崩れる — 仕分け (2026-10-02、現物で成立を確認): cosmetic、sweep 後の空 _staging も残る可能性。 根拠: commands.py:36-46 _normalize_idea_display は制御文字除去と strip のみでクォートを剥がさない。
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-12-05: 見送り理由 — 束 rd-b2-entry-settings-cleanup に統合して閉じる
- 2026-12-06: B2 から外した。対話 shell の cosmetic。shell は D07 で縮むので見送りのまま
