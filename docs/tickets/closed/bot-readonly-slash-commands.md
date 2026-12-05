---
id: bot-readonly-slash-commands
title: Discord bot に読み取り専用の slash command を足す
status: 見送り
priority: 低
opened: 2026-10-15
closed: 2026-12-05
related: [cli-surface-principle-and-reorg, news-source-cli-and-429-backoff]
---
# [bot-readonly-slash-commands] Discord bot に読み取り専用の slash command を足す

**状態**: 見送り / **優先**: 低 / **種別**: 機能

## 現象

運用状態を確認する手立てが少ない (2026-10-15 ユーザー指摘)。bot は event 通知と承認ボタンだけで、状態を自分から見に行けない。web は読み取り専用の設計があるが未実装。設計 (ユーザー承認): bot は afx ctl と同じ操作面 (操作 API) に乗るので、読み取り系を slash command で写す: /status (= afx ctl status: mode・残高・直近 mission・data・未完の手順)、/approvals (承認待ち一覧。決定はボタンの二段操作に限定し slash からは決めない)、/activity [n] [category]、/backlog。既存 BotClient を使い scope は読み取りだけ (status.read / events.read 等)、message_content intent は不要のまま、応答は ephemeral、guild / channel / allowlist 確認の後に defer してから worker thread で API を呼ぶ (afx-ops spec §3.2 の規律)。書き込み系 (policy add / backlog add) は載せない (別判断)。順序: afx news 束の後、web の前。afx-ops spec §3.2 に slash command の節と scope 表を追記

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-10-15: 起票。
- 2026-10-29: 優先: 低 — 2026-10-29 棚卸し: 承認の中身は通知 + web が先。bot の状態照会は後
- 2026-12-05: 見送り理由 — 正本で不要のため閉じる (§13.3 bot は通知と承認、状態は web Status (§4.1)。入口を増やさない (§2.1))
