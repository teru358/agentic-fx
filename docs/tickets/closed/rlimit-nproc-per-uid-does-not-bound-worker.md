---
id: rlimit-nproc-per-uid-does-not-bound-worker
title: RLIMIT_NPROC は uid 全体の値で worker の子プロセス数を縛れない
status: 是正済
priority: 低
opened: 2026-10-03
closed: 2026-12-25
related: []
kind: 不具合
---
# [rlimit-nproc-per-uid-does-not-bound-worker] RLIMIT_NPROC は uid 全体の値で worker の子プロセス数を縛れない

**状態**: 是正済 / **優先**: 低 / **種別**: 不具合

## 現象

plugin worker の RLIMIT_NPROC=512 は uid 全体のプロセス・スレッド数と比較される。この host では uid のスレッド数が 1022 あり、seccomp と無関係にスレッド生成が EAGAIN になる一方、NPROC を設定しても plugin の fork を縛れない (失敗も無視される)。plugin worker Landlock の設計中に確認 (2026-10-03、tmp/design-plugin-landlock/measure/)。

## 原因

## 処置案・裁定

子プロセスの生成は seccomp で拒否する (plugin worker Landlock の束)。NPROC は「worker 自身のスレッド生成を阻害しない値」に見直すか、設定しない。uid 全体の数が多い host で worker が起動できない事象の検知と文面を足す。

## 修正内容

- 2026-12-25: 固定の 512 をやめ、起動の直前の機全体の thread 数に 1,024 を足した値を worker と gate に掛ける。同 6 節

## 経緯

- 2026-10-03: 起票。
- 2026-10-05: 優先: 低 — 2026-10-05: process 生成は seccomp (fork/vfork/clone/execve EPERM) で閉じたことを E2E で確認。NPROC 512 は thread 可用性だけに効き、uid の task 数が多い host では worker 内で thread を作れない (単一 thread env で運用)。値の見直しだけが残る。
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-12-25: 是正内容 — 固定の 512 をやめ、起動の直前の機全体の thread 数に 1,024 を足した値を worker と gate に掛ける。同 6 節
