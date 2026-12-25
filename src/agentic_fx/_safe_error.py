"""例外を「外部に出してよい」文字列にする共通ヘルパー。

datafeed の各モジュール (price_provider / news_collector / econ_calendar) と、
それらを起動する core/service は
外部 HTTP を叩くため、例外文字列にリクエスト URL がそのまま載る
(`httpx.HTTPStatusError.__str__` は URL を含む)。これらのメッセージは
技術ログだけでなく mission 記録・activity・Discord 通知に載りうるので、
**URL を出さない**形に落としてから使う。

以前は price_provider と news_collector に同じ関数が複製されていた
(「private ヘルパーはモジュール間で import せず複製する」方針)。3 つ目の
複製が生じる時点でその方針は割に合わない — 秘密抑止のパターンは
1 箇所で更新できないと片側だけ古いままになり、抑止の穴は無音で残る。

**配置**: 当初は `datafeed/` に置いていたが、`core/scheduler.py` (データ経路の
障害を握って技術ログに残す) と `service.py` (init の標準出力) も使うため、
パッケージ直下へ移した。`core` が `datafeed` を import するのは層の逆転で、
`datafeed/__init__.py` に import が足された時点で本物の循環参照になる
(`datafeed/econ_calendar.py` は既に `core.contracts` を import している)。
このモジュールは `re` と `httpx` にしか依存しないので、どの層からでも安全に使える。
"""
from __future__ import annotations

import re
from bisect import bisect_right

import httpx

# codex C-I3: 型別分岐だけでは docstring の契約 (「URL を出さない」) を
# 満たせない。else 分岐は `f"{type(e).__name__}: {e}"` なので、httpx の例外を
# 自前例外にラップした経路 (`raise DataUnhealthy(f"...: {e}")` 等) では
# **ホスト名・パス・クエリのキー名**がそのまま残る。_SECRET_RE は
# `apikey=<値>` の値しか伏せないため、ホストもパスも止まらない。Phase 3 で
# broker が MT5 bridge (httpx) になると、この経路が activity / Discord 通知に
# 内部エンドポイントを載せる。全分岐の**出口**で URL 全体を潰す。
# 途中の括弧や引用符で途切れて値が残らないよう URL を長めに取る。
# 囲みの閉じと文末の 1 文字だけを戻し、他は秘密の末尾かもしれないので伏せる。
# 戻した文字が値の一部でも漏れるのは囲みの閉じと文末の各 1 文字 (合計 2 文字まで) で、値は推せない。
# どの式も、長い入力で二乗にならないように開始位置を絞る (語の途中や同じ並びの
# 途中からは始めない)。scheme の前の数字などは残すので、置換するのは名前付きの組だけ。
_URL_RE = re.compile(
    r"(?<![a-z0-9+.-])(?P<lead>[0-9+.-]*)(?P<url>[a-z][a-z0-9+.-]*://[^\s\"<>]+)",
    re.IGNORECASE)


def _mask_url(text: str, start: int, end: int) -> str:
    """`text[start:end]` を置き換える文字列。戻すのは囲みの閉じと文末の 1 文字。"""
    after = end
    suffix = ""
    if text[end - 1] in ".," and (after == len(text) or text[after].isspace()):
        end -= 1
        suffix = text[end]
    pairs = {"'": "'", "(": ")", "[": "]"}
    if end > start and start and pairs.get(text[start - 1]) == text[end - 1]:
        end -= 1
        suffix = text[end] + suffix
    return "<url>" + suffix


def _replace_url(match: re.Match[str]) -> str:
    return match["lead"] + _mask_url(match.string, match.start("url"), match.end("url"))


# 以下は scheme の無い接続先。形はどれも実際の例外文にあるもの。
_WITH_URL_RE = re.compile(r"(?P<head>with url: )(?P<url>[^\s\"<>]+)")


def _replace_with_url(match: re.Match[str]) -> str:
    return match["head"] + _mask_url(match.string, match.start("url"), match.end("url"))


_TOKEN_RE = re.compile(r"[^\s\"<>]+")
_HOST_PORT_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?P<host>[A-Za-z0-9_.-]+|\[[0-9A-Fa-f:.%]+\]):\d{1,5}(?=[/?])")
# `user:pass@` の後ろに来る接続先。`indicator:sma@1h` のような識別子は残す。
_USERINFO_HOST_RE = re.compile(
    r"(?:\[[0-9A-Fa-f:.%]+\]|localhost(?![A-Za-z0-9_-])|[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+"
    r"|[A-Za-z0-9_-]+(?=:\d{1,5}(?![A-Za-z0-9_])))", re.IGNORECASE)
_NAMED_HOST_RE = re.compile(r"[A-Za-z\[]|^(?:\d{1,3}\.){3}\d{1,3}$")


