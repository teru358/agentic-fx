---
id: deploy-cli-config-error-traceback
title: afx の subcommand は設定不在・不正 YAML で traceback を出す
status: 是正済
priority: 中
opened: 2026-10-18
closed: 2026-11-22
related: [deployed-plugin-has-no-disable-or-rollback, cli-surface-principle-and-reorg]
kind: 不具合
---
# [deploy-cli-config-error-traceback] afx の subcommand は設定不在・不正 YAML で traceback を出す

**状態**: 是正済 / **優先**: 中 / **種別**: 不具合

## 現象

config/settings.yaml が無い、または YAML が壊れていると、afx plugin versions 以外の afx subcommand (history / backtest / plugin submit など) は ConfigError が例外境界の外で起きて traceback を出す。versions だけは T7 で code=config_error の 1 行に直した。他も同じ形 (rc 1、code 付き 1 行、何も作らない) に揃える。

## 原因

## 処置案・裁定

## 修正内容

- 2026-11-22: afx の subcommand は設定の読込みの ConfigError を全部 code=config_error の 1 行 (rc 1) で返す。初期化前の root には従来どおり afx init の案内 (rc 2) を先に出す (状態の確認は state の dir が無ければ何も作らない)。test_cli_reports_a_broken_settings_file_as_one_config_error_line で固定。

## 経緯

- 2026-10-18: 起票。
- 2026-10-25: 種別: 不具合 — 種別を付与
