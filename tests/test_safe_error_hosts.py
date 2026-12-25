"""scheme の無い接続先と鍵の値が伏せられることを固定する。

接続の例外文は、その場で自機の空き port へつないで作る (手で書いた形は
実際の文面とずれる)。host が 1 語だけの名前でも伏せられるかは、
取った文面の host を差し替えて確かめる (名前解決はしない)。
"""
from __future__ import annotations

import asyncio
import random
import socket
import time
import urllib.request

import pytest

from agentic_fx._safe_error import one_line_error, safe_text

CANARY = "CAN" + "ARY7"
PATH = "/path?key=" + CANARY


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _raised(call) -> BaseException:
    try:
        call()
    except Exception as error:  # 文面を取るのが目的
        return error
    raise AssertionError("接続が失敗しなかった")


def _httpx(url):
    import httpx
    return lambda: httpx.get(url, timeout=1, trust_env=False)


def _urllib(url):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return lambda: opener.open(url, timeout=1)


def _asyncio(url):
    host, port = url.split("@")[1].split("/")[0].rsplit(":", 1)
    return lambda: asyncio.run(asyncio.open_connection(host, int(port)))


def _requests(url):
    requests = pytest.importorskip("requests")

    def call():
        with requests.Session() as session:
            session.trust_env = False
            session.get(url, timeout=1)
    return call


def _aiohttp(url):
    aiohttp = pytest.importorskip("aiohttp")

    async def get():
        async with aiohttp.ClientSession() as session:
            await session.get(url)
    return lambda: asyncio.run(get())


def _curl(url):
    requests = pytest.importorskip("curl_cffi.requests")
    return lambda: requests.get(url, timeout=1)


CLIENTS = [_httpx, _urllib, _asyncio, _requests, _aiohttp, _curl]


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
@pytest.mark.parametrize("client", CLIENTS)
def test_real_connection_errors_lose_the_endpoint(client, host):
    error = _raised(client(f"http://user:{CANARY}@{host}:{_closed_port()}{PATH}"))
    for text in (str(error), repr(error)):
        for variant in (text, text.replace("127.0.0.1", "bridge")
                        .replace("localhost", "bridge")):
            result = safe_text(variant)
            for leaked in ("127.0.0.1", "localhost", "bridge", CANARY, "/path"):
                assert leaked not in result, (variant, result)
            assert safe_text(result) == result


@pytest.mark.parametrize("client, url", [
    (_requests, "bridge:8812/x?apikey=" + CANARY),
    (_aiohttp, "bridge:8812/x?key=" + CANARY),
    (_requests, f"u:{CANARY}@bridge:8812/path"),
])
def test_real_errors_for_urls_without_a_scheme(client, url):
    result = safe_text(str(_raised(client(url))))
    assert "bridge" not in result and CANARY not in result
    assert "<url>" in result


@pytest.mark.parametrize("source, expected", [
    (f"u:{CANARY}@bridge:8812/path?key=V", "<url>"),
    ("GET bridge:8812/path failed", "GET <url> failed"),
    ("GET bridge:8812?key=V", "GET <url>"),
    ("for 'bridge:8812/path'", "for '<url>'"),
    ("(bridge:8812/path).", "(<url>)."),
    (f"url=u:a)b@bridge:8812/x", "<url>"),
    (f"'u:a(b@bridge:8812/x'", "'<url>'"),
    ("[2001:db8::1]:80/path", "<url>"),
    ("192.0.2.1:80/path", "<url>"),
    ("Cannot connect to host bridge:8812 ssl:default",
     "Cannot connect to host <host> ssl:default"),
    ("Cannot connect to host ::1:8812 ssl:default",
     "Cannot connect to host <host> ssl:default"),
    ("api.example.com:443 ssl:default", "<host> ssl:default"),
    ("api.example.com:443: refused", "<host>: refused"),
    ("at 192.0.2.1:9", "at <host>"),
    ("接続先192.0.2.1。", "接続先<host>。"),
    ("from 192.0.2.1.", "from <host>."),
    ("[::1]:8812 and [2001:db8::2%eth0]", "<host> and <host>"),
    ("bind localhost failed", "bind <host> failed"),
    ("LocalHost:8812", "<host>"),
    ("HTTPConnectionPool(host='bridge', port=443)",
     "HTTPConnectionPool(host='<host>', port=443)"),
    (r"Error(\'Pool(host=\'bridge\', port=1)\')",
     r"Error(\'Pool(host=\'<host>\', port=1)\')"),
    ("Connect call failed ('bridge', 9)", "Connect call failed ('<host>', 9)"),
    ("Failed to connect to bridge port 9 after 0 ms",
     "Failed to connect to <host> port 9 after 0 ms"),
    ("Max retries exceeded with url: /v1/quote?x=1 (Caused by",
     "Max retries exceeded with url: <url> (Caused by"),
    ("with url: /v1/a.", "with url: <url>."),
])
def test_endpoint_forms(source, expected):
    assert safe_text(source) == expected
    assert safe_text(expected) == expected


