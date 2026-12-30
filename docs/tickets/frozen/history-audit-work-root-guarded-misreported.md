---
id: history-audit-work-root-guarded-misreported
title: 非配備版の監査で work_root を隔離の保護領域に置くと理由が worker_failed になる
status: 凍結
priority: 低
kind: 保守
opened: 2026-11-15
closed: null
related: [live-confirmed-bars-into-history]
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [history-audit-work-root-guarded-misreported] 非配備版の監査で work_root を隔離の保護領域に置くと理由が worker_failed になる

**状態**: 凍結 / **優先**: 低 / **種別**: 保守

## 現象

audit_non_deployed_version の work_root を data/ など改善隔離の保護領域 (data/・config/・logs/・~/.config) の下に置くと、隔離 worker の allowlist が allowlist_guarded で拒まれ、7 件とも worker_failed と出る (2026-11-14 の段 1b 1 回目)。置き場の誤りだと分からない。直し方の案: 監査の開始前に work_root を検査して理由付きで止める。運用手順 docs/operations/reevaluate-deployed-after-history-repair.md §8 に置き場の条件 (保護領域と plugins/ の外、例 tmp/ の下) を書く。

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: 理由の文言だけで、置き場を直せば監査は動く
- 2026-12-30: 再開の条件 — 監査をもう一度行うとき

## 経緯

- 2026-11-15: 起票。
- 2026-12-05: 見送り理由 — 束 rd-b10-history-auto-sync に統合して閉じる
- 2026-12-15: 状態: 設計待ち — rd-b10 の実装では扱わなかったので、個別のチケットに戻す (2026-12-15)
- 2026-12-24: 優先: 低、題名: 凍結: 非配備版の監査で work_root を隔離の保護領域に置くと理由が worker_failed になる — 凍結 (設計 2026-12-23-harness-operations-design.md): 理由の文言
- 2026-12-30: 凍結 (前の状態: 設計待ち)
