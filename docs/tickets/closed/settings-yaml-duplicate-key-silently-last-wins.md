---
id: settings-yaml-duplicate-key-silently-last-wins
title: settings.yaml の重複キーは黙って後の値が効く
status: 是正済
priority: 中
opened: 2026-10-02
closed: 2026-11-22
related: [deploy-cli-config-error-traceback]
kind: 不具合
---
# [settings-yaml-duplicate-key-silently-last-wins] settings.yaml の重複キーは黙って後の値が効く

**状態**: 是正済 / **優先**: 中 / **種別**: 不具合

## 現象

pyyaml の safe_load は重複キーを後勝ちにする。手編集で同じキーを 2 回書くと、見ている行と効いている値がずれる (2026-10-02 実測)。

## 原因

## 処置案・裁定

起動時の検証で重複キーを検出して拒否し、行番号を示す。初期設定ウィザードの事前検査と同じ部品を使う。

## 修正内容

- 2026-11-22: settings の読込み (load_settings_text) で重複キーを検出し、キーと行番号つきの ConfigError にする。検出関数は config へ移し、setup.settings_edit はそこから import する。test_duplicate_settings_keys_fail_with_key_and_line_numbers・test_settings_examples_have_no_duplicate_keys で固定。本番の settings.yaml に重複キーが無いことは 2026-11-22 に確認済み。

- 2026-11-22 (レビューを受けて): 自己参照の anchor で止まらないよう訪問済みの node を覚え、scalar の key は (tag, 値) で比べる (`1` と `'1'` は別)。受け入れた限界 (検査が無かった従来より弱くはない): merge key の配列 (`<<: [ {...} ]`) の中の重複は見ない、YAML が同じ key として構築する別表記 (`true`/`True`、`1`/`01`) は重複と見なさない。必要になれば SequenceNode の走査と構築後の値での比較を足す。

## 経緯

- 2026-10-02: 起票。
- 2026-10-25: 種別: 不具合 — 種別を付与
- 2026-10-29: 関連: [deploy-cli-config-error-traceback] — 2026-10-29 棚卸し: 関連を束ねる先に張る