def _replace_schemeless(match: re.Match[str]) -> str:
    """空白で区切った 1 語の中に `名前:port/…` があれば、語の末尾まで伏せる。"""
    token = match.group()
    for found in _HOST_PORT_PATH_RE.finditer(token):
        if not _NAMED_HOST_RE.search(found["host"]):
            continue  # 比率や時刻 (`3:1/2`) は接続先ではない
        start = found.start()
        if "@" in token[:start]:
            # `user:pass@` は区切りを含み得るので、囲みの開きを除く語の頭から取る
            start = len(token) - len(token.lstrip("'([{"))
        begin = match.start() + start
        return token[:start] + _mask_url(match.string, begin, match.end())
    at = token.rfind("@")
    if at > 0 and 0 < token.find(":", 0, at) and _USERINFO_HOST_RE.match(token, at + 1):
        # path の無い `user:pass@host` も、password を残さず語ごと伏せる
        start = len(token) - len(token.lstrip("'([{"))
        return token[:start] + _mask_url(match.string, match.start() + start, match.end())
    return token


# 名前が接続の文脈で出る形。
_HOST_KWARG_RE = re.compile(r"(host=\\{0,4}['\"])[^\s'\"\\<>]+(?=\\{0,4}['\"])")
_CONNECT_CALL_RE = re.compile(
    r"(Connect call failed \(\\{0,4}['\"])[^\s'\"\\<>]+(?=\\{0,4}['\"])")
_CURL_RE = re.compile(r"([Cc]onnect to )[^\s<>]+(?= port \d)")
_HOST_WORD_RE = re.compile(
    r"(?<![A-Za-z0-9_])(host )[^\s'\"<>,/]+:\d{1,5}(?![0-9])", re.IGNORECASE)

# 文脈が無くても接続先と分かる形。`plugin.py:358` のような行番号は残す。
# port の後に英字や小数が続くもの (`data.timeframe:1h`) と時刻 (`:00:00`) は対象外。
_SOURCE_SUFFIXES = (
    "py|pyi|pyx|pyc|c|h|cc|cpp|hpp|rs|go|js|ts|java|rb|sh|sql|mq5|mqh|"
    "yaml|yml|json|jsonl|toml|ini|cfg|conf|md|txt|log|csv|html|css|xml")
# 最後の語に `_` があるもの (`risk.max_drawdown:20`) は設定名で、host 名ではない。
_DOTTED_PORT_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?![A-Za-z0-9_.-]*\.(?i:" + _SOURCE_SUFFIXES + r"):)"
    r"(?:[A-Za-z0-9_-]+\.)+[A-Za-z][A-Za-z0-9-]*:\d{1,5}(?![A-Za-z0-9_]|\.[0-9]|:[0-9])")
_ADDRESS_RE = re.compile(
    # IPv4
    r"(?<![A-Za-z0-9_.])(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?(?![A-Za-z0-9_]|\.\d)"
    # 角括弧の IPv6 (`::` か 8 組。`[12:30:00]` は時刻)
    r"|\[(?=[0-9A-Fa-f:.]*?::|(?:[0-9A-Fa-f]{1,4}:){7})[0-9A-Fa-f:.]+"
    r"(?:%[A-Za-z0-9_.-]+)?\](?::\d{1,5})?"
    r"|(?<![A-Za-z0-9_.-])(?i:localhost)(?::\d{1,5})?(?![A-Za-z0-9_-]|\.[A-Za-z0-9])")

# 鍵の名前と値。URL の外の手組みのログや header の表示にも効かせる。
_SECRET_HEAD_RE = re.compile(
    r"(?:api[-_]?key|token|secret|password|passwd|authorization)"
    r"(?:\\*[\"'])?[ \t]*[=:][ \t]*", re.IGNORECASE)
_OPEN_QUOTE_RE = re.compile(r"b?(\\*)([\"'])")
_QUOTE_RUN_RE = re.compile(r"(\\*+)([\"']?)|([\"'])")
_BARE_VALUE_RE = re.compile(r"\S+")
_LINE_END_RE = re.compile(r"[\r\n]|\Z")


def _closing_quotes(text: str) -> dict[tuple[int, str], list[int]]:
    """閉じになり得る引用符の終わりの位置を、`\\` の数と種類ごとに前から並べる。

    入れ子の表示 (`\\'…\\'`) は同じ数の `\\` で閉じ、素の引用符 (0) は偶数個なら閉じる。"""
    found: dict[tuple[int, str], list[int]] = {}
    for run in _QUOTE_RUN_RE.finditer(text):
        quote, count = run[2] or run[3], len(run[1] or "")
        if not quote:
            continue
        if count % 2 == 0:
            found.setdefault((0, quote), []).append(run.end())
        if count:
            found.setdefault((count, quote), []).append(run.end())
    return found


