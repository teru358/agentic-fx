---
id: rd-b11-notice-and-current-state
title: 通知と現在状態の表示の残り
status: 凍結
priority: 低
kind: 保守
opened: 2026-12-05
closed: null
related: [rd-b6-v2-identity-weekly-judgment, rd-b8-paper-dd-record-only, rd-b9-data-outage-protection-replay, harness-operations]
frozen: 2026-12-30
frozen_from: 実装待ち
---
# [rd-b11-notice-and-current-state] 通知と現在状態の表示の残り

**状態**: 凍結 / **優先**: 低 / **種別**: 保守

## 現象

目的: 操作不要と現在障害を明瞭にし、通知経路を揃える。

含む差分 ID と要点 (出典: 差分表):
- C24 (§13.3): 欠測分断・rebase 表示を自動 DD 作動・仮想 HWM・三状態・V2 ラベルに対応 (M)
- C25 (§13.4): 再起動まで現在障害に固定する表示を、現在の健全性と過去障害を分けて自動回復を反映 (M)
- C26 (§13.4): daemon 直送を bot が使えない障害専用へ。通常の失敗は構造化 event へ統合、paper DD は操作不要の文面 (M)

前提の束: B6、B8、B9

危険: 主に観測面。event 配送失敗で取引を巻き戻さないこと。規模 3M・約13 file。

正本の節: §13.3、§13.4 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

優先 (第3期): 束の定義と順序は差分整理の「一緒に入れる束」「推奨の順序」による。

吸収したチケット (3 件、各 id と現象の要点):
- bot-discord-log-template-inventory (discord.py 内部の log を安全な固定 code に写す保守契約を作る): pinned の discord.py 2.7.1 の logger name と record.msg の template を棚卸しし、必要な診断…
- legacy-discord-webhook-notify-removal (旧 discord.enabled + .env webhook の簡易通知を廃止する): service には旧 discord.enabled + DISCORD_WEBHOOK_URL の簡易通知が配線されたまま。ops の notif…
- ops-bot-display-residuals (ops bot の表示まわりの残余 (CAS 不一致後の終端 edit が 1 回のみ、承認単位 Lock の表が増え続ける)): afx-ops T6 bot の codex 6 周目で残った Low 2 件。(1) 再投稿の CAS 不一致後に送った投稿を NO_LONGER_…

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — 累積の警告を今の障害から外し、残りは本番で要る例が無い (2026-12-30 利用者が了承)
- 2026-12-30: 再開の条件 — 直った失敗が表示に残って読み違えるとき

## 経緯

- 2026-12-05: 起票。
- 2026-12-24: 関連: [rd-b6-v2-identity-weekly-judgment, rd-b8-paper-dd-record-only, rd-b9-data-outage-protection-replay, harness-operations] — 設計 2026-12-23-harness-operations-design.md の段 1・2 で扱う: 「今の障害」と「過去の障害」の区別 (C25) を MCP の稼働状況の土台にする。画面の部分は凍結
- 2026-12-30: 状態: 設計待ち、優先: 中 — 前提の rd-b6 が閉じた。次に設計する
- 2026-12-30: 状態: 実装待ち、優先: 低、題名: 凍結: 通知と現在状態の表示の残り — 累積の警告を今の障害から外した。残りを凍結した (利用者が了承): 一度の失敗が再起動まで残る表示 (`HealthLatch`。原因の失敗は 8 月からの log に 0 件)、旧 webhook の通常の直送の撤去 (`discord.enabled` が false なら送られない)、回復後に届く古い障害の通知の文面。C24 と paper DD の文面は済み。discord.py のテンプレートの棚卸しは不要。afx が止まったときの Discord への知らせは、今は不要 (利用者)。再開の条件: 直った失敗が表示に残って読み違える、旧 webhook を使い始める、または古い通知で呼ばれる例が出る
- 2026-12-30: 凍結 (前の状態: 実装待ち)
