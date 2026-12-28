---
id: startup-error-shows-settings-line
title: 控えが無いとき、起動できない設定 file の行の値が journal に出る
status: 是正済
priority: 低
kind: 不具合
opened: 2026-12-27
closed: 2026-12-28
related: [settings-last-good-start]
---
# [startup-error-shows-settings-line] 控えが無いとき、起動できない設定 file の行の値が journal に出る

**状態**: 是正済 / **優先**: 低 / **種別**: 不具合

## 現象

使える控えが無く、設定 file が YAML として読めないと、起動の失敗の文に YAML の解釈器の文がそのまま入り、壊れた行の値が journal に出る。解釈器が例外を出す形では、traceback に値が出る。控えがあるときは出ない。受入の試験で見つけた。以前からの動き

## 原因

`setup/last_good.py` の `_read_file` が例外の文を `error` に入れて `service.py` が stderr に書く。例外の形は `choose` がそのまま送出する

## 処置案・裁定

行と列・理由の種類だけを出す。端末から直す人に要る情報 (行番号) は残す

## 修正内容

- 2026-12-28: 起動の失敗の文を、理由の種類・項目名・行と列だけで組み立てる。解釈器の例外も同じ形にし、終了コードは 78 にそろえた

## 経緯

- 2026-12-27: 起票。
- 2026-12-28: 是正内容 — 起動の失敗の文を、理由の種類・項目名・行と列だけで組み立てる。解釈器の例外も同じ形にし、終了コードは 78 にそろえた
