# 評価の入力の写し (backtest の再現) の運用

設計は `docs/superpowers/specs/2026-12-29-backtest-reproducible-input-design.md`。

## 保存と容量

- 評価を始めるたびに `ohlcv_history` を `data/agentic.db` の `history_chunks`・`history_snapshots`・`history_snapshot_chunks` に写します。中身が同じ月は共有し、履歴が変わった月だけ増えます。
- 写しは消しません。塊の合計が 1 GB を超えると保存のたびに warning を出します。
- 評価の間だけ `data/eval-tmp/` に一時 DB を作り、終われば消します。異常終了で残った dir は起動時に掃除します。掃除に失敗すると `logs/activity.log` に `eval_tmp_sweep_failed` が残ります (起動は続きます)。
- 評価の途中で履歴が直されると (時刻の修復・置換)、承認の依頼は作りません。評価し直してください。改善の回では通知の理由が履歴の準備中になります。
- 保存・復元の前に空き容量を確かめ、足りなければその評価を始めません (`free space`)。`data/` の空きを確保してください。
- 塊が壊れていると `digest mismatch` で始まりません。現在の履歴で代用はしません。

## 回し直し

```
afx backtest rerun <run id>
```

- run に残した履歴・評価時刻・設定・依存の版で 2 回再生し、前の結果と並べます (`*` は差のある項目)。何も書きません。
- コードや数値ライブラリの版が当時と違えば、先に「違い:」として出します。
- 入力の記録が無い run (この機能より前)、候補や指標の当時の版が残っていない run、戦略なしの基準の行は、理由を出して終わります (rc 1)。
- 2 回の結果が食い違うときは「入力だけでは決まらない plugin」と出します (rc 1)。
