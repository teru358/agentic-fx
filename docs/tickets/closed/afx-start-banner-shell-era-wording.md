---
id: afx-start-banner-shell-era-wording
title: afx の起動表示に shell 時代の「stop で終了」が残る
status: 是正済
priority: 低
kind: 保守
opened: 2026-12-07
closed: 2026-12-12
related: []
---
# [afx-start-banner-shell-era-wording] afx の起動表示に shell 時代の「stop で終了」が残る

**状態**: 是正済 / **優先**: 低 / **種別**: 保守

## 現象

daemon 起動時の表示が、対話 shell があった頃の「stop で終了」を案内する。今の停止手段は systemctl --user stop afx か afx ctl で、文言が実際の操作と合わない。

## 原因

起動画面の最後の行が build_splash の固定文で、daemon でも対話でも同じ「コマンドは help を参照。stop で終了。」を出していた。listener を開く前に組み立てるため、操作 API が使えるかどうかも文に反映できなかった。

## 処置案・裁定

## 修正内容

- 2026-12-12: 起動画面の最後の行を build_splash から外し、操作 API の listener を開いた後に起動の種類と API の可否で出すようにした。daemon は「操作は afx ctl、停止・起動は systemctl --user」、対話は「help で一覧。終了は Ctrl-C」、API が使えないときは afx ctl を案内せず直す先を示す。

## 経緯

- 2026-12-07: 起票。
- 2026-12-12: 是正内容 — 起動画面の最後の行を build_splash から外し、操作 API の listener を開いた後に起動の種類と API の可否で出すようにした。daemon は「操作は afx ctl、停止・起動は systemctl --user」、対話は「help で一覧。終了は Ctrl-C」、API が使えないときは afx ctl を案内せず直す先を示す。
