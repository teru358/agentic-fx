---
id: init-on-broken-state-leaves-setup-marker
title: 壊れた状態ファイルで afx init を打つと起動できなくなる
status: 凍結
priority: 低
kind: 不具合
opened: 2026-12-12
closed: null
related: [rd-b8-paper-dd-record-only]
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [init-on-broken-state-leaves-setup-marker] 壊れた状態ファイルで afx init を打つと起動できなくなる

**状態**: 凍結 / **優先**: 低 / **種別**: 不具合

## 現象

data/state/app_state.json が壊れたまま afx init を実行すると、導入中の印を書いた後の状態の更新が読取の例外で失敗し、印が残る。その後は正しい状態ファイルを戻しても、印のために起動を拒否する。案内は afx init の再実行だが、同じ失敗を繰り返す。

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: 初期設定の改善で、動いている環境には影響しない
- 2026-12-30: 再開の条件 — 初期設定を作り直すとき (ロードマップ順 11)、または新しい環境の導入で実際に困ったとき

## 経緯

- 2026-12-12: 起票。
- 2026-12-12: 状態: 設計待ち — 該当: setup/wizard.py の導入中の印の書込みと最後の store.update(initialized=True)、service.py の非対話の導入の同じ 2 か所。当面は復旧の文書で「壊れたファイルのまま afx init を打たない」と案内している。直すときは、印を書く前に状態ファイルを読めることを確かめる案と、失敗時に自分が書いた印を戻す案を比べる。
- 2026-12-24: 優先: 低、題名: 凍結: 壊れた状態ファイルで afx init を打つと起動できなくなる — 凍結 (設計 2026-12-23-harness-operations-design.md): 初期設定
- 2026-12-30: 凍結 (前の状態: 設計待ち)
