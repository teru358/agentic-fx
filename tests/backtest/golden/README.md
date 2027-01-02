# Backtest golden-v2

`golden-v1.json` は段階 2 の基線として残す。`golden-v2.json` は固定した
USDJPY の合成 1 分足（三日間）、固定 settings、
固定 start/end、in-process の `IntentSource`、fresh in-memory DB から作る
段階 1 の観測基線です。plugin subprocess は使いません。

再生成は worktree で次を実行します。

```bash
PYTHONPATH=src VIRTUAL_ENV="$PWD/.venv" \
UV_CACHE_DIR=/tmp/claude-1000/uv-bis1 \
PYTHONPATH=src uv run --no-sync python -m tests.backtest.golden.generate
```

v1 は現行の先頭足規則をそのまま記録します。段階 3 で先頭足規則を変更した際は、
その変更を説明したうえで v2 として生成・置換します。fixture は SL、TP、及び
kill switch のラッチを含むため、空の kill-switch 観測面は golden 不一致になります。

| 差分分類 | 許容対象 |
| --- | --- |
| pre-decision | `first_decision_at(v2)` より前の snapshots / kill-switch event |
| derived | その期間の signal に由来する order と、その order に連なる equity 点 |

上記に機械分類できない差分は失敗です。機械分類は
`tests/backtest/test_golden_diff_v1_v2.py` が実行し、件数を固定値として
pin する (ずれたら本表も更新すること)。

## golden-v1 → golden-v2 差分分類 (機械検証済み・段階 3)

| 分類 | 件数 |
| --- | --- |
| pre-decision snapshots | 60 |
| pre-decision equity_curve | 59 |
| pre-decision kill_switch_events | 0 |
| derived orders | 0 (このシナリオでは全シグナルが first_decision_at(v2) 以降由来のため該当なし) |
| 分類不能 | 0 |

段階 3 の先頭足規則 (A2) により、golden-v2 の `first_decision_at` は v1 の
`start` (12:00) から `13:00` へ後ろ倒しになった。差の実体は「12:00〜12:59
の warmup 中、v2 では Scheduler が動かないため snapshots/equity_curve の
観測記録が作られない」ことのみで、orders・metrics は逐語一致した。

## golden-v2 → golden-v3 差分分類

v2 は保持する。v3 は replay kill-switch 評価規約を正とし、既存 fixture
期間内には次の市場再開がないため auto-release と snapshot 追加はない。

| 分類 | 件数 |
| --- | ---: |
| added_metric_keys | 2 |
| removed_duplicate_activity_events | 1 |
| changed_existing_values | 0 |
| unexpected_added_rows | 0 |
| unclassified | 0 |

`tests/backtest/test_golden_diff_v2_v3.py` が上表と、9 種の不許可差分を
機械検証する。分類不能が 1 件でもあれば golden は更新しない。

## golden-v3 → golden-v4 差分分類

v1〜v3 は残す。v4 は DD を止めずに記録のみにする再生規則 (`replay_rules: 2`)。
`kill_switch_events` は無く、`kill_switch_latches` は `dd_trips` に替わる。
orders と equity_curve は v3 と一致し、口座の流れに作動の cut が 1 行増え、作動以後の仮想 HWM が付け直される。
`tests/backtest/test_golden_diff_v3_v4.py` が機械分類する。

## golden-v4 → golden-v5 差分分類

v1〜v4 は残す。v5 は保護を足の時刻順に判定する再生規則 (`replay_rules: 3`)。この区間は日次決済にも
足の欠けにも当たらないので、orders・equity_curve・成績は v4 と一致する。決済した tick の口座の記録だけが、
決済の前の含み損益から決済の後の残高に替わる (保護が時価評価より先になったため)。
`tests/backtest/test_golden_diff_v4_v5.py` が機械分類する。

## golden-v5 → golden-v6 差分分類

v1〜v5 は保持する。v6 は指値約定直前に資金制約を再検査する規則 (`replay_rules: 4`)。
この fixture は成行注文 3 件だけなので、注文・口座記録 3,362 件・資金曲線・成績値の変更は 0 件。
変わるのは `metrics.replay_rules` の 3 → 4 の 1 項目だけ。
`tests/backtest/test_golden_diff_v5_v6.py` が、それ以外の差分が無いことを検証する。

## golden-v6 → golden-v7 差分分類

v1〜v6 は保持する。上記の生成手順は現行の golden を作る。
注文に発注時の換算レート (`entry_quote_rate`) の列が増えただけで、再生規則は版 4 のまま。
この fixture は決済通貨と口座通貨が同じなので、値はすべて 1.0。
`tests/backtest/test_golden_diff_v6_v7.py` が、この列を除くと v6 と一致することを検証する。

## golden-v7 → golden-v8 差分分類

v1〜v7 は保持する。v8 は、参照系列の 4 時間足・日足で市場の休みの時間を欠けとみなさない規則 (`replay_rules: 5`)。
この fixture は参照系列を使わないので、変わるのは `metrics.replay_rules` の 4 → 5 の 1 項目だけ。
`tests/backtest/test_golden_diff_v7_v8.py` が、それ以外の差分が無いことを検証する。

## golden-v9 → golden-v10 差分分類

v9 は保持する。v10 は、日次決済の時刻を銘柄ごとの設定 (既定は区切りの 15 分前) にした規則 (`replay_rules: 7`)。
この fixture の建玉は期限にかからないので、変わるのは `metrics.replay_rules` の 6 → 7 の 1 項目だけ。
`tests/backtest/test_golden_diff_v9_v10.py` が、それ以外の差分が無いことを検証する。

## golden-v10 → golden-v11 差分分類

v10 は保持する。注文に約定時の換算レート (`fill_quote_rate`) の列が増えただけで、再生規則は版 7 のまま。
この fixture は決済通貨と口座通貨が同じなので、値はすべて 1.0。
`tests/backtest/test_golden_diff_v10_v11.py` が、足した行を除くと v10 と byte 一致することを検証する。

## 成績の期間と偏りの key

`compute_metrics` が `eval_days`・`month_blocks`・`month_blocks_active`・`month_blocks_peak` を返すようになった。
再生の規則と結果は変わらないので版は上げず、v11・eurusd-v1・5m-v1 の `metrics` にこの 4 行を足した。

## golden-eurusd-v1

円の口座で EURUSD を再生した基線。建玉の間と、指値の発注から約定までの間に USDJPY が動く。
`python -m tests.backtest.golden.generate_eurusd` で作り、`tests/backtest/test_golden_eurusd.py` が逐語の一致と手計算との一致を見る。

## golden-5m-v1

USDJPY・5 分足の成行と指値の基線。`python -m tests.backtest.golden.generate_5m` で作り、`tests/backtest/test_golden_5m.py` が逐語の一致を見る。
口座通貨への換算を入れる前のコードで作ったものと、`fill_quote_rate` の列を除いて一致する。
