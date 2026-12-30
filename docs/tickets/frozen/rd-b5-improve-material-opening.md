---
id: rd-b5-improve-material-opening
title: 改善材料と探索の開放
status: 凍結
priority: 低
kind: 保守
opened: 2026-12-05
closed: null
related: [rd-b4-holdout-removal-full-period-floor, rd-x-improve-tool-responses]
frozen: 2026-12-30
frozen_from: 実装待ち
---
# [rd-b5-improve-material-opening] 改善材料と探索の開放

**状態**: 凍結 / **優先**: 低 / **種別**: 保守

## 現象

目的: 失敗・成績・ニュース・反応を次の仮説に使えるようにする。

含む差分 ID と要点 (出典: 差分表):
- D04 (§8.2): holdout 保護目的の日時・端点・成績・理由・反応統計根拠の遮断を削除。秘密・不正文字・サイズ検査は維持 (M)
- A04 (§8.2): 改善用の認可読取経路を追加 (保存ニュース、経済指標・反応、signal、intent/gate/order、試行・承認理由・週次評価を出所付きで) (L)
- C11 (§8.1): 成功・失敗・中断を原因と数値を識別できる次周材料へ (M)
- C12 (§8.3): strategy 内の指標自前計算禁止を解除。相関・時間足・symbol 探索を封印境界から切り離す (M)
- C13 (§8.3): 2系列 indicator の入力契約・宣言・時刻整合・必要窓・欠落注記 (L、後続でもよい)

前提の束: B4 (C13 は後続でもよい)

危険: 読取権限の拡張。秘密・任意 DB アクセス・配備権限は増やさない。規模 2L+3M・約18 file。

正本の節: §8.1〜8.3 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

優先 (第2期): 束の定義と順序は差分整理の「一緒に入れる束」「推奨の順序」による。

吸収したチケット (6 件、各 id と現象の要点):
- improve-mission-output-not-persisted (改善 mission の出力 (output_json / transcript) が DB に残らない): improvement_runs 69 件に対して missions.output_json は 0 件、transcript_json は空配列。直…
- improvement-runs-backlog-id-on-failure: (低、run7 観測 E) 失敗 mission では `improvement_runs.backlog_id` が NULL のままで選択 bac…
- indicator-forward-response-evaluation (指標の計算値を数学的な計算にかけ、通貨ペアの傾向を改善 agent に見せる分析の道具): 改善ループは「仮説 → 戦略 → backtest の売買成績」で 1 回に 1 仮説しか確かめられず、探索の効率が悪い。指標は検証なしで作れるため、…
- multi-input-indicator-relations (多入力 indicator: 2 銘柄の生系列から関係 (相関・スプレッド・β) を指標として計算する): 現状の indicator は 1 系列の frame しか受けず、2 銘柄の関係を見る戦略は strategy 側で自前計算するしかない。指標同士 …
- primary-transcript-lost-on-timeout: (低) timeout→段B 追撃経路で primary の transcript (tool 64 件) が保存されず消える
- reference-series-additional-sources (参照系列の取得先を MT5 以外に広げる (金利など)): 参照系列の本束 (設計 2026-10-25-reference-series-design.md) は MT5 ブローカーが配信する symbol …

## 原因

## 処置案・裁定

## 修正内容

## 凍結

- 2026-12-30: 理由 — holdout を残すので全面の開放はやめ、要る 2 つだけ行った (2026-12-30 利用者が了承)
- 2026-12-30: 再開の条件 — 項目ごとの条件を 2026-12-30-improve-material-design.md の 3 節に書いた。そのどれかが起きたとき

## 経緯

- 2026-12-05: 起票。
- 2026-12-25: 関連: [rd-b4-holdout-removal-full-period-floor, rd-x-improve-tool-responses] — 前の回の申し送り (300 字、成績の値は伏せる)、利用者の課題の優先、試行の表の短縮を先に入れた (2026-12-25-improve-handoff-design.md)。数値・人の却下理由・反応の開放は holdout の廃止の後
- 2026-12-30: 状態: 実装待ち、優先: 低 — 凍結。holdout を残すので全面の開放はやめ、直近 90 日の成績を prompt から外すことと、戦略の中の指標の計算を許すことだけ行った。残り (過去の成績の数値の引き継ぎ、境界より前の signal・取引・ニュースなどの読取、2 系列の indicator、指標の分析の道具、参照系列の取得元の追加) と再開の条件は 2026-12-30-improve-material-design.md §3
- 2026-12-30: 凍結 (前の状態: 実装待ち)
