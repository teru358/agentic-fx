---
id: rd-b12-auto-recovery-of-routine-failures
title: 承認後の配備の失敗を自動でやり直す
status: 凍結
priority: 低
kind: 保守
opened: 2026-12-05
closed: null
related: [rd-b6-v2-identity-weekly-judgment, harness-operations]
frozen: 2026-12-30
frozen_from: 実装待ち
---
# [rd-b12-auto-recovery-of-routine-failures] 承認後の配備の失敗を自動でやり直す

**状態**: 凍結 / **優先**: 低 / **種別**: 保守

## 現象

残りは C21 だけ (C22 は配備済み、C14 は improve-gate-reopen-without-restart に分けた)。

起票時の目的: cgroup 復旧・承認 retry・一時通信失敗の手作業を減らす。3件は別々に投入できる。

含む差分 ID と要点 (出典: 差分表):
- C14 (§8.3): 一度閉じると再起動まで開かない cgroup gate を、残存 worker 回収・隔離再検証後に自動再検査へ (M)
- C21 (§10.3): 一時失敗は後退付き自動 retry、土台変更は再検証・再提出して再承認へ (L、B6 後)
- C22 (§12.2): 一時的な provider・接続失敗を期限・鮮度内で再試行 (M)

前提の束: C21 は B6 後

危険: 隔離再成立と承認対象固定に触れる。

正本の節: §8.3、§10.3、§12.2 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

優先 (第1期): 束の定義と順序は差分整理の「一緒に入れる束」「推奨の順序」による。

吸収したチケット (1 件、各 id と現象の要点):
- approval-retry-button-always-shown (Discord の承認カードに Retry が常に出て、未承認の依頼では承認と同じになる): afx-ops の承認カード (afx-ops/afx_ops/gate/render.py:378-384 primary_view) は Appr…

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 本番の承認依頼と切替の記録に、無効や失敗で止まった例が無い (2026-12-30 利用者が了承)
- 2026-12-30: 再開の条件 — 土台の変更で依頼が無効になる、または承認後の配備が一時的な失敗で止まる例が出たとき

## 経緯

- 2026-12-05: 起票。
- 2026-12-07: 状態: 実装中 — C22: local runner の一時的な通信失敗 (接続の失敗 4 種・HTTP 502/503/504・model unloaded の応答) を、mission の期限内で 2 秒・5 秒の待ちを挟んで 2 回までやり直す (正本 C7 §12.2)。CLI backend は対象外。C14 は設計を作り直す (起動中の mission と回収の排他が要る)。C21 は B6 の後。
- 2026-12-24: 優先: 高、関連: [rd-b6-v2-identity-weekly-judgment, harness-operations] — 設計 2026-12-23-harness-operations-design.md の仕分けで先に続ける: C14 (走行中の改善の回収) と C22 (一時失敗の再試行) は無人運転の前提。C21 は B6 の後
- 2026-12-28: 状態: 設計待ち — C22 は配備済み。C14 は improve-gate-reopen-without-restart に分けて凍結。残りは C21 だけで、rd-b6-v2-identity-weekly-judgment の後 (roadmap 順 10) に行う (2026-12-28 利用者が了承)
- 2026-12-30: 状態: 実装待ち、優先: 低、題名: 凍結: 承認後の配備の失敗を自動でやり直す — 残りの C21 を凍結した (利用者が了承)。本番の plugin の承認依頼 168 件に無効になったものは無く、切替の記録 129 件もすべて完了している。再開の条件: 土台の変更で依頼が無効になる、または承認後の配備が一時的な失敗で止まる例が出る
- 2026-12-30: 凍結 (前の状態: 実装待ち)
