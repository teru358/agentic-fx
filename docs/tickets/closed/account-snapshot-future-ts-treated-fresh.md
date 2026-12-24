---
id: account-snapshot-future-ts-treated-fresh
title: 時計が戻ると未来時刻の口座 snapshot が新鮮と扱われ続ける
status: 是正済
priority: 高
kind: 不具合
opened: 2026-11-19
closed: 2026-12-24
related: [web-ui-charts-equity-indicators, harness-operations]
---
# [account-snapshot-future-ts-treated-fresh] 時計が戻ると未来時刻の口座 snapshot が新鮮と扱われ続ける

**状態**: 是正済 / **優先**: 高 / **種別**: 不具合

## 現象

`S/core/accounting.py` の `current_account` は `now − ts > 10 分` だけを陳腐化とみなし、ts が未来 (差が負) の行を新鮮とする。`record_snapshot` は `now < 最新の ts` の挿入を拒否するので、壁時計が大きく戻る (NTP の補正、手動の変更) と新しい snapshot が書けず、古い equity が時計が追いつくまで新鮮として DD 判定・約定停止の判定に使われる (fail open)。performance API の今の状態も同じ関数を使うので同じ値を出す。直す方向: 未来の ts を陳腐化 (fail closed) として扱い、時計の逆行を activity と通知に出す。daemon と表示を同じ規則で直す。2026-11-19 チャートの段の閉鎖確認で発見

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-24: 1 分を超えて未来の口座記録を古いと扱う。時計が戻っても建玉の保護を続け、始まりと終わりを知らせ、価格などの取得予定を数え直す。関係する test はすべて成功

## 経緯

- 2026-11-19: 起票。
- 2026-12-24: 優先: 高、関連: [web-ui-charts-equity-indicators, harness-operations] — 設計 2026-12-23-harness-operations-design.md の仕分けで先に続ける: 資金保護。時計が戻ると古い口座値を新鮮と扱う
- 2026-12-24: 是正内容 — 1 分を超えて未来の口座記録を古いと扱う。時計が戻っても建玉の保護を続け、始まりと終わりを知らせ、価格などの取得予定を数え直す。関係する test はすべて成功