K = CANARY


@pytest.mark.parametrize("source, expected", [
    (f"password: {K}", "password: ***"),
    (f"passwd={K} next", "passwd=*** next"),
    (f'{{"api_key": "{K} {K}", "n": 1}}', '{"api_key": "***", "n": 1}'),
    (f"{{'api-key': '{K}'}}", "{'api-key': '***'}"),
    (f'apikey="a\\"{K}" tail', 'apikey="***" tail'),
    (f"secret: '{K}", "secret: '***"),
    (f'secret="{K} {K}\nnext', 'secret="***\nnext'),
    (f'secret="{K}\\', 'secret="***'),
    (f"access_token: {K}", "access_token: ***"),
    (f"TOKEN = {K}", "TOKEN = ***"),
    (rf'{{\"password\": \"{K}\\\"{K}\"}}', r'{\"password\": \"***\"}'),
    (f"Authorization: Bearer {K}", "Authorization: ***"),
    (f"proxy-authorization=Basic {K} {K}\nnext", "proxy-authorization=***\nnext"),
    (f"'Authorization': 'Basic {K}', 'Accept': '*/*'",
     "'Authorization': '***', 'Accept': '*/*'"),
    (f"'authorization': b'Bearer {K}'", "'authorization': b'***'"),
    (f"token=abc&x={K} y", "token=*** y"),
])
def test_secret_values(source, expected):
    assert safe_text(source) == expected
    assert safe_text(expected) == expected


@pytest.mark.parametrize("text", [
    "12:30", "2026-12-24T10:00:00+09:00", "[12:30:00] start", "3:1", "3:1/2",
    "1.5:1", "plugin.py:358", "src/agentic_fx/loops/improve_loop.py:575",
    "(_ssl.c:1032)", "config/settings.yaml:12", "symbol:US500", "max_bars:200",
    "6.18.0", "USD/JPY", "bridge:8812", "std::vector",
    "localhostname", "host 名の確認", "data.timeframe:1h", "risk.max_dd:0.2",
    "x.db.bak-2026-12-24T10:00:00+09:00", "Invalid port: 'abc'",
])
def test_left_untouched(text):
    assert safe_text(text) == text


def test_one_line_error_redacts_plain_strings():
    assert one_line_error(f"connect 192.0.2.1:9\n password: {K}") == \
        "connect <host> password: ***"


def test_one_line_error_redacts_before_cutting():
    # 先に切ると address が途中で切れて、接続先の形でなくなり残る
    source = "x" * 100 + " 192.0.2.123:9"
    assert "192.0" not in one_line_error(source, limit=108)


ATOMS = [
    "a", "1", ":", ".", "=", '"', "'", "\\", " ", "@", "/", "?", "[", "]",
    "(", "a.", "1.", ":1", '\\"', "u:", "a-", "+", "%",
]
TRIGGERS = [
    "", "host ", "host=", "host='", "with url: ", "connect to ",
    "Connect call failed ('", "token=", 'token="', "token='", "token=\\\"",
    "authorization: ", "[", "[::", "a://", "localhost:", "1.1.1.",
]


