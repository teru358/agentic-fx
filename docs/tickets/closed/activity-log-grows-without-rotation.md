---
id: activity-log-grows-without-rotation
title: activity ログが無期限に伸びる
status: 見送り
priority: 低
opened: 2026-10-04
closed: 2026-12-26
related: []
kind: 不具合
---
# [activity-log-grows-without-rotation] activity ログが無期限に伸びる

**状態**: 見送り / **優先**: 低 / **種別**: 不具合

## 現象

logs/activity.log に rotation / retention が無い。読み取りは末尾から有界にできるが、ファイル自体は伸び続ける (操作 API 設計レビュー r1 F14、activity.py:56)。

## 原因

追記のみで rotation の仕組みが無い。

## 処置案・裁定

サイズか日付で rotation し、保持期間を設定に持つ。監査の正は DB 側 (ops_requests) なので activity は人向けの投影として切り捨ててよい。

## 修正内容

## 経緯

- 2026-10-04: 起票。
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-12-25: 優先: 低 — activity が 8 MiB を超えたら着手する (正本 §15.2 の上限は 10 MiB)
- 2026-12-26: 見送り理由 — 本番の実測で 5 か月 3.7 MB (年 10 MB ほど)。読取りは末尾 4 MiB で止まり、切り替えると 7 日分の集計が 2 file をまたぐ。100 MB を超えるか、1 日の行数が普段の 10 倍を超える状態が続いたら見直す。設計 2026-12-26-stop-counts-and-env-read-design.md 2 節
