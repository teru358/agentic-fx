---
id: safe-error-url-regex-misses-ipv6-host
title: _safe_error の URL 伏せが IPv6 host の URL を全く伏せない
status: 是正済
priority: 中
kind: 不具合
opened: 2026-10-25
closed: 2026-11-22
related: [news-source-cli-and-429-backoff]
---
# [safe-error-url-regex-misses-ipv6-host] _safe_error の URL 伏せが IPv6 host の URL を全く伏せない

**状態**: 是正済 / **優先**: 中 / **種別**: 不具合

## 現象

`_safe_error.py` の `_URL_RE` は `[` `]` を URL 文字から除外しているため、`http://[2001:db8::1]:8080/path?key=…` のような IPv6 host の URL が one_line_error / safe_error_text で伏せられず、query に鍵があればそのまま表示・activity・通知へ出る。broker・bridge の経路にも及ぶ。afx news (spec 2026-10-25 v0.6) は regex に頼らない固定文の設計にしたので影響しないが、既存経路の穴として残る。是正案: `[`/`]` を host 部で許す regex に直し、IPv6 の fixture (bracket あり・port あり・query あり) を pin する。

## 原因

`_URL_RE` が `[` `]` を URL の文字から外していた。IPv6 の host (`[…]`) は URL として一致せず、query に `[]` があるとそこで URL が途切れ、後ろの値が残った (2026-11-22 実測: `http://[2001:db8::1]:8080/p?key=V` は何も伏せられず、`https://h/p?ids[]=1&key=V` は `<url>[]=1&key=V`)。

## 処置案・裁定

- 2026-11-22 利用者承認: URL の中で `[` `]` を許す。`[https://h/p]` が `[<url>` になる表示の崩れは許容し、伏せる側に倒す。

## 修正内容

- 2026-11-22 (レビューを受けて、利用者承認): 同じ種類の穴が `(` `)` `'` にも残っていた (`?x=(1)&key=V`・`?q=it's&key=V`)。URL を空白・`"`・`<>` の手前まで長めに取り、末尾の区切り (`'` `,` `.` `;` `:` `!` `?` と対応の無い `)` `]`) だけを置換の外に戻す形にした。scheme は任意の `scheme://` に広げた (wss など)。scheme の無い `host:port` は別チケット safe-error-schemeless-host-port-not-redacted。

- 2026-11-22: `_URL_RE` の除外文字から角括弧を外し、IPv6 host (括弧のみ・port・path と query)、query の `[]`、角括弧で囲んだ URL、引用符・丸括弧の前で終える既存の扱いを `tests/test_safe_error.py` で固定。

- 2026-11-22 (閉鎖確認を受けて): 末尾から戻すのは、直前の `'` `(` `[` に対応する閉じ 1 文字と、直後が空白か終わりの `.`/`,` 1 文字だけにした (記号で終わる値の末尾を残さない)。受け入れた限界: 戻した文字が値の一部なら最大 2 文字が残る、入れ子の囲みは外側 1 つしか戻さない (`((url))` → `((<url>)`)、URL にカンマで続く診断情報 (`,code=403`) も一緒に伏せる、空白・`"`・`<>` を含む未エンコードの値は後半が残る (従来から)。

## 経緯

- 2026-10-25: 起票。
