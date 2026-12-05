---
id: status-pending-bridge-step-on-datafeed-degraded
title: status の未完の手順が data degraded で bridge 未接続を誤案内する
status: 見送り
priority: 中
kind: 不具合
opened: 2026-11-28
closed: 2026-12-05
related: []
---
# [status-pending-bridge-step-on-datafeed-degraded] status の未完の手順が data degraded で bridge 未接続を誤案内する

**状態**: 見送り / **優先**: 中 / **種別**: 不具合

## 現象

afx ctl status の「未完の手順」は data_state が degraded なら bridge_not_connected (「MT5 bridge はまだつながっていません。接続後に afx init を再実行」) を出す (src/agentic_fx/setup/pending_steps.py の bridge_plan 判定)。取得が回復して再開待ち・起動直後の観測待ちでも出るため、同じ画面の「次の操作」(data resume / 操作不要) と矛盾し、運用者に不要な afx init を促す。2026-11-28 の epoch 77 で観測

## 原因

## 処置案・裁定

## 修正内容

## 経緯

- 2026-11-28: 起票。
- 2026-12-05: 見送り理由 — 正本で解決済みのため閉じる (§4.1 データ停止を理由に初期導入をやり直させない・§7.2 degraded 廃止)
