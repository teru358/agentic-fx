# afx の direct exec user unit 運用

`afx init` は `~/.config/systemd/user/afx.service` を設置します。unit は `WorkingDirectory=<root>` を指定し、`main.py --daemon` を direct exec します。対話シェルや screen は使いません。

ログアウト後も動かすには user linger が必要です。`afx init` の案内に従って確認・有効化し、状態は `loginctl show-user "$USER" -p Linger` で確認します。

日常操作:

```bash
systemctl --user status afx
systemctl --user restart afx
journalctl --user -u afx
afx ctl status
```

承認、方針、改善の操作は `afx ctl` を入口にします。bot / web / notify は `afx ops <feature> enable` で有効化します。詳細は [操作 API と afx ctl の運用](ops-api-2026-10-09.md) を参照してください。

起動ガードは、ops の有効化が途中なら rc 75、初期設定の確定途中なら rc 76 でサービスを停止します。marker を残した操作を同じ入口から再実行して収束させてください。

## 設定 file で起動できないとき

正常に 1 周動いた設定は `data/last-good-settings.json` に控えます。`config/settings.yaml` が読めない・検査に通らない・その内容で前の起動に失敗したときは、この控えで起動します。控えが無いか使えなければ、これまでどおり止まります (設定の誤りは 78)。

- 控えで動く間は、SL・TP・期限などの建玉の保護だけを続け、新しい取引は始めません。Discord と `afx_health` の障害 `settings_fallback` で、日時と理由を知らせます。
- 直すには、`config/settings.yaml` を直して「反映して」と頼みます。控えと同じ内容に戻せば、再起動しなくても取引を再開します。コメントや空白だけの違いは、同じ内容とみなします。
- 起動に失敗した file の印は `data/settings-start-failed.json` です。同じ内容をもう一度試すには、反映を頼むか、この file を消して起動し直します。

## 止まったときの知らせ

`afx init` は `afx.service` と一緒に `~/.config/systemd/user/afx-alert.service` を置きます。

- 異常終了は `RestartMode=direct` で自動的に再起動し、途中では知らせません。再起動しない終了 (75・76・78) と、30 分に 20 回を超えて起動を繰り返して止まったときだけ、`OnFailure=` が Discord の webhook へ 1 行送ります。`systemctl --user stop` でも、後始末が時間内に終われば送りません。停止の待ちが時間切れになると、手で止めた場合にも 1 行送ります。`systemctl --user restart` でも同じで、afx はそのまま起動します。systemd が 254 未満 (または版を確認できない) ときは、`RestartMode` と `OnFailure` を置かず、この知らせは出ません (`afx init` の結果に注記します)。
- 送り先は daemon の通知と同じで、`config/settings.yaml` の `discord.enabled` と `DISCORD_WEBHOOK_URL` (環境変数、無ければ `.env`) です。設定 file から `discord.enabled` を読めなければ、最後に動いた設定の控えの値を使います。結果は `journalctl --user -u afx-alert` に固定語 (`sent` / `send_failed` / `webhook_disabled` / `webhook_not_set` / `config_unreadable`) で残ります。
- scheduler の処理が 10 分以上進まないと、daemon は自分で異常終了して再起動します。異常終了の後の起動では「異常終了の後に再開しました」と通知します (1 時間に 1 回まで)。停止要求 (signal・対話の終了) で止まって致命的エラーが無ければ、停止が時間切れでも通知しません。
- 起動の回数が上限に達した後に手で起動するには、先に `systemctl --user reset-failed afx` を実行します。
- webhook へ送れないときと、機械の電源断は知らせられません。

## ニュースと経済指標の収集

- 取得は資金保護の処理とは別に裏で走ります。ニュースの源が遅くても、SL・TP の確認や承認は待ちません。経済指標の取得中は、新しい取引判断の開始だけを最長 2 分待ちます。
- ニュースの 1 回が次の予定 (30 分後) を過ぎても終わらなければ、activity に `news_cycle_overdue` を 1 回残し、異常の一覧に出ます。`systemctl --user restart afx` で再起動してください。
- 停止のときは取得の終了を最長 45 秒待ちます。残れば停止の時間切れとして扱います。
- 取り込んだ記事は、見出しと本文の先頭 (各 300 字まで、URL は `[URL]`) を DB の `news_records` に期限なく残します。取引判断・改善・振り返りには渡しません。記録できなかったときは activity の `news_record_failed` に残り、収集は続きます。
- `feed` の源の記事は、発表から 48 時間以上たったもの (発表時刻が無いか、時刻帯の略号を読めないときは、知ってから 48 時間以上たったもの) を取り込みません。除いた数は activity の `collected` の `old` です。

## 設置済みの unit の更新

以前の版で設置した unit には知らせの設定がありません。更新は次の手順です。

```bash
systemctl --user stop afx
uv run afx init        # unit の差分が出たら y。旧 unit は <名前>.bak-<時刻> に退避されます
systemctl --user start afx
systemctl --user show afx.service -p OnFailure -p RestartMode -p StartLimitIntervalUSec -p StartLimitBurst
systemctl --user cat afx-alert.service
```

`RestartMode=` は systemd 254 以降で有効です。古い版はこの行を無視します。

停止または再設置するときは `systemctl --user stop afx` の後に `afx init` を再実行します。初回設定を作り直すには `scripts/first-run-reset.sh` を使います。
