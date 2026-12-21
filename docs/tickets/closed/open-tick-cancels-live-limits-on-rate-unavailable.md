---
id: open-tick-cancels-live-limits-on-rate-unavailable
title: 開場の最初の tick で換算レートが取れないと、期限内の指値も取り消す
status: 是正済
priority: 中
kind: 不具合
opened: 2026-12-21
closed: 2026-12-21
related: [rd-b9-data-outage-protection-replay]
---
# [open-tick-cancels-live-limits-on-rate-unavailable] 開場の最初の tick で換算レートが取れないと、期限内の指値も取り消す

**状態**: 是正済 / **優先**: 中 / **種別**: 不具合

## 現象

開場直後は bridge の時刻規則が未確認で気配が取れないことがある。そのとき予約の再検証が換算レートを取れず、当該ペアの pending_fill を期限を見ずに rate_unavailable で全部取り消す (scheduler の予約の再検証、test_scheduler に同じ挙動の test がある)。週末を跨いだ期限内の指値が週明けに消え得る。2026-12-21 は期限切れの 1 件だったので実害なし。

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-21: 予約の再検査で換算レートが取れない pair があれば、集計・取消に進まずその tick の約定を止め、予約は残して期限の規則に従わせる (正本 §6.1 に追記、C12)。記録は pair ごとに取れなくなったとき 1 回。取消を期待していた既存 test 5 本を書き換え (取消失敗の伏せ字の test は経路ごと無くなったので削除)、止まる → 戻ると trim の後に約定・期限で失効・開場直後の time_rule_unverified・記録の回数の test を追加。新旧で 9 本が赤 → 緑。

## 経緯

- 2026-12-21: 起票。
- 2026-12-21: 是正内容 — 予約の再検査で換算レートが取れない pair があれば、集計・取消に進まずその tick の約定を止め、予約は残して期限の規則に従わせる (正本 §6.1 に追記、C12)。記録は pair ごとに取れなくなったとき 1 回。取消を期待していた既存 test 5 本を書き換え (取消失敗の伏せ字の test は経路ごと無くなったので削除)、止まる → 戻ると trim の後に約定・期限で失効・開場直後の time_rule_unverified・記録の回数の test を追加。新旧で 9 本が赤 → 緑。
