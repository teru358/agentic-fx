---
id: rd-b13-evidence-retention-backup
title: 証跡保持と backup
status: 実装中
priority: 低
kind: 保守
opened: 2026-12-05
closed: null
related: [rd-b6-v2-identity-weekly-judgment]
---
# [rd-b13-evidence-retention-backup] 証跡保持と backup

**状態**: 実装中 / **優先**: 低 / **種別**: 保守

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
- 2026-12-08: 状態: 実装中 — C28 を実装 (案 A): 候補台帳に行のある archive は件数・容量で消さない。件数上限キー improve.archive_max_missions を廃止し設定を版 8 へ。容量上限は削除ではなく警告の目安とし、起動時に総量・final 数・mission 数を数えて activity と status に出す (改善は止めない)。運用文書 docs/operations/archive-retention.md。A06 (日次 backup) は残るので open のまま