def _mask_secrets(text: str, *, bare: bool) -> str:
    """鍵の値を伏せる。引用符は残す。`bare` なら引用符の無い値も空白まで伏せる。

    引用符の中の値は、改行をまたいでも、対応する引用符まで伏せる。閉じの無い値の後ろに
    別の引用符があれば、そこまで余分に消える。値を残すより消しすぎるほうを選ぶ。"""
    out: list[str] = []
    done = 0
    line_end = -1
    closings: dict[tuple[int, str], list[int]] | None = None
    while (head := _SECRET_HEAD_RE.search(text, done)) is not None:
        start = head.end()
        opened = _OPEN_QUOTE_RE.match(text, start)
        if opened is not None:
            start = opened.end()
            if closings is None:  # 値ごとに探し直すと、長い文で二乗になる
                closings = _closing_quotes(text)
            slashes, quote = len(opened[1]), opened[2]
            ends = closings.get((slashes, quote), ())
            index = bisect_right(ends, start)
            if index < len(ends):
                end = ends[index] - 1 - slashes
            else:
                if line_end < start:
                    line_end = _LINE_END_RE.search(text, start).start()
                end = line_end
        elif bare and (value := _BARE_VALUE_RE.match(text, start)) is not None:
            end = value.end()
        else:
            out.append(text[done:start])
            done = start
            continue
        out += (text[done:start], "***")
        done = end
    out.append(text[done:])
    return "".join(out)


# `Authorization` は `Bearer …` のように空白を含むので、引用符が無ければ行末まで取る。
_AUTHORIZATION_RE = re.compile(
    r"(authorization(?:\\*[\"'])?[ \t]*[=:][ \t]*)(?!b?\\*[\"'])[^ \t\r\n][^\r\n]*",
    re.IGNORECASE)


# 鍵の名前が前に無くても、認証の方式の後に長い値が続けば鍵とみなす。
_BEARER_RE = re.compile(r"\b((?:Bearer|Basic) )[A-Za-z0-9._~+/=-]{16,}")


def safe_text(text: str) -> str:
    """任意の文字列から URL・接続先・鍵の値を落とす。

    外部由来のテキストは例外だけではない — broker が返す
    `BrokerResult.message` は scheduler が activity にそのまま書いている
    (`reconcile_pending`)。抑止パターンを 1 箇所に保つため、例外版と
    共通の実体をここに置き、`safe_error_text` はこれを呼ぶ。

    迷う形は伏せる側に倒す。文脈の無い `bridge:8812` だけの形は
    `max_bars:200` と区別できないので残る。
    """
    # 引用符の中の URL を先に置き換えると閉じの引用符を失うので、先に伏せる
    text = _mask_secrets(text, bare=False)
    text = _URL_RE.sub(_replace_url, text)
    text = _WITH_URL_RE.sub(_replace_with_url, text)
    text = _TOKEN_RE.sub(_replace_schemeless, text)
    for pattern in (_HOST_KWARG_RE, _CONNECT_CALL_RE, _CURL_RE, _HOST_WORD_RE):
        text = pattern.sub(r"\1<host>", text)
    text = _DOTTED_PORT_RE.sub("<host>", text)
    text = _ADDRESS_RE.sub("<host>", text)
    text = _AUTHORIZATION_RE.sub(r"\1***", text)
    text = _BEARER_RE.sub(r"\1***", text)
    return _mask_secrets(text, bare=True)


def safe_error_text(e: BaseException) -> str:
    """例外を「外部に出してよい」文字列にする (ログ・DataUnhealthy 共通)。

    httpx 由来は **URL を出さない** (秘密が載る) が、status code は診断に
    要るので残す。自前の例外 (DataUnhealthy / ValueError 等) は型名と
    メッセージを残すが、メッセージ中の URL は `<url>` に潰す。

    抑止は 3 層 (どれか 1 つが擦り抜けても他が止める):
    1. httpx の型別分岐 (本文を一切出さない / status code だけ残す)
    2. `safe_text` — URL と scheme の無い接続先を置換 (全分岐の出口)
    3. `safe_text` — `apikey=` や `password:` などの値を伏字に (URL の外でも)
    """
    if isinstance(e, httpx.HTTPStatusError):
        text = f"{type(e).__name__}: HTTP {e.response.status_code}"
    elif isinstance(e, httpx.HTTPError):
        # ConnectError 等。message に URL が載る実装があるので型名だけにする
        text = type(e).__name__
    else:
        text = f"{type(e).__name__}: {e}"
    return safe_text(text)


def one_line_error(value: object, limit: int = 120) -> str:
    """例外 (または文字列) を空白正規化した 1 行にして limit 字へ切る。"""
    if isinstance(value, BaseException):
        seen = {id(value)}
        while not str(value).strip() and value.__cause__ is not None:
            cause = value.__cause__
            if id(cause) in seen:
                break
            seen.add(id(cause))
            value = cause
    # 切った後に伏せると鍵の途中が残るので、必ず先に伏せる
    text = safe_text(value) if isinstance(value, str) else safe_error_text(value)
    return " ".join(text.split())[:limit]
