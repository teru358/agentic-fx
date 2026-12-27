---
id: graceful-stop-waits-mission
status: 是正済
priority: 低
opened: null
closed: 2026-12-27
related: [selftest-loop-no-cutoff, mission46-selftest-loop, llama-swap-contention, improve-admission-selftest-flake-needs-restart]
backfilled: true
source_section: 未完了
kind: 不具合
---
# [graceful-stop-waits-mission]

**状態**: 是正済 / **優先**: 低 / **種別**: 不具合

## 現象・原因・処置案 (tickets.md からの移行、原文)

[graceful-stop-waits-mission] (低) graceful stop が走行中 improve mission の timeout (最大 60 分) を待つ (m53 で 17.5 分)。[selftest-loop-no-cutoff] self-test 修正ループ (同一テスト書き換え ≈25 往復) の早期打ち切り無し ([mission46-selftest-loop] と同根)。[llama-swap-contention] trade と improve の取り合い (#54 timeout、継続観測)

## 修正内容

- 2026-12-27: 停止の合図を隔離の自己試験まで渡した。2026-12-27 に 855a81ca で配備

## 経緯

- 2026-09-29: `.superpowers/sdd/plan10-plan/tickets.md` から機械移行 (backfilled)。状態は移行時の判定。
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-11-07: 関連: [selftest-loop-no-cutoff, mission46-selftest-loop, llama-swap-contention, improve-admission-selftest-flake-needs-restart] — improve-admission-selftest-flake-needs-restart から申し送り: admission の canary / 自己試験 (verify_backend の echo 用の専用 stop Event、verify_backend.py:606-608) に service の停止が伝わらない。是正で自己試験が improve 要求のたびに走りうるので、停止の伝播はこちらで WorkerRunner の stop_event と合わせて設計する
- 2026-12-27: 残りは、隔離の自己試験 (`improve_canary.run_selftest`) に停止の合図が渡らないこと。settings-last-good-start の設計 §11 で直す。
- 2026-12-27: 停止の合図を自己試験まで渡した。使い捨ての unit の受入で、自己試験の最中の停止は 11.2 秒から 2.0 秒、反映は 13.5 秒から 5.9 秒 (各 1 回)。直す前も 600 秒は待たなかった。改善が走っている間の反映は、設計どおり改善の終わりを先に待つので、自己試験も打ち切らない (待ちの上限を超えれば反映せずに戻る)。
- 2026-12-27: 是正内容 — 停止の合図を隔離の自己試験まで渡した。2026-12-27 に 855a81ca で配備
