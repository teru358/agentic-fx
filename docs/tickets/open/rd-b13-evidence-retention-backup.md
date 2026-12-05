---
id: rd-b13-evidence-retention-backup
title: 証跡保持と backup
status: 設計待ち
priority: 低
kind: 保守
opened: 2026-12-05
closed: null
related: [rd-b6-v2-identity-weekly-judgment]
---
# [rd-b13-evidence-retention-backup] 証跡保持と backup

**状態**: 設計待ち / **優先**: 低 / **種別**: 保守

## 現象

目的: 保存された評価を追え、整合した組へ戻せるようにする。

含む差分 ID と要点 (出典: 差分表):
- C28 (§15.2): archive 上限で古い mission ディレクトリを削除し参照 path を消す GC を変更。監査・評価に必要な参照先を保持または耐久保管先へ (M)
- A06 (§15.3): 日次 online backup・成功7世代・状態/配備版対応・復元検査 (L、対応記録は B6 後)

前提の束: A06 の対応記録は B6 後

危険: 復元時の状態・承認・配備版整合に触れる。規模 1L+1M・約7 file。C28 は早めに。

正本の節: §15.2、§15.3 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

優先 (第3期): 束の定義と順序は差分整理の「一緒に入れる束」「推奨の順序」による。

吸収したチケット (0 件、各 id と現象の要点):
- なし

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-12-05: 起票。
