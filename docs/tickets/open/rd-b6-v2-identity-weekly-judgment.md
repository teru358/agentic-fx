---
id: rd-b6-v2-identity-weekly-judgment
title: V2 identity と週次判定
status: 実装中
priority: 中
kind: 保守
opened: 2026-12-05
closed: null
related: [rd-b9-data-outage-protection-replay, strategy-attribution-and-shadow-evaluation, weekly-improve-rebacktests-deployed-strategies, weekly-plugin-inventory-notice]
---
# [rd-b6-v2-identity-weekly-judgment] V2 identity と週次判定

**状態**: 実装中 / **優先**: 中 / **種別**: 保守

## 現象

目的: 世代・観測起点・有効標本・判定根拠を追えるようにする。V2 は廃止対象ではなく、固定版・配備世代・週次判定を完成させる。

含む差分 ID と要点 (出典: 差分表):
- C18 (§9.3): 母集団・最低線・合否 / 保留規則を承認 digest に含め、候補・評価ID・依存・配備世代・注文所属世代を耐久的に結ぶ (L)
- C19 (§9.3): 世代全体の観測起点を別保存。signal 単位の重複除外と有効R母集団を固定。再配備・共通将来期間の候補数も表示 (L)
- C20 (§9.4): 符号・要確認表示を観測中/合格/不合格へ接続。欠測・後着矛盾を信頼性に反映し長期不足を一度通知 (M)

前提の束: C20 の uncertain 連携は B9 の後

危険: 保存・承認 digest・評価母集団の整合に触れる。規模 2L+1M・約14 file。

正本の節: §9.3、§9.4 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

優先 (第2期): 束の定義と順序は差分整理の「一緒に入れる束」「推奨の順序」による。

吸収したチケット (0 件、各 id と現象の要点):
- なし

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-05: 起票。
- 2026-12-29: 状態: 実装中 — 第 2 段 (週次の判定の起点・要確認の理由・表示の語) を実装中。設計は 2026-12-29-weekly-label-design.md。長い標本不足の通知は作らない
- 2026-12-29: 状態: 実装中 — 第 2 段 (週次の判定の起点・要確認の理由・表示の語) を配備した。残りは第 3 段 (承認と評価の結び付け、signal の配備世代)。始める前に要否を確かめる
