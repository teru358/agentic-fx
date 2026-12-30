"""`codex app-server` の一覧の取得と、モデルが使えるかの判定。"""
import json
import os
import resource
import subprocess
import sys
import time

import pytest

from agentic_fx.setup import checks
from agentic_fx.setup.checks import CheckReason, list_codex_models, model_availability

_PRELUDE = f'''#!{sys.executable}
import json, os, signal, sys, time
open(sys.argv[0] + ".pid", "w").write(str(os.getpid()))

def send(number, result=None, **other):
    body = {{"id": number, **other}}
    if result is not None:
        body["result"] = result
    print(json.dumps(body), flush=True)

def model(name, hidden=False):
    return {{"id": name, "model": name, "displayName": name.upper(), "hidden": hidden}}

def page(*names, cursor=None):
    return {{"data": [model(name) for name in names], "nextCursor": cursor}}

def requests():
    # 実物と同じく、stdin が閉じたら何も返さずに終わる
    for line in sys.stdin:
        yield json.loads(line)
'''


def server(tmp_path, body):
    script = tmp_path / "codex"
    script.write_text(_PRELUDE + body)
    script.chmod(0o755)
    return script


def answering(*pages, before=""):
    """initialize に応え、model/list へ page を順に返して、次の要求を待ち続ける。"""
    return f'''
pages = iter([{", ".join(pages)}])
for req in requests():
    {before or "pass"}
    if req["method"] == "initialize":
        send(req["id"], {{"userAgent": "codex/0.0"}})
    else:
        send(req["id"], next(pages))
'''


def assert_reaped(script):
    pid = int((script.parent / (script.name + ".pid")).read_text())
    # zombie でも signal 0 は通るので、wait まで済んだことが分かる
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def listing(tmp_path, body, timeout=10):
    script = server(tmp_path, body)
    result = list_codex_models(bin_path=script, timeout=timeout)
    assert_reaped(script)
    return result


def assert_unavailable(result):
    assert result.result == "unverified"
    assert result.reason_code is CheckReason.MODEL_LIST_UNAVAILABLE
    assert dict(result.params) == {}


def assert_models(result, *names, truncated=False):
    assert result.result == "ok"
    assert result.params["models"] == names
    assert result.params["truncated"] is truncated


def test_reads_pages_in_order_and_sends_the_cursor(tmp_path):
    result = listing(tmp_path, '''
seen = []
for req in requests():
    seen.append((req["method"], req["params"].get("cursor")))
    if req["method"] == "initialize":
        send(req["id"], {})
    elif req["params"].get("cursor") == "next":
        with open(sys.argv[0] + ".seen", "w") as out:  # 応えた後は、いつ止められてもよい
            out.write(json.dumps(seen))
        send(req["id"], page("second"))
    else:
        send(req["id"], page("first", cursor="next"))
''')
    assert_models(result, "first", "second")
    assert json.loads((tmp_path / "codex.seen").read_text()) == [
        ["initialize", None], ["model/list", None], ["model/list", "next"]]


def test_argv_and_initialize_before_model_list(tmp_path):
    result = listing(tmp_path, '''
assert sys.argv[1:] == ["app-server", "-c", "features.plugins=false"]
import select
received = os.read(0, 65536)  # readline は先まで読み込むので、生で読む
assert received.count(b"\\n") == 1
first = json.loads(received)
assert first["method"] == "initialize"
assert not select.select([0], [], [], 0.3)[0]  # 応答の前に次は来ない
send(first["id"], {})
for req in requests():
    send(req["id"], page("first"))
''')
    assert_models(result, "first")


def test_hidden_entries_are_dropped(tmp_path):
    result = listing(tmp_path, answering(
        '{"data": [model("sol"), model("old", True), model("terra"), model("sol")], "nextCursor": None}'))
    assert_models(result, "sol", "terra")


def test_an_odd_entry_is_skipped_and_the_list_is_partial(tmp_path):
    result = listing(tmp_path, answering(
        '{"data": [model("bad id with spaces"), "text", model("terra")], "nextCursor": "n"}',
        'page("later")'))
    assert_models(result, "terra", "later", truncated=True)


