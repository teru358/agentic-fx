---
id: strategy-attribution-and-shadow-evaluation
title: 戦略ごとの帰属と影の評価 (共有建玉のまま戦略別の成績を出す)
status: 是正済
priority: 中
opened: 2026-10-16
closed: 2026-12-24
related: [improve-objective-filtered-signal-quality, bot-readonly-slash-commands, per-strategy-virtual-books, plugin-naming-lifecycle-policy]
---
# [strategy-attribution-and-shadow-evaluation] 戦略ごとの帰属と影の評価 (共有建玉のまま戦略別の成績を出す)

**状態**: 是正済 / **優先**: 中 / **種別**: 機能

## 現象

戦略 plugin は複数配備でき signal は全部 LLM に渡るが、orders / TradeIntent に発注元の戦略・signal の帰属が無く、ライブで「どの戦略が勝っているか」が測れない (改善ループの選別材料がバックテストだけ)。設計 (2026-10-16 ユーザー承認): 建玉は 1 冊のまま、(1) TradeIntent と orders に採用 signal id と主戦略の帰属 tag を持たせる、(2) 全戦略の signal を「建てていたら」で機械的に採点する影の帳簿 (entry = バー終値、exit = 戦略の規則か SL/TP、確定足で判定、スプレッド相当の固定コストを引く。LLM が採用しなかった signal も含む)、(3) 戦略別の勝率・PF・DD・採用率を afx ctl status (後に web / bot) で表示。影の成績は実約定を含まないので楽観側に出る旨を表示に添える。exit 規則が無い戦略の評価定義は設計で決める。これが per-strategy-virtual-books の着手条件 (勝ち筋 2 本以上) を測る土台

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-24: 戦略ごとの機械採点と週次の確定が本番で動いている (5 週分)。通知の残りは weekly-plugin-inventory-notice で扱う

## 経緯

- 2026-10-16: 起票。
- 2026-10-29: 関連: [improve-objective-filtered-signal-quality, bot-readonly-slash-commands, per-strategy-virtual-books, plugin-naming-lifecycle-policy] — 2026-10-29 棚卸し: 関連を束ねる先に張る
- 2026-11-20: 状態: 実装中 — 設計 docs/superpowers/specs/archive/2026-11-19-weekly-deployed-strategy-review-design.md C1 を利用者承認 (§6 は 6 件とも推奨どおり)。3 チケットを 1 設計の 3 段 (指標の棚卸しの読取面 / 戦略別の前方成績 = 機械採点 / 週次の確定・判定・停止の提案の通知) で実装する
- 2026-11-20: 状態: 実装中 — 段 2 (戦略別の機械採点の集計・日次 report の戦略別化・Performance の機械採点の表) を main に merge b7fde39c、2026-11-20 22:2x に afx と afx-ops@web/bot を再起動。週次の確定・判定・通知は段 3
- 2026-12-24: 是正内容 — 戦略ごとの機械採点と週次の確定が本番で動いている (5 週分)。通知の残りは weekly-plugin-inventory-notice で扱う
