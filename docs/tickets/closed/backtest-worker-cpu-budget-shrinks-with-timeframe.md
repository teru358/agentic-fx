---
id: backtest-worker-cpu-budget-shrinks-with-timeframe
status: 是正済
priority: 中
opened: 2026-09-20
closed: 2026-12-25
related: [product-vision-grown-by-its-user, improve-runner-choice]
backfilled: true
source_section: 未完了
kind: 不具合
---
# [backtest-worker-cpu-budget-shrinks-with-timeframe]

**状態**: 是正済 / **優先**: 中 / **種別**: 不具合

## 現象・原因・処置案 (tickets.md からの移行、原文)

**[backtest-worker-cpu-budget-shrinks-with-timeframe] 起票 2026-09-20 (重要度: 高、案 A の実機 mission #87 で発覚、再現済 `tmp/plan-a/debug-87/report.md`)**: **再観測候補 2026-09-28: 9/25 18:00 UTC 頃の改善 mission で `holdout.run_in_sample` → `SandboxError: plugin worker exited unexpectedly (EOF)` の traceback 7 回 (`logs/agentic.log` 4450 行付近)、同型か要確認。** strategy の backtest は plugin worker 1 プロセスを再生全体で使い回すので、`plugin.sandbox_session_cpu_sec` (既定 60、RLIMIT_CPU = プロセス寿命の累積) が実質「1 バックテストの CPU 予算」になり、timeframe が細かいほど静かに足りなくなる (実測 1h/依存 2 本 = 9.9 秒、15m/依存 3 本 = 64 秒 → カーネルが SIGKILL)。しかも (T1) worker の stderr は DEVNULL・終了コードは `_kill()` で上書きされ死因がどこにも残らない、soft==hard なので SIGXCPU でなく SIGKILL (T2) agent には無情報の `backtest_failed` しか返らず同じ失敗を予算が尽きるまで繰り返す (T3) 恒久策 = N 評価ごとに worker を張り替えて予算を再生の長さから独立させる (T4) 失敗時も `backtest_cpu` を activity.log に。[[product-vision-grown-by-its-user]] の「失敗の理由が読める」に直結。暫定 = `plugin.sandbox_session_cpu_sec` を引き上げて再起動

## 修正内容

- 2026-12-25: 呼び出し 2,000 回ごとに worker を作り直し、上限を 1 回の重さに掛かるようにした。再生 1 本の合計は 600 秒まで。設計 2026-12-25-long-run-small-fixes-design.md 1 節

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-23: 優先: 中 — 2026-10-23 棚卸し: 症状は cpu_limit 分類で読め、暫定値 120 で運用中。高 → 中
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-11-08: 優先: 高 — 2026-11-08 再観測: 手動の改善 #3370〜3373 のうち 3 回が worker_cpu_limit (120 秒) で評価できずに終わった。11-01 以降 12 回で、ほぼすべて参照系列 (EURUSD・XAUUSD・US500 など) を使う strategy。通常の依存 2 本の strategy は 15〜25 秒で、参照系列のものだけ 5〜10 倍遅い (activity の backtest_cpu)。参照系列の処理の効率を先に実測で調べる。優先を中から高へ
- 2026-11-08: 状態: 実装中 — 原因 (2026-11-08 実測、tmp/inv-refcpu/report.md): worker の _align_indicator_to_main (plugin/worker.py:166) が strategy の窓の行ごとに align_reference を呼び、毎回参照系列の sort と終了時刻の計算をやり直す (1 回約 90 µs、O(N))。1 eval の worker CPU が参照なしの 3〜6 倍 (#3372 全期間 72.2 秒が本番 71.95 秒と一致)。処置 (利用者承認): 並べ替えと終了時刻の計算を 1 回にし searchsorted で一括に引く。旧関数との突き合わせ test で意味を固定。worker の張り替え (恒久策) は別に残す
- 2026-11-08: 状態: 設計待ち、優先: 中 — 参照系列の整列をベクトル化した (worker の _align_indicator_to_main → reference.align_reference_rows、align_reference はその wrapper)。#3372 の候補の全期間の worker CPU は 72.2 → 11.6 秒、#3373 相当は約 138 → 15.4 秒で、上限 120 秒に収まる。新旧の突き合わせ test と変異で意味を固定。レビュー codex 1 周目・/code-review high・閉鎖確認。残り: worker の張り替え (恒久策) と 15m・依存 3 本の症状は未着手。優先を高から中へ
- 2026-11-08: 関連: [product-vision-grown-by-its-user, improve-runner-choice] — 2026-11-08 利用者の観測: CPU 上限は主に手動の改善で起きる (週次は 1 回だけ)。改善モデルを luna から terra にしてから頻発 (terra は参照系列を使う重い strategy を作りやすい)。参照系列の整列の是正を配備した後、利用者が同じ文言で手動の改善を試して様子を見る
- 2026-12-25: 是正内容 — 呼び出し 2,000 回ごとに worker を作り直し、上限を 1 回の重さに掛かるようにした。再生 1 本の合計は 600 秒まで。設計 2026-12-25-long-run-small-fixes-design.md 1 節