def test_notifications_and_other_replies_are_skipped(tmp_path):
    result = listing(tmp_path, answering(
        'page("first")', before='print("garbage"); send(99, {"x": 1}); send(None, method="notice")'))
    assert_models(result, "first")


@pytest.mark.parametrize("body", [
    "sys.exit(1)",
    "sys.stdin.readline(); print('garbage', flush=True)",
    "for req in requests():\n    send(req['id'], error={'code': -1})\n    send(2, page('terra'))",
    "for req in requests():\n    send(req['id'], {}) if req['id'] == 1 else send(req['id'], error={'code': -1})",
    "for req in requests():\n    send(req['id'], {}) if req['id'] == 1 else send(req['id'], {'data': 'x'})",
    "for req in requests():\n    send(req['id'], {}) if req['id'] == 1 else send(req['id'], page())",
    "sys.stdin.readline(); print('[' * 200000, flush=True)",
])
def test_a_listing_that_fails_is_unavailable(tmp_path, body):
    assert_unavailable(listing(tmp_path, body))


def test_missing_binary_is_unavailable(tmp_path):
    assert_unavailable(list_codex_models(bin_path=tmp_path / "none"))


@pytest.mark.parametrize("body", [
    "time.sleep(30)",
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(30)",
    "sys.stdin.readline()\nwhile True:\n    send(None, method='notice')",
    "os.close(1)\ntime.sleep(30)",
])
def test_a_silent_or_noisy_server_is_stopped_at_the_limit(tmp_path, body):
    assert_unavailable(listing(tmp_path, body, timeout=1))


def test_timeout_after_the_first_page_is_partial(tmp_path):
    result = listing(tmp_path, '''
for req in requests():
    if req["id"] == 1:
        send(1, {})
    elif req["id"] == 2:
        send(2, page("first", cursor="next"))
    else:
        time.sleep(30)
''', timeout=1)
    assert_models(result, "first", truncated=True)
    assert model_availability("codex", "other", listing=result).status == "unknown"


def test_a_repeated_cursor_ends_as_partial(tmp_path):
    result = listing(tmp_path, '''
for req in requests():
    send(req["id"], {} if req["id"] == 1 else page("first", cursor="again"))
''')
    assert_models(result, "first", truncated=True)


def test_a_line_that_is_too_long_is_refused(tmp_path):
    assert_unavailable(listing(tmp_path, '''
sys.stdin.readline()
sys.stdout.write("x" * (2 << 20))
sys.stdout.flush()
time.sleep(30)
'''))


def test_a_long_line_within_the_limit_is_read(tmp_path):
    result = listing(tmp_path, answering(
        '{"data": [model("first")], "padding": "x" * 500000, "nextCursor": None}'))
    assert_models(result, "first")


def test_replies_arriving_in_small_pieces_are_joined(tmp_path):
    result = listing(tmp_path, '''
def drip(message):
    data = (json.dumps(message) + "\\n").encode()
    for i in range(0, len(data), 3):
        os.write(1, data[i:i + 3])
        time.sleep(0.002)

for req in requests():
    drip({"id": req["id"], "result": {} if req["id"] == 1 else page("first")})
''')
    assert_models(result, "first")


def test_a_child_that_stops_reading_cannot_block_the_write(tmp_path):
    started = time.monotonic()
    result = listing(tmp_path, '''
sys.stdin.readline()
send(1, {})
send(2, page("first", cursor="c" * 500000))
time.sleep(30)
''', timeout=1)
    assert time.monotonic() - started < 10
    assert_models(result, "first", truncated=True)


def test_a_request_larger_than_the_pipe_waits_for_the_child(tmp_path):
    result = listing(tmp_path, '''
sys.stdin.readline()
send(1, {})
sys.stdin.readline()
send(2, page("first", cursor="c" * 500000))
time.sleep(0.3)
sys.stdin.readline()
send(3, page("second"))
''')
    assert_models(result, "first", "second")


def test_works_when_descriptors_are_beyond_the_select_limit(tmp_path):
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (min(hard, 4096), hard))
    held = []
    try:
        while not held or held[-1] < 1100:
            held.append(os.open(os.devnull, os.O_RDONLY))
        result = listing(tmp_path, answering('page("first")'))
    finally:
        for fd in held:
            os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert_models(result, "first")


