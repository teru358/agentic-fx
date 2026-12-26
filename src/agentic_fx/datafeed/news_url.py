"""Input rules and URL spelling for news sources.

No third-party imports: the store and status paths use these helpers and must
stay cheap to import.  Error text never contains the offending input, because
a source URL can carry a secret in its path or query.
"""
from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit, urlunsplit

MAX_URL_CHARS = 2048
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_BAD_URL = "URL の形式が正しくありません"


class NewsInputError(ValueError):
    """Input is invalid; the message is fixed and never echoes the input."""


def validate_name(name: str) -> None:
    """Accept the grammar for new sources; raise NewsInputError otherwise."""
    if not isinstance(name, str) or _NAME_RE.fullmatch(name) is None:
        raise NewsInputError("名前の形式が正しくありません")


def validate_url(url: str) -> None:
    """Accept http/https with a host, no userinfo, no '#', no whitespace or control
    characters, at most 2048 chars.

    The length is that of the input as given.  Raises NewsInputError whose text
    does not contain the URL.
    """
    if not isinstance(url, str) or len(url) > MAX_URL_CHARS:
        raise NewsInputError(_BAD_URL)
    if any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in url):
        raise NewsInputError(_BAD_URL)
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError for an unusable port
    except ValueError:
        raise NewsInputError(_BAD_URL) from None
    if (parts.scheme.lower() not in {"http", "https"} or not host
            or parts.username is not None or parts.password is not None
            or "#" in url):
        raise NewsInputError(_BAD_URL)


def normalize_url(url: str) -> str:
    """Lower-case scheme and host, drop the default port, keep path and query.

    A trailing empty '?' is kept as written (urlunsplit would drop it).
    Raises NewsInputError for anything validate_url rejects.
    """
    validate_url(url)
    p = urlsplit(url)
    scheme = p.scheme.lower()
    host = p.hostname.lower()  # type: ignore[union-attr]
    if ":" in host:
        host = f"[{host}]"
    port = p.port
    if port is not None and not ((scheme == "http" and port == 80)
                                 or (scheme == "https" and port == 443)):
        host += f":{port}"
    out = urlunsplit((scheme, host, p.path, p.query, ""))
    if url.endswith("?") and not out.endswith("?"):
        out += "?"
    return out


def fold_url(url: str) -> str:
    """Return '<scheme>://<host>/…' (a non-default port is kept); no path or query."""
    p = urlsplit(normalize_url(url))
    return f"{p.scheme}://{p.netloc}/…"


_SECRET_WORDS = frozenset({"auth", "authorization", "bearer", "credential", "credentials", "jwt",
                           "pass", "pwd", "sig", "sid"})
_SECRET_ENDINGS = ("key", "pwd")
_SECRET_PARTS = re.compile(r"token|secret|passw|apikey|accesskey|credential|signature|"
                           r"^auth(?!or(?!i[sz]))")


def _names_secret(name: str) -> bool:
    """鍵を表す名前か。keyword・author・design のような語は鍵としない。"""
    words = re.findall(r"[a-z]+", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower())
    return any(word in _SECRET_WORDS or word.endswith(_SECRET_ENDINGS)
               or _SECRET_PARTS.search(word) for word in words)


def _mixed(part: str) -> bool:
    return re.search(r"[A-Za-z]", part) is not None and re.search(r"[0-9]", part) is not None


def _looks_random(value: str) -> bool:
    """英字と数字の混ざった 20 文字以上の並びを含むか。区切ると語と数に分かれる題名は除く。"""
    for run in re.findall(r"[A-Za-z0-9_\-=+.~]{20,}", value):
        if _mixed(run) and any(_mixed(part) or len(part) >= 20
                               for part in re.split(r"[-_.+]", run)):
            return True
    if any(_mixed(run) for run in re.findall(r"[A-Za-z0-9+/]{18,}={1,2}(?![A-Za-z0-9])", value)):
        return True
    # `/` や `+` を含み、`=` で終わらない Base64。検索の語を `+` でつないだものは、混ざった長い部分が無い
    return any(all(re.search(kind, run) for kind in ("[A-Z]", "[a-z]", "[0-9]"))
               and any(len(part) >= 6 and _mixed(part) for part in re.split(r"[+/]", run))
               for run in re.findall(r"[A-Za-z0-9+/]{20,}", value) if "+" in run or "/" in run)


def _piece_is_secret(piece: str) -> bool:
    """``名前=値`` か、値だけの部分。"""
    name, equals, value = piece.partition("=")
    if not equals:
        return _looks_random(unquote(piece))
    return _names_secret(unquote(name)) or _looks_random(unquote(value))


def looks_secret(url: str) -> bool:
    """鍵のように見える部分があるか。迷うものと読めないものは真 (端末で足せる)。"""
    try:
        parts = urlsplit(url)
        if parts.username is not None or parts.password is not None or "#" in url:
            return True
        # path は配信元と同じく復号してから、区切りごとに見る。query は `+` を空白に変えない
        pieces = re.split(r"[/;,:&]", unquote(parts.path))
        pieces += re.split(r"[&;]", parts.query)
        return any(_piece_is_secret(piece) for piece in pieces)
    except (ValueError, TypeError):
        return True
