---
id: research-user-agent-claims-unverified-url
title: 研究用取得の User-Agent が実在未確認の URL を名乗る
status: 是正済
priority: 中
opened: 2026-10-02
closed: 2026-11-22
related: []
kind: 不具合
---
# [research-user-agent-claims-unverified-url] 研究用取得の User-Agent が実在未確認の URL を名乗る

**状態**: 是正済 / **優先**: 中 / **種別**: 不具合

## 現象

improve.research.user_agent の既定 (config.py:319 と example) が、実在を確認していない URL を名乗っている。外向きリクエストの責任の所在が示せない。

## 原因

## 処置案・裁定

公開リポジトリの実 URL に揃える。ニュース取得の User-Agent (ticket news-fetch-no-user-agent-yahoo-429) と同じ値を共有する。

## 修正内容

- 2026-11-22: 研究用取得の User-Agent の既定を datafeed.user_agent.user_agent() (package の version と Repository) に揃え、settings.yaml.example も同じ値にした。本番の config/settings.yaml は旧い文字列を明示しているので、効かせるには利用者がその行を消すか直す。test_research_user_agent_default_matches_shared_user_agent で固定。

## 経緯

- 2026-10-02: 起票。
- 2026-10-25: 種別: 不具合 — 種別を付与