def test_the_limit_is_checked_between_lines_already_received(tmp_path, monkeypatch):
    # 受け取り済みの行を読み進める途中で期限が来た形
    clock = [0.0]
    read = os.read

    def late_read(fd, size):
        data = read(fd, size)
        if b"notice" in data:  # Popen 自身の read では進めない
            clock[0] = 1000.0
        return data

    script = server(tmp_path, '''
sys.stdin.readline()
send(1, {})
sys.stdin.readline()
reply = json.dumps({"id": 2, "result": page("first")}).encode()
os.write(1, b'{"method": "notice"}\\n' * 3 + reply + b"\\n")
time.sleep(30)
''')
    monkeypatch.setattr(checks.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(checks.os, "read", late_read)
    assert_unavailable(list_codex_models(bin_path=script, timeout=10))
    assert_reaped(script)


@pytest.mark.parametrize("broken", ["stdin", "terminate", "wait"])
def test_cleanup_closes_the_pipes_and_never_waits_forever(broken):
    calls = []

    class Pipe:
        def __init__(self, name):
            self.name = name

        def close(self):
            calls.append(f"close {self.name}")
            if broken == self.name:
                raise OSError("broken")

    class Child:
        stdin = Pipe("stdin")
        stdout = Pipe("stdout")

        def terminate(self):
            if broken == "terminate":
                raise PermissionError("no")

        def kill(self):
            calls.append("kill")

        def wait(self, timeout=None):
            assert timeout is not None
            raise subprocess.TimeoutExpired("codex", timeout)

    try:
        checks._reap(Child())
    except OSError:
        assert broken == "terminate"
    assert {"close stdin", "close stdout"} <= set(calls)


@pytest.mark.parametrize("items,reason", [
    ([{"id": "bad id"}, "text"], CheckReason.MODEL_LIST_UNAVAILABLE),
    ([], CheckReason.MODEL_NOT_FOUND),
])
def test_a_llama_swap_list_with_only_odd_items_is_not_a_missing_model(items, reason):
    class Response:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"data": items}

    listed = checks.list_llama_swap_models("http://x", fetch=lambda *a, **k: Response())
    assert listed.reason_code is reason
    assert model_availability("local", "other", listing=listed).status == "unknown"


def test_model_availability_handles_partial_and_external():
    partial = checks._result("codex_models", "ok", params={"models": ["first"], "truncated": True})
    assert model_availability("codex", "first", listing=partial).status == "available"
    assert model_availability("codex", "other", listing=partial).status == "unknown"
    assert model_availability("opencode", "opencode/external", listing=partial).status == "unavailable"
    assert model_availability("claude", "any", listing=None).status == "unknown"


def test_missing_model_and_wrong_catalogue():
    full = checks._result("llama_swap", "ok", params={"models": ["first"], "truncated": False})
    missing = model_availability("local", "other", listing=full)
    assert (missing.status, missing.models) == ("unavailable", ("first",))
    assert model_availability("codex", "other", listing=full).status == "unknown"
    assert model_availability("opencode", "first", listing=full).status == "available"


@pytest.mark.parametrize("extra", [{"id": "bad id"}, {}, "text"])
def test_a_llama_swap_list_with_dropped_items_cannot_say_missing(extra):
    class Response:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"data": [{"id": "first"}, extra]}

    result = checks.check_model_availability("local", "other", base_url="http://x",
                                             fetch=lambda *a, **k: Response())
    assert result.status == "unknown"


def test_check_model_availability_selects_catalogue(monkeypatch):
    llama = checks._result("llama_swap", "ok", params={"models": ["local-model"], "truncated": False})
    codex = checks._result("codex_models", "ok", params={"models": ["codex-model"], "truncated": False})
    monkeypatch.setattr(checks, "list_llama_swap_models", lambda *a, **k: llama)
    monkeypatch.setattr(checks, "list_codex_models", lambda **k: codex)
    assert checks.check_model_availability("local", "local-model").status == "available"
    assert checks.check_model_availability("opencode", "local-model").status == "available"
    assert checks.check_model_availability("codex", "codex-model").status == "available"
