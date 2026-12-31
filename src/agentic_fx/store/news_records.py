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
from html.parser import HTMLParser
from typing import Iterable

TEXT_LIMIT = 300

# 空白か、閉じ括弧・引用符の手前までを URL とみなす
_URL = re.compile(r"""https?://[^\s)\]}>"'`）］｝〉》」』】”’»]*""", re.IGNORECASE)
_BLOCK_TAGS = frozenset("""
address article aside blockquote br caption dd div dl dt figcaption figure footer
h1 h2 h3 h4 h5 h6 header hr img li main nav ol p pre section table td th tr ul
""".split())
_HIDDEN_TAGS = frozenset({"script", "style"})


class _PlainText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag, attrs) -> None:
        if tag in _HIDDEN_TAGS:
            self._hidden += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append(" ")

    def handle_endtag(self, tag) -> None:
        if tag in _HIDDEN_TAGS:
            self._hidden = max(0, self._hidden - 1)
        elif tag in _BLOCK_TAGS:
            self.parts.append(" ")

    def handle_data(self, data) -> None:
        if not self._hidden:
            self.parts.append(data)


def plain_text(raw: str) -> str:
    """tag を除き、URL を `[URL]` に替え、空白を詰めた平文 (切る前)。"""
    parser = _PlainText()
    try:
        parser.feed(raw)
        parser.close()
        text = "".join(parser.parts)
    except Exception:  # noqa: BLE001 — 壊れた markup は tag の形だけを落とす
        text = html.unescape(re.sub(r"<[^>]*>", " ", raw))
    # 文字参照を戻した後に置き換える (参照で書いた URL を残さない)
    return " ".join(_URL.sub("[URL]", text).split())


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
