---
id: rd-x-real-spread
title: 実 spread の保持と risk gate / plugin への供給
status: 是正済
priority: 中
kind: 保守
opened: 2026-12-05
closed: 2026-12-28
related: [rd-b9-data-outage-protection-replay]
---
# [rd-x-real-spread] 実 spread の保持と risk gate / plugin への供給

**状態**: 是正済 / **優先**: 中 / **種別**: 保守

## 現象

目的: bridge が返す実 spread を保持し、spread 込み RR の計算と plugin・判断 mission の読取に使う。spread の出所 (実測値か設定値か) は正本が未定。

含む差分 ID と要点 (出典: 差分表):
- 正本の差分表 (B1〜B13) には無い実務上の束。個別の内容は下の吸収元を参照

前提の束: なし

危険: 個別の吸収元の注記に従う

正本の節: §6.1、§7.1 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

吸収したチケット (2 件、各 id と現象の要点):
- plugin-sees-live-spread (plugin と判断 mission が実 spread を見られるようにする): spread が広い間に入るかどうかは戦略が判定することだが、判定の材料が渡っていない。bridge の気配応答は spread_points を返す…
- risk‑gate-rr-uses-configured-spread (risk gate の RR 計算が設定値の spread を使い、実 spread と乖離する): risk gate は RR (リスクリワード) の計算に設定上の想定 spread を使う。実 spread が想定より大きく広がっている間 (ロー…

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-28: 足ごとの spread を保存し、約定・SL/TP・再生・採点・plugin・判断 mission に使う (設計 2026-12-28-bar-spread-design.md C8)。過去分は MT5 が返せる範囲まで埋め、それより古い足は再生で時間帯別の平均で推定する。2026-12-28 に配備し、起動の条件の判定に合格、取引判断の材料に実測の spread が入ることを確かめた

## 経緯

- 2026-12-05: 起票。
- 2026-12-23: 関連: [rd-b9-data-outage-protection-replay] — 順序の裁定 (利用者): 先に実 spread を記録し、設定値を超える頻度を見てから、新規 open と指値の約定前の両方へ同時に入れる。それまで RR は大きく、損失額・総リスクは小さく見積もられ得る
- 2026-12-25: 状態: 設計待ち — 新しい記録は作らず、既に保存している signal_shadow の実測 (313 件中 26 件が設定値超、日本時間 6〜8 時台のみ) で頻度を確かめた。新規と指値の約定前へ同時に入れる設計を書いた: docs/superpowers/specs/2026-12-25-real-spread-design.md。足ごとの保存と、plugin・判断への供給はこのチケットに残す
- 2026-12-25: 状態: 実装中 — 設計 C3 を利用者が了承 (2026-12-25、作業用 branch での実装)。
- 2026-12-25: 状態: 設計待ち — 新規と指値の約定前の検査で、実測と設定値の大きいほうを使う実装を終えた (設計 2026-12-25-real-spread-design.md)。残りは足ごとの spread の保存と、約定・SL/TP・バックテストへの適用、plugin・判断 mission への供給
- 2026-12-28: 状態: 実装中 — 設計 2026-12-28-bar-spread-design.md C2 を利用者が了承 (2026-12-28、作業用 branch での実装)。足の spread の保存、約定・SL/TP・再生への適用、plugin・判断への供給
- 2026-12-28: 是正内容 — 足ごとの spread を保存し、約定・SL/TP・再生・採点・plugin・判断 mission に使う (設計 2026-12-28-bar-spread-design.md C8)。過去分は MT5 が返せる範囲まで埋め、それより古い足は再生で時間帯別の平均で推定する。2026-12-28 に配備し、起動の条件の判定に合格、取引判断の材料に実測の spread が入ることを確かめた
