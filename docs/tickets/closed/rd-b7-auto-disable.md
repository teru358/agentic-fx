---
id: rd-b7-auto-disable
title: 不合格版の自動 disable
status: 是正済
priority: 低
kind: 保守
opened: 2026-12-05
closed: 2026-12-28
related: [rd-b6-v2-identity-weekly-judgment, rd-b9-data-outage-protection-replay, harness-operations]
---
# [rd-b7-auto-disable] 不合格版の自動 disable

**状態**: 是正済 / **優先**: 低 / **種別**: 保守

## 現象

目的: 条件を満たす不合格版の停止操作を不要にする。

含む差分 ID と要点 (出典: 差分表):
- A05 (§9.4): 評価ID・hash・配備世代固定の自動 disable を追加。共通 lock で再照合し、同世代の未約定指値だけを取消・再試行、約定禁止にする (L、約10 file)

前提の束: B6、B9

危険: 注文取消・約定可否・世代照合に触れる。単独で入れる。

正本の節: §9.4 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

優先 (第3期): 束の定義と順序は差分整理の「一緒に入れる束」「推奨の順序」による。

吸収したチケット (0 件、各 id と現象の要点):
- なし

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-28: 2026-12-24 の裁定 (自動では止めず、停止を提案して承認を待つ。返事が無ければ週次で出し直す) のとおり、週次の停止の提案と指値の取消しを段 6-1・6-3 で実装し、2026-12-26 に配備した (2026-12-25-supervision-and-requests-design.md 3.3・3.4)。live にするときは決め直す

## 経緯

- 2026-12-05: 起票。
- 2026-12-24: 関連: [rd-b6-v2-identity-weekly-judgment, rd-b9-data-outage-protection-replay, harness-operations] — 利用者の裁定 (2026-12-24): 自動では止めず、停止を提案して承認を待つ。返事が無ければ週次で出し直す。live にするときは決め直す
- 2026-12-28: 是正内容 — 2026-12-24 の裁定 (自動では止めず、停止を提案して承認を待つ。返事が無ければ週次で出し直す) のとおり、週次の停止の提案と指値の取消しを段 6-1・6-3 で実装し、2026-12-26 に配備した (2026-12-25-supervision-and-requests-design.md 3.3・3.4)。live にするときは決め直す
