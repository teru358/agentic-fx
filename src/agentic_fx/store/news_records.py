"""取り込んだニュースの記録 (news_records 表)。

本番が読むのは、古い記事を除くためと既存の鍵を確かめるためだけで、記事の中身は読まない。
"""
from __future__ import annotations

import hashlib
import html
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable

TEXT_LIMIT = 300

# 平文化は、表示が崩れても URL や属性を残さない側に倒す
_UNESCAPE_LIMIT = 5
_ENTITY = re.compile(r"&#?[0-9A-Za-z]+;?")
# `<` の後 (空白を挟んでもよい) が英字・記号なら tag。「1.05 < 1.06」は残る
_TAG_START = re.compile(r"<\s*(?=[A-Za-z/!?])")
_TAG_NAME = re.compile(r"(/?)\s*([A-Za-z0-9]*)")
_BLOCK_TAGS = frozenset("""
address article aside blockquote br caption dd div dl dt figcaption figure footer
h1 h2 h3 h4 h5 h6 header hr img li main nav ol p pre section table td th tr ul
""".split())
_HIDDEN_TAGS = frozenset({"script", "style"})

# URL を探す範囲。括弧と `'` は全角も含めて URL の中にもあるので切らない
_TOKEN = re.compile(r"""[^\s"<>]+""")
_SCHEME = re.compile(r"(?<![A-Za-z0-9+.\-])[A-Za-z0-9+.\-]*://")
_NETWORK_PATH = re.compile(r"//(?=[^/])")
# scheme の無い `host.tld/…`・`host.tld?…` の、host の末尾
_HOST_END = re.compile(r"(?<=[\w\-])\.[A-Za-z]{2,}\.?(?::[0-9]*)?(?=[/?])")


def _tag_end(text: str, start: int) -> int:
    """tag の `>` の次の位置。閉じない tag と閉じない引用符は、文の終わりまで。"""
    i, previous = start, ""
    while i < len(text):
        char = text[i]
        if char == ">":
            return i + 1
        if char in "\"'" and previous == "=":
            close = text.find(char, i + 1)
            if close < 0:
                break
            i = close
        if not char.isspace():
            previous = char
        i += 1
    return len(text)


def _after(text: str, mark: str, start: int) -> int:
    found = text.find(mark, start)
    return len(text) if found < 0 else found + len(mark)


def _strip_tags(text: str) -> str:
    """tag を属性ごと除く。script と style は中身も除く。"""
    parts, position = [], 0
    while (opened := _TAG_START.search(text, position)) is not None:
        parts.append(text[position:opened.start()])
        start = opened.end()
        if text.startswith("!--", start):
            position = _after(text, "-->", start + 3)
            continue
        if text.startswith("![CDATA[", start):
            position = _after(text, "]]>", start)
            continue
        closing, name = _TAG_NAME.match(text, start).groups()
        name = name.lower()
        position = _tag_end(text, start)
        if name in _HIDDEN_TAGS and not closing:
            end = re.compile(rf"</\s*{name}", re.IGNORECASE).search(text, position)
            position = len(text) if end is None else _tag_end(text, end.end())
        elif name in _BLOCK_TAGS:
            parts.append(" ")
    parts.append(text[position:])
    return "".join(parts)


def _strip_markup(text: str) -> str:
    """tag を除き、文字参照を 1 段戻すことを、変わらなくなるまで繰り返す。

    先に戻すと、属性の中の参照が引用符や `>` になって tag の範囲がずれる。
    上限を過ぎても変わるなら、残る参照から後ろを除く。
    """
    for _ in range(_UNESCAPE_LIMIT):
        text = _strip_tags(text)
        restored = html.unescape(text)
        if restored == text:
            return text
        text = restored
    text = _strip_tags(text)
    if html.unescape(text) == text:
        return text
    return text[:_ENTITY.search(text).start()]


def _hide_url(match: re.Match) -> str:
    """区切りまでの 1 語の中の URL を、始まりから語の終わりまで `[URL]` にする。"""
    token = match.group()
    starts = [found.start() for found in (_SCHEME.search(token), _NETWORK_PATH.search(token))
              if found is not None]
    host = _HOST_END.search(token)
    if host is not None:
        start = host.start()
        while start and (token[start - 1].isalnum() or token[start - 1] in "_-."):
            start -= 1
        # `user:password@host` は前も残さない
        starts.append(0 if start and token[start - 1] == "@" else start)
    return token[:min(starts)] + "[URL]" if starts else token


def plain_text(raw: str) -> str:
    """tag を除き、URL を `[URL]` に替え、空白を詰めた平文 (切る前)。"""
    return " ".join(_TOKEN.sub(_hide_url, _strip_markup(raw)).split())


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


Key = tuple[str, str]


def record_key(rag_id: str, title: str) -> Key:
    """(article_key, title_key)。照合・既存の確認・書き込みで同じ鍵を使う。"""
    return _sha256(rag_id), _sha256(plain_text(title))


@dataclass(frozen=True, slots=True)
class NewsRecord:
    key: Key
    source_name: str
    title: str
    summary: str
    published_at: str | None
    known_since: str
    first_seen_at: str


def make_record(*, rag_id: str, source_name: str, title: str, body: str,
                published: datetime | None, known_since: str,
                now: datetime) -> NewsRecord:
    return NewsRecord(
        key=record_key(rag_id, title), source_name=source_name,
        title=plain_text(title)[:TEXT_LIMIT], summary=plain_text(body)[:TEXT_LIMIT],
        published_at=None if published is None
        else published.astimezone(timezone.utc).isoformat(),
        known_since=known_since, first_seen_at=now.astimezone(timezone.utc).isoformat())


def known_since(conn: sqlite3.Connection, keys: Iterable[Key]) -> dict[Key, str]:
    """記録のある鍵と、その記事を知った時刻。"""
    found = {}
    for key in keys:
        row = conn.execute(
            "SELECT known_since FROM news_records WHERE article_key=? AND title_key=?",
            key).fetchone()
        if row is not None:
            found[key] = row[0]
    return found


def insert(conn: sqlite3.Connection, records: Iterable[NewsRecord]) -> None:
    """1 transaction で足して commit する。同じ鍵の行があれば何もしない。"""
    conn.executemany(
        "INSERT OR IGNORE INTO news_records (article_key, title_key, source_name, title, "
        "summary, published_at, known_since, first_seen_at) VALUES (?,?,?,?,?,?,?,?)",
        [(*r.key, r.source_name, r.title, r.summary, r.published_at, r.known_since,
          r.first_seen_at) for r in records])
    conn.commit()
