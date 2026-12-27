---
id: improve-selftest-counts-trade-worker
title: 改善の隔離の自己試験が、動いている取引判断の子を数えて不合格になる
status: 是正済
priority: 中
kind: 不具合
opened: 2026-12-27
closed: 2026-12-27
related: [improve-runner-choice]
---
# [improve-selftest-counts-trade-worker] 改善の隔離の自己試験が、動いている取引判断の子を数えて不合格になる

**状態**: 是正済 / **優先**: 中 / **種別**: 不具合

## 現象

コードを読んで見つけた。実際に起きた例は未確認。verify_backend は試験の後に daemon 全体の子孫を数え、1 つでも残っていれば not_reaped で落とす。取引判断の worker が動いている間に自己試験が終わると、CLI が正常でも不合格になる。run_selftest はこれを直らない不合格として返し、共有の判定が再起動まで覚えるので、同じ backend の週次の改善が止まる。起こり得るのは、稼働中に CLI が更新されて fingerprint が集合外になったとき。設定の反映の試し呼び (model_trial) には対処がある。直し方の案: 試験の worker と cgroup の回収で決める (improve-runner-choice の設計 4.2 で一緒に直す)

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-27: 隔離した自己試験の合否を、daemon 全体の子でなく試験の worker と cgroup の回収で決める (1b84669b、2026-12-27 配備)

## 経緯

- 2026-12-27: 起票。
- 2026-12-27: 状態: 実装中 — improve-runner-choice と一緒に直す
- 2026-12-27: 是正内容 — 隔離した自己試験の合否を、daemon 全体の子でなく試験の worker と cgroup の回収で決める (1b84669b、2026-12-27 配備)
