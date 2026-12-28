---
id: rd-x-plugin-deploy
title: plugin 配備まわり (再ロック・命名・切替の整理)
status: 是正済
priority: 中
kind: 保守
opened: 2026-12-05
closed: 2026-12-28
related: [harness-operations]
---
# [rd-x-plugin-deploy] plugin 配備まわり (再ロック・命名・切替の整理)

**状態**: 是正済 / **優先**: 中 / **種別**: 保守

## 現象

目的: plugin の更新時再ロック、命名・引退・保有上限、切替・巻戻しの収束と検査を一本で扱う。

含む差分 ID と要点 (出典: 差分表):
- 正本の差分表 (B1〜B13) には無い実務上の束。個別の内容は下の吸収元を参照

前提の束: なし

危険: 個別の吸収元の注記に従う

正本の節: §10.3、§9.3 (docs/superpowers/specs/2026-12-05-agentic-fx-canonical-design.md)

吸収したチケット (8 件、各 id と現象の要点):
- indicator-update-dependent-relock-flow (指標更新時に依存する戦略の再ロックを手順化する): 指標が新版で承認されると、その指標を pin した戦略は pin 不一致になり、新規 signal 保存と新規エントリーが拒否される (plugin/…
- iw-r3-unverified-residuals (iw 3 周目で未検証のまま残った 3 点): 起票 2026-09-19 (iw 3 周目で「未検証」のまま残った 3 点、`tmp/review-20260919-iw-r3/review-r3…
- legacy-d-stage0-e (switch の resume 経路が symlink 版ディレクトリを resolve せず受理): switch.py resume 経路が .resolve() 無しで symlink 版ディレクトリを受理 (fresh 経路と非対称)。stage…
- plugin-naming-lifecycle-policy (plugin の命名・引退・保有上限の方針 (同名更新か新名作成か)): 改善で戦略・指標を同名で更新するか新名で作るかの方針が無い。利用者から「新しく作るほうが影響が少なく版管理の必要性が薄れる」との提起 (2026-10…
- reject-revert-without-live-classification: 起票 2026-09-20 (重要度: 低〜中、[switch-ops-hardening] 1 周目 codex terra/medium の指摘)…
- rollback-foreign-temp-link-sweep (foreign で終端した rollback の temp symlink を sweep の対象にする): rollback が temp symlink (.<name>.link-d<op_id>) を作った後に第三者の live 変更で foreign…
- switch-ops-code-review-r2-altitude (switch ops の重複コードや型の緩さの整理): 起票 2026-09-20 ([switch-ops-hardening] 2 周目 /code-review #3,4,6〜10、いずれも保守性で現…
- switch-ops-r2b-low-unpinned (版ディレクトリ検証の変異 3 本が未 pin、テスト名に旧版の名残): 起票 2026-09-20 ([switch-ops-hardening] 2 周目やり直しローカル LLM、束の diff 外の既存コード、変異は未…

## 原因

## 処置案・裁定

## 修正内容

- 2026-12-28: 切替の途中で止まった候補を却下しても、別の主体が変えた配備には触らず、記録だけを閉じる。版の dir がリンクなら承認の確定では認めず、書き終えた新しい版と入れ替える。版の置き場の実体が plugins の外なら、承認も作成も削除もしない。配備の停止・再評価・巻戻しの検査は変えていない。書き終えて公開前に落ちた作業用の版を、再試行と起動時の掃除で消せるようにした。残り: 掃除残しのリンク 1 種と保守性だけの項目は見送り。signal の重複は relock-duplicates-signal-on-same-bar、命名の方針は plugin-naming-and-retention-policy へ分けた

## 経緯

- 2026-12-05: 起票。
- 2026-12-24: 関連: [harness-operations] — 設計 2026-12-23-harness-operations-design.md の段 1・2 で扱う: 指標の更新後の再ロックなどは、専用の画面でなく手順書で扱う。収束の不具合だけコードで直す
- 2026-12-28: 優先: 中 — 指標の更新後の戦略の再ロックを、手順書 harness/skills/afx-plugin に書いた。残りは配備の収束の不具合
- 2026-12-28: 状態: 実装中 — 範囲を決めた (利用者の了承)。直す: 切替の途中で止まった候補を却下すると、その間に手で変えた配備まで戻す / 版の dir がリンクに替わっていると、再開だけが受け入れる。見送る: 掃除残しのリンク 1 種と、保守性だけの項目。別に扱う: 命名・保有上限の方針、再ロックの前後で同じ足の signal が 2 行できるか
- 2026-12-28: 是正内容 — 切替の途中で止まった候補を却下しても、別の主体が変えた配備には触らず、記録だけを閉じる。版の dir がリンクなら承認の確定では認めず、書き終えた新しい版と入れ替える。版の置き場の実体が plugins の外なら、承認も作成も削除もしない。配備の停止・再評価・巻戻しの検査は変えていない。書き終えて公開前に落ちた作業用の版を、再試行と起動時の掃除で消せるようにした。残り: 掃除残しのリンク 1 種と保守性だけの項目は見送り。signal の重複は relock-duplicates-signal-on-same-bar、命名の方針は plugin-naming-and-retention-policy へ分けた
