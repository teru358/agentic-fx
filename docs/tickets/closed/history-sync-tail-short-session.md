---
id: history-sync-tail-short-session
title: 短縮取引の翌日は履歴の照合が保留のままになり、案内も効かない
status: 是正済
priority: 高
kind: 不具合
opened: 2026-12-15
closed: 2026-12-24
related: [rd-b10-history-auto-sync, harness-operations]
---
# [history-sync-tail-short-session] 短縮取引の翌日は履歴の照合が保留のままになり、案内も効かない

**状態**: 是正済 / **優先**: 高 / **種別**: 不具合

## 現象

照合の前に直前 2〜3 開場時間の既存の足 24 本を求めるが、開場時間の暦は CFD の短縮取引と毎日の休止を開場と数える。2026-11-26・27 の短縮取引のため、JP225・US500・USOIL・XAUUSD の 11-27・11-29・11-30 が inspection_insufficient / tail_exceeds_limit で保留になり、--until-done や --day を繰り返しても進まない。XAUUSD の 11-26 は前日の 23:00 UTC の足が 1 本無いだけで上限 3 時間を 5 分超えて保留。案内は afx history import を勧めるが、取得元にも足が無いので効かない。年末年始の短縮取引でも起こりうる。足の追加は別の経路 (自動取得) で済んでおり、評価は ready のまま。併せて、同期の記録の finished_at が started_at と同じ時刻になり、所要時間 (実測 888 秒) が分からない

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-24: 照合に使う直前の足を最大 5 暦日前まで探し、同期の終わりの時刻を実際の経過で記録する。決着済みの食い違いが残る件は history-sync-settled-conflict-still-listed へ分けた。関係する test はすべて成功

## 経緯

- 2026-12-15: 起票。
- 2026-12-15: 状態: 設計待ち — status の「既にある足と違う」の行は自動取得が数えた本数を出すため、衝突を記録・決着した後も消えず、--day での取り直しを勧め続ける (2026-12-15 に 14 件を決着した後も残ることを確認)
- 2026-12-24: 優先: 高、関連: [rd-b10-history-auto-sync, harness-operations] — 設計 2026-12-23-harness-operations-design.md の仕分けで先に続ける: 年末年始の短縮取引でも起こりうる
- 2026-12-24: 是正内容 — 照合に使う直前の足を最大 5 暦日前まで探し、同期の終わりの時刻を実際の経過で記録する。決着済みの食い違いが残る件は history-sync-settled-conflict-still-listed へ分けた。関係する test はすべて成功
