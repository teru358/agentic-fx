---
id: backtest-avg-r-currency-mismatch
title: backtest の avg_r が口座通貨の損益を quote 通貨のリスク額で割る
status: 是正済
priority: 中
kind: 不具合
opened: 2026-11-19
closed: 2026-12-29
related: [web-ui-charts-equity-indicators]
---
# [backtest-avg-r-currency-mismatch] backtest の avg_r が口座通貨の損益を quote 通貨のリスク額で割る

**状態**: 是正済 / **優先**: 中 / **種別**: 不具合

## 現象

`S/backtest/metrics.py:94-96` の R は `pnl / (|約定 − SL| × 数量 × 契約単位)`。分子の pnl は口座通貨 (`S/core/paper_broker.py:17-32` と backtest の rate_fn で換算)、分母は quote 通貨のまま。quote 通貨が口座通貨と違う pair (例: 口座 JPY で EURUSD) では換算率の倍だけ R がずれ、床の require_positive_avg_r・承認の数字・baseline_monitor に効く。今は pairs が USDJPY だけ (quote = 口座通貨) なので表に出ていない。非 JPY quote の pair を有効にする前に、分母を同じ時点の換算率で口座通貨にするか、換算できない注文を R 不明にする。2026-11-19 チャートの段の設計レビューで発見

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-29: 再生と本番で、口座通貨への換算の経路を共有した。注文に約定時の換算率を残し、R の分母をその率で口座通貨に直す。換算の足が期間に足りなければ始める前に断る。EURUSD の手計算の照合・USDJPY の不変・写しでの採用の検査を確認

## 経緯

- 2026-11-19: 起票。
- 2026-12-28: 状態: 設計待ち — 再生の開始時に、quote 通貨と口座通貨が違う組を失敗させた (backtest/runner.py)。取引 0 件の成績と見分けられる。約定時の換算は、その銘柄を使うと決めたときに作る。それまで延期 (利用者の了承)
- 2026-12-29: 状態: 裁定待ち、優先: 中 — 利用者が EURUSD への拡張の設計を了承。設計は 2026-12-29-replay-currency-conversion-design.md (C2)。実装の了承待ち
- 2026-12-29: 状態: 実装中 — 設計 C2 の実装を利用者が了承
- 2026-12-29: 是正内容 — 再生と本番で、口座通貨への換算の経路を共有した。注文に約定時の換算率を残し、R の分母をその率で口座通貨に直す。換算の足が期間に足りなければ始める前に断る。EURUSD の手計算の照合・USDJPY の不変・写しでの採用の検査を確認
