---
id: rd-x-config-reload
title: 設定の変更を確認つきで反映する
status: 是正済
priority: 中
kind: 機能
opened: 2026-12-06
closed: 2026-12-27
related: [settings-hot-reload-safe-keys, rd-b2-entry-settings-cleanup]
---
# [rd-x-config-reload] 許可した設定だけを daemon 再起動なしで再読込する (afx ctl config reload)

**状態**: 是正済 / **優先**: 中 / **種別**: 機能

## 現象

正本 §4.2・§14 の設定再読込 (認証済みの明示操作、許可キーは runner 各役割の backend・model、全体検証、job として受付、admission 再検証、走行中 Mission は旧版で完走) が未実装。旧チケット settings-hot-reload-safe-keys の要望 (モデル切替のたびの再起動で改善の繰返し job が中断する) を正本の範囲に絞って引き継ぐ。差分表に行が無かったため C29 として追加

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-27: 設定の反映を、依頼 → 検査 → 確認画面の承認 → 再起動で入れた (b64dd1d5)。使い捨ての unit での通し試験 85 項目に合格し、2026-12-27 に配備した。起動できない設定になったときの戻し方は settings-last-good-start で扱う

## 経緯

- 2026-12-06: 起票。
- 2026-12-24: 優先: 低、題名: 凍結: 許可した設定だけを daemon 再起動なしで再読込する (afx ctl config reload) — 凍結 (設計 2026-12-23-harness-operations-design.md): 設定変更は承認つきの再起動で足りる
- 2026-12-27: 優先: 中、題名: 設定の変更を確認つきで反映する — 凍結を外した。設計は docs/superpowers/specs/2026-12-27-settings-restart-design.md。再起動での反映を先に作る
- 2026-12-27: 是正内容 — 設定の反映を、依頼 → 検査 → 確認画面の承認 → 再起動で入れた (b64dd1d5)。使い捨ての unit での通し試験 85 項目に合格し、2026-12-27 に配備した。起動できない設定になったときの戻し方は settings-last-good-start で扱う
