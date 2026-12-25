---
id: legacy-e2e-diag
title: codex 失敗の理由が stderr 最終行だけで、本当のエラーが読めない
status: 是正済
priority: 高
opened: 2026-08-30
closed: 2026-12-25
related: [harness-operations]
backfilled: true
source_section: 未完了
kind: 不具合
---
# [legacy-e2e-diag]

**状態**: 是正済 / **優先**: 高 / **種別**: 不具合

## 現象・原因・処置案 (tickets.md からの移行、原文)

[E2E-diag] codex_runner の失敗 reason が stderr 最終行のみで、実エラー (stdout JSON events の turn.failed / error) を拾わない。PATH aliases WARNING 誤誘導の根 (c2 と 2026-08-30 で計 3 回誤誘導)。turn.failed message を reason に昇格すべき

## 修正内容

- 2026-12-25: codex の失敗の event の文を理由の先頭に出し、終了コードと stderr の末尾を添える。同 4 節

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-02: 状態: 実装待ち、優先: 中、題名: codex 失敗の理由が stderr 最終行だけで、本当のエラーが読めない — 仕分け (2026-10-02、現物で成立を確認): turn.failed の message を reason に昇格する処置が未実施。 根拠: src/agentic_fx/runners 配下に turn.failed を拾う処理が無い (grep 0 件)。
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-12-24: 優先: 高、関連: [harness-operations] — 設計 2026-12-23-harness-operations-design.md の段 1・2 で扱う: codex の失敗の本当の理由が読めないと、監理で原因を見分けられない
- 2026-12-25: 是正内容 — codex の失敗の event の文を理由の先頭に出し、終了コードと stderr の末尾を添える。同 4 節
