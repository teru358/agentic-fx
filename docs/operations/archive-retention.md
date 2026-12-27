# archive の保持と容量の警告

改善の試行で作る候補の写し (`plugins/_archive/<mission>/<hash>/`) の扱い。

## 保持
- 候補台帳 (`candidate_archives`) に行のある写しは消さない。承認の有無・不合格・非提出を問わない。手でも消さない (web の変更表示、床の再計測、承認詳細が読む)。
- 起動時に消すのは作成途中の `.tmp-*` だけ。台帳に行の無い final (孤立 final) は報告だけで消さない。
- 件数による削除は無い (設定 `improve.archive_max_missions` は廃止)。

## 容量の警告
- 容量は起動時に 1 回数える (稼働中は数え直さない)。`afx ctl status` の archive の警告は「起動時 (時刻) の値」で、daemon を長く動かすと実際の容量は表示より増えている。再起動すると数え直す。対象は数字名の mission dir 配下の全ファイル (INDEX.md を除く)。
- 総量が目安 `improve.archive_max_bytes` を超える (等しいだけでは警告しない) と、activity `archive_over_threshold` が 1 行出て、`afx ctl status` に警告が出る。改善は止まらず、何も消えない。
- 対処は次のどちらか。
  - 目安を上げる (`config/settings.yaml` を変えて daemon を再起動)。
  - 台帳に行の無い残骸 (孤立 final・`.tmp-*`・`.stale-*`) だけを整理する。
    - 先に daemon (`systemctl --user stop afx`) を止め、台帳 (candidate_archives) を照合し直して、行の無いものだけを整理する。稼働中は、公開途中の final や作成途中の `.tmp-*` が台帳に行の無い状態に見える。
- 「計測失敗」の表示は、数える途中で列挙や stat に失敗したことを示す。表示の総量は不完全。原因は `logs/activity.log` の `archive_measure_failed` を見る。掃除の失敗 (`plugin_sweep_failed`) とは別に数えるので、掃除が落ちても容量は表示される。

## 設定の版 8 への移行
- 版 7 の設定では daemon が起動しない (使える控えがあれば、最後に動いた設定で起動し、新しい取引は止まる)。`afx init` の移行だけの経路で差分を確認して書き換える (廃止キーが外れる)。書き換え前の控えは `config/settings.yaml.bak-*` に残る。
- 旧版のコードへ戻すときは、その控えを `config/settings.yaml` に戻す (新しい版のままだと旧 daemon は起動を拒否する)。
- 旧版に戻すと、起動時の件数・容量による削除が再開し、台帳に行のある写しも消える。
