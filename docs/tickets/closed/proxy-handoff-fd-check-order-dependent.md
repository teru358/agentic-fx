---
id: proxy-handoff-fd-check-order-dependent
title: fd の残りを調べる test が、fd が減ったときにも落ちる
status: 是正済
priority: 低
kind: 不具合
opened: 2026-12-26
closed: 2026-12-26
related: []
---
# [proxy-handoff-fd-check-order-dependent] fd の残りを調べる test が、fd が減ったときにも落ちる

**状態**: 是正済 / **優先**: 低 / **種別**: 不具合

## 現象

tests/egress/test_proxy_handoff.py の rigs は fd の集合が前と一致することを求める。先に回った test の fd が途中で回収されると、残りは無いのに落ちる (まとめて回したときに 1 回、単独では再現しない)。増えた分だけを見る形にする。

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-26: fd を前後で比べる test の直前に、先の test が残した循環参照を回収する (tests/conftest.py)。比べ方の厳しさは変えていない。同じ形の test_cli_launch_pins.py も束の分け方を変えたときに落ちた。

## 経緯

- 2026-12-26: 起票。
- 2026-12-26: 是正内容 — fd を前後で比べる test の直前に、先の test が残した循環参照を回収する (tests/conftest.py)。比べ方の厳しさは変えていない。同じ形の test_cli_launch_pins.py も束の分け方を変えたときに落ちた。
