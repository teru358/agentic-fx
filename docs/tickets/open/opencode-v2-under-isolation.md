---
id: opencode-v2-under-isolation
title: opencode 2.x を改善の隔離の下で動かす
status: 設計待ち
priority: 中
kind: 機能
opened: 2026-12-27
closed: null
related: [improve-runner-choice, opencode-node-modules-copytree]
---
# [opencode-v2-under-isolation] opencode 2.x を改善の隔離の下で動かす

**状態**: 設計待ち / **優先**: 中 / **種別**: 機能

## 現象

opencode 2.x では改善が走らない。1.x の引数 --pure・--dir が無く、run は常駐の service か、--standalone で自分自身を子の server (serve --stdio --port 0) として起こす形になった。隔離では CLI を memfd から起動しているので、子の起動が NotFound で落ちる (2.6.7 で確認)。いまは 2.x を backend_unavailable で断る

## 原因

## 処置案・裁定

決めること: (1) 子の server を隔離の中で起こせる実体の渡し方、(2) CLI から子の server への接続先 (動的な port) を、宛先の固定を緩めずに通せるか、(3) 使える道具。2.x は execute・automation などの組み込みが増えたので、tools を {"*": false, "afx_*": true} にして afx だけを開ける (隔離の外で、見える道具が afx だけになること・道具の呼び出し・-s での継続を確認済み)。隔離の境界を変えるので設計とレビューから始める

## 修正内容

## 経緯

- 2026-12-27: 起票。
- 2026-12-27: 合わせて直すもの — `opencode --version` の確認が TMPDIR に `.bun-*.so` と `opencode/` を残す。`settings.yaml.example` の opencode の文脈長の説明が実際と違う (llama-swap の `--ctx-size` でなく 1 スロットの n_ctx。MCP の設定反映では変えられない)
