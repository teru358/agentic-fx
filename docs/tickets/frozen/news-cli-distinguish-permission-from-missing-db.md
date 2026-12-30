---
id: news-cli-distinguish-permission-from-missing-db
title: afx news が root 未解決・権限不足も「DB がありません」と出す
status: 凍結
priority: 低
kind: 不具合
opened: 2026-10-25
closed: null
related: []
frozen: 2026-12-30
frozen_from: 設計待ち
---
# [news-cli-distinguish-permission-from-missing-db] afx news が権限不足・パス不備も「DB がありません」と出す

**状態**: 凍結 / **優先**: 低 / **種別**: 不具合

## 現象

afx news の add / enable / disable は、DB を開く操作の失敗を FileNotFoundError に写して「ニュース源を読めません (DB がありません)。」と出す (spec 2026-10-25-news-source-cli-design の §4 (2) の設計)。権限不足やパスの不備でも同じ文になり、原因が読み取れない。文面を権限エラーなどと分岐するか検討する。実装レビューの裁定で起票。

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 2026-12-23 の設計で後回しにした: CLI の使い勝手で、動作は正しい
- 2026-12-30: 再開の条件 — 利用者がこの操作で実際に困ったとき

## 経緯

- 2026-10-25: 起票。
- 2026-10-25: 優先: 中、題名: afx news が root 未解決・権限不足も「DB がありません」と出す — 2026-10-25 ユーザー実機: ~/project/finance で afx news add を実行 → root が cwd に落ちて「ニュース源を読めません (DB がありません)。」。原因 (AFX_ROOT / --root 未指定、上方探索で config/settings.yaml が見つからない) が読めない。案: root が cwd fallback で決まり、かつ config/settings.yaml も DB も無いときは「agentic-fx の root が見つかりません。AFX_ROOT か --root で指定してください (いまの root: <path>)」を固定文で出す (path は利用者の cwd なので秘密ではない)。権限不足の分岐と合わせて 1 束。
- 2026-12-24: 優先: 低、題名: 凍結: afx news が root 未解決・権限不足も「DB がありません」と出す — 凍結 (設計 2026-12-23-harness-operations-design.md): CLI の使い勝手
- 2026-12-30: 凍結 (前の状態: 設計待ち)