@pytest.mark.parametrize("trigger", TRIGGERS)
def test_long_inputs_stay_fast(trigger):
    for atom in ATOMS:
        body = atom * (65536 // len(atom))
        for text in (trigger + body, body, (trigger + atom) * 4000):
            started = time.process_time()
            safe_text(text)
            assert time.process_time() - started < 0.1, (trigger, atom, len(text))


def test_redacting_twice_changes_nothing():
    pieces = ATOMS + [t for t in TRIGGERS if t] + [
        "bridge", "127.0.0.1", "::1", ".com", ":8812", "/x", "password",
        "Authorization", "\n", "***", "<url>", "<host>", " port 9", "b'",
    ]
    rng = random.Random(0)
    for _ in range(20000):
        text = "".join(rng.choices(pieces, k=rng.randint(1, 12)))
        once = safe_text(text)
        assert safe_text(once) == once, text


@pytest.mark.parametrize("reason", [
    "duplicate.example:443 と同じ", "family_redirect:8812/x",
    "duplicate:443/x",
])
def test_observation_prefix_is_judged_before_redaction(reason):
    from agentic_fx.loops.improve_context import NOT_SUBMITTED_LAST_RESULT
    from agentic_fx.loops.improve_loop import _select_observation

    assert not safe_text(reason).startswith(("family_redirect:", "duplicate"))
    choice = _select_observation({"type": "observation", "reason": reason})
    assert choice.last_result == NOT_SUBMITTED_LAST_RESULT
    assert choice.observation_text is None


def test_observation_text_is_stored_redacted():
    from agentic_fx.loops.improve_loop import _select_observation

    choice = _select_observation(
        {"type": "observation", "reason": f"saw 192.0.2.1:9 password: {K}"})
    assert choice.observation_text == "saw <host> password: ***"
    assert choice.last_result == "observation:saw <host> password: ***"


@pytest.mark.parametrize("host", [
    "192.0.2.1:9", "localhost:9", "localhost", "[::1]:9", "bridge:8812",
    "db.example.com:5432", "db.example.com"])
@pytest.mark.parametrize("password", [CANARY, "a:b@" + CANARY])
def test_userinfo_without_a_path_is_masked(host, password):
    out = safe_text(f"cannot open (u:{password}@{host}) now")
    assert CANARY not in out
    assert out == "cannot open (<url>) now"


@pytest.mark.parametrize("text", [
    "indicator:sma@1h", "strategy-v2:1h@USDJPY@sma", "git@github.com:owner/repo",
    "me@example.com"])
def test_identifiers_with_an_at_sign_are_kept(text):
    assert safe_text(text) == text


def test_bare_bearer_value_is_masked():
    value = CANARY + "x" * 16
    assert safe_text(f"sent Bearer {value} to it") == "sent Bearer *** to it"
    assert safe_text("Bearer token missing") == "Bearer token missing"


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("quote", ['"', "'", "\\'"])
def test_quoted_secret_is_masked_across_lines(newline, quote):
    text = f"password={quote}abc{newline}{CANARY}{quote} plugin.py:358"
    assert safe_text(text) == f"password={quote}***{quote} plugin.py:358"
    assert CANARY not in one_line_error(text)


def test_url_inside_a_quoted_secret_keeps_the_next_field():
    text = "password='foo http://h/p' file='plugin.py:358'"
    assert safe_text(text) == "password='***' file='plugin.py:358'"


@pytest.mark.parametrize("text", ["risk.max_drawdown:20", "MODULE.PY:358"])
def test_setting_names_and_upper_case_files_are_kept(text):
    assert safe_text(text) == text


def test_stderr_reasons_are_redacted_before_cutting():
    from agentic_fx.runners import cli_runner

    pad = "X" * 600
    assert CANARY not in cli_runner._stderr_reason_tail(f"password={pad}{CANARY}")
    fatal = cli_runner._detect_stderr_fatal(
        f"api_key='a b{CANARY} {pad}' 401 Unauthorized")
    assert fatal is not None and CANARY not in fatal


def test_dict_keys_that_become_equal_keep_both_values():
    from agentic_fx.loops.improve_run_summary import output_for_storage

    out = output_for_storage({"a.example.com:1": "first", "b.example.com:2": "second"})
    assert out == {"<host>": "first", "<host>#2": "second"}


def test_an_escaped_quote_does_not_close_an_unclosed_secret():
    out = safe_text('password=\\"abc' + "\\" * 3 + '"' + CANARY)
    assert out == 'password=\\"***'


def test_an_unclosed_secret_is_masked_to_the_line_end():
    assert safe_text(f'password="{CANARY}\nINFO: plugin.py:358') == \
        'password="***\nINFO: plugin.py:358'


def test_an_unclosed_secret_is_masked_up_to_the_next_quote():
    # 閉じと区別できないので、値を残すより余分に消す
    text = f'password="{CANARY}\nINFO: retained\nfile="plugin.py:358" status=failed'
    assert safe_text(text) == 'password="***"plugin.py:358" status=failed'


@pytest.mark.parametrize("shape", [
    lambda n: "password=" + "\\" * n + '"' + "\\" * n,
    lambda n: 'password="' + "\\" * n,
    lambda n: "password='\n" * n,
    lambda n: 'password="' + "'" * n,
    lambda n: "password=" * n,
    lambda n: "".join("password=" + "\\" * i + '"x\n' for i in range(int(n ** 0.5)))])
def test_secret_scan_is_linear(shape):
    def cost(n):
        text = shape(n)
        started = time.process_time()
        safe_text(text)
        return time.process_time() - started

    small = min(cost(20_000) for _ in range(3))
    assert min(cost(80_000) for _ in range(3)) < max(small * 9, 0.2)


@pytest.mark.parametrize("after", [".", "!", "。", " を渡した", "|", "'", "...", "", "/>", "}", "x"])
@pytest.mark.parametrize("quote", ['"', "'", "\\'"])
def test_multiline_secret_is_masked_whatever_follows_the_closing_quote(after, quote):
    text = f"password={quote}abc\n{CANARY}{quote}{after}"
    assert CANARY not in safe_text(text)
    assert CANARY not in one_line_error(RuntimeError(text))
