---
id: removed-pair-stops-position-protection
title: 建玉のある通貨を pairs から外すと保護が進まない
status: 是正済
priority: 高
kind: 不具合
opened: 2026-12-27
closed: 2026-12-27
related: [rd-x-config-reload]
---
# [removed-pair-stops-position-protection] 建玉のある通貨を pairs から外すと保護が進まない

**状態**: 是正済 / **優先**: 高 / **種別**: 不具合

## 現象

終わっていない注文がある通貨を settings の pairs から外して再起動すると、その通貨の 1 分足を取得しなくなり、SL/TP と期限の判定が進まない。build_registry が settings.pairs だけから取得の対象を作るため。code を読んで確認、再現は未実施

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-27: 終わっていない注文がある通貨が pairs に無ければ、起動時に「決済だけの通貨」として加え、知らせる (`core/close_only.py`)。価格の取得・監視・保護を続け、新規・判断・戦略は pairs だけを使う。pair_rules が無ければ記録に残る最後の実際の spread を使う。未約定の指値は起動時に取り消し、指値だけの通貨は価格を求めない。取得に失敗し続ける通貨が、ほかの通貨の 1 分足を止めないようにした。設計は `2026-12-27-settings-restart-design.md` §9

## 経緯

- 2026-12-27: 起票。
- 2026-12-27: 是正内容 — 終わっていない注文がある通貨が pairs に無ければ、起動時に「決済だけの通貨」として加え、知らせる (`core/close_only.py`)。価格の取得・監視・保護を続け、新規・判断・戦略は pairs だけを使う。pair_rules が無ければ記録に残る最後の実際の spread を使う。未約定の指値は起動時に取り消し、指値だけの通貨は価格を求めない。取得に失敗し続ける通貨が、ほかの通貨の 1 分足を止めないようにした。設計は `2026-12-27-settings-restart-design.md` §9
