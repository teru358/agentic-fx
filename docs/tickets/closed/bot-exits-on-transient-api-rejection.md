---
id: bot-exits-on-transient-api-rejection
title: daemon API の一時的な非 200 で bot が終了し再起動されない
status: 是正済
priority: 高
kind: 不具合
opened: 2026-12-07
closed: 2026-12-24
related: [harness-operations]
---
# [bot-exits-on-transient-api-rejection] daemon API の一時的な非 200 で bot が終了し再起動されない

**状態**: 是正済 / **優先**: 高 / **種別**: 不具合

## 現象

負荷時に daemon API が limit_rejected (非 200) を返すと、bot が events_invalid として終了コード 78 で終わる。unit は 78 で再起動を止めるため、bot は手で起こすまで止まったまま (2026-12-06 19:20、判定の負荷中に発生)。一時的な拒否は待って再試行し、78 は設定の誤りなど直らない原因に限るべき。

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-24: 一時的な応答 (408・429・5xx) では待って再試行し、終わったときも systemd が起こす。daemon の入れ替わりで bot と web が戻ることを 2026-12-24 の配備で確認した (両 unit を手で起動。daemon だけを落とす試験は使い捨ての unit で実施)

## 経緯

- 2026-12-07: 起票。
- 2026-12-24: 優先: 高、関連: [harness-operations] — 設計 2026-12-23-harness-operations-design.md の段 1・2 で扱う: 呼ばれていない間の異常は通知だけが頼り。bot が止まったままになるのを先に直す
- 2026-12-24: 状態: 実装中 — /events の一時的な非 200 は待って読み直し、続くときは events_unavailable (79) で終える
- 2026-12-24: 是正内容 — 一時的な応答 (408・429・5xx) では待って再試行し、終わったときも systemd が起こす。daemon の入れ替わりで bot と web が戻ることを 2026-12-24 の配備で確認した (両 unit を手で起動。daemon だけを落とす試験は使い捨ての unit で実施)
