"""local runner の一時的な通信失敗の再試行。時間は注入した clock / sleep / Event で進める。"""
import json
import logging

import httpx
import pytest

from agentic_fx.runners.base import Mission
from agentic_fx.runners.local_runner import LocalRunner
from agentic_fx.tools.registry import ToolDef, ToolRegistry

SCHEMA = {"type": "object", "properties": {"action": {"type": "string"}},
          "required": ["action"]}
GOOD = {"role": "assistant", "content": '{"action": "hold"}'}
TOOL_CALL = {"role": "assistant", "content": None, "tool_calls": [
    {"id": "c1", "type": "function",
     "function": {"name": "get_price", "arguments": "{}"}}]}
CTX_BODY = {"error": {"type": "exceed_context_size_error",
                      "n_prompt_tokens": 9000, "n_ctx": 4096,
                      "message": "request exceeds the available context size"}}


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, sec: float) -> None:
        self.sleeps.append(sec)
        self.t += sec


class FakeEvent:
    """threading.Event の代わり。wait は実時間を使わず clock を進める。"""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._set = False
        self.waits: list[float] = []
        self.set_on_wait = False

    def is_set(self) -> bool:
        return self._set

    def set(self) -> None:
        self._set = True

    def wait(self, timeout: float | None = None) -> bool:
        self.waits.append(timeout)
        if self.set_on_wait:
            self._set = True
            return True
        self._clock.t += timeout
        return self._set


def _mission(**over):
    d = dict(prompt="p", tools=["get_price"], output_schema=SCHEMA,
             max_turns=6, timeout_sec=30)
    d.update(over)
    return Mission(**d)


def _registry(counter=None):
    def price():
        if counter is not None:
            counter["n"] += 1
        return {"price": 1}
    reg = ToolRegistry()
    reg.register(ToolDef("get_price", "price",
                         {"type": "object", "properties": {}}, price))
    return reg


def _ok(msg=GOOD):
    return httpx.Response(200, json={"choices": [{"message": msg}]})


def _build(script, *, clock=None, event=None, registry=None):
    """script: 要求ごとに response / 例外 / callable(request, calls) を返す列。
    尽きたら最後の要素を繰り返す。"""
    clock = clock or Clock()
    calls = {"n": 0}

    def handler(request):
        item = script[min(calls["n"], len(script) - 1)]
        calls["n"] += 1
        if callable(item):
            item = item(request)
        if isinstance(item, Exception):
            item.request = request
            raise item
        return item

    runner = LocalRunner(base_url="http://test/v1", model="m",
                         registry=registry or _registry(),
                         transport=httpx.MockTransport(handler),
                         time_fn=clock.now, sleep_fn=clock.sleep,
                         abort_event=event,
                         abort_reason_fn=(lambda: "aborted for test")
                         if event is not None else None)
    return runner, calls, clock


def _conn():
    return httpx.ConnectError("offline")


def _html(status):
    return httpx.Response(status, text="<html>bad gateway</html>")


def _unloaded(status=500, message="model unloaded: qwen"):
    return httpx.Response(status, json={"error": {"message": message}})


def test_502_html_then_503_then_success_waits_2_then_5():
    runner, calls, clock = _build([_html(502), _html(503), _ok()])
    r = runner.run(_mission())
    assert r.status == "completed"
    assert calls["n"] == 3
    assert clock.sleeps == [2, 5]


def test_504_is_retried():
    runner, calls, _ = _build([_html(504), _ok()])
    assert runner.run(_mission()).status == "completed"
    assert calls["n"] == 2


def test_three_failures_fail_with_last_reason():
    runner, calls, clock = _build([
        _unloaded(500, "model unloaded: first"), _unloaded(500, "model unloaded: second"),
        _unloaded(500, "model unloaded: last one")])
    r = runner.run(_mission())
    assert r.status == "failed"
    assert calls["n"] == 3
    assert clock.sleeps == [2, 5]
    assert r.reason == "model unloaded: last one"


def test_three_connection_failures_fail():
    runner, calls, _ = _build([_conn()])
    r = runner.run(_mission())
    assert r.status == "failed"
    assert calls["n"] == 3


def test_deadline_during_wait_is_timeout():
    # 2 回目の待ち (5 秒) の途中で期限が来る: 残り 1 秒しか待たず timeout
    runner, calls, clock = _build([_conn()])
    r = runner.run(_mission(timeout_sec=3))
    assert r.status == "timeout"
    assert calls["n"] == 2
    assert clock.sleeps == [2, 1]


def test_wait_is_capped_by_remaining_time():
    runner, calls, clock = _build([_conn(), _ok()])
    r = runner.run(_mission(timeout_sec=1.5))
    # 待ち 2 秒は残り 1.5 秒で打ち切られ、期限切れで再要求しない
    assert r.status == "timeout"
    assert calls["n"] == 1
    assert clock.sleeps == [1.5]


def test_wait_values_when_time_is_plentiful():
    runner, _, clock = _build([_conn(), _conn(), _conn()])
    runner.run(_mission(timeout_sec=100))
    assert clock.sleeps == [2, 5]


def test_abort_during_wait_stops_without_next_request():
    clock = Clock()
    event = FakeEvent(clock)
    event.set_on_wait = True
    runner, calls, _ = _build([_conn(), _ok()], clock=clock, event=event)
    r = runner.run(_mission())
    assert r.status == "failed"
    assert r.reason == "aborted for test"
    assert calls["n"] == 1
    assert event.waits == [2]


def test_wait_uses_event_wait_not_sleep_when_event_present():
    clock = Clock()
    event = FakeEvent(clock)
    runner, calls, _ = _build([_conn(), _conn(), _ok()], clock=clock,
                              event=event)
    r = runner.run(_mission())
    assert r.status == "completed"
    assert event.waits == [2, 5]
    assert clock.sleeps == []


def test_abort_event_wait_capped_by_remaining():
    clock = Clock()
    event = FakeEvent(clock)
    runner, _, _ = _build([_conn()], clock=clock, event=event)
    r = runner.run(_mission(timeout_sec=1.5))
    assert r.status == "timeout"
    assert event.waits == [1.5]


def test_abort_during_http_wait_discards_final_answer():
    clock = Clock()
    event = FakeEvent(clock)

    def respond_and_abort(request):
        event.set()
        return _ok()

    runner, calls, _ = _build([respond_and_abort], clock=clock, event=event)
    r = runner.run(_mission())
    assert r.status == "failed"
    assert r.reason == "aborted for test"
    assert r.output is None
    assert calls["n"] == 1
    assert not any(m.get("role") == "assistant" for m in r.transcript)


def test_abort_during_http_wait_does_not_run_tools():
    clock = Clock()
    event = FakeEvent(clock)
    counter = {"n": 0}

    def respond_and_abort(request):
        event.set()
        return _ok(TOOL_CALL)

    runner, _, _ = _build([respond_and_abort], clock=clock, event=event,
                          registry=_registry(counter))
    r = runner.run(_mission())
    assert r.status == "failed"
    assert counter["n"] == 0


def test_abort_during_failing_request_is_abort_not_retry():
    clock = Clock()
    event = FakeEvent(clock)

    def fail_and_abort(request):
        event.set()
        return _conn()

    runner, calls, _ = _build([fail_and_abort, _ok()], clock=clock, event=event)
    r = runner.run(_mission())
    assert r.status == "failed"
    assert r.reason == "aborted for test"
    assert calls["n"] == 1
    assert event.waits == []


def test_deadline_passing_during_request_is_timeout_not_retry():
    clock = Clock()

    def slow_fail(request):
        clock.t += 100
        return _conn()

    runner, calls, _ = _build([slow_fail, _ok()], clock=clock)
    r = runner.run(_mission(timeout_sec=30))
    assert r.status == "timeout"
    assert calls["n"] == 1
    assert clock.sleeps == []


def test_deadline_passing_during_ok_response_is_timeout():
    clock = Clock()

    def slow_ok(request):
        clock.t += 100
        return _ok()

    runner, _, _ = _build([slow_ok], clock=clock)
    r = runner.run(_mission(timeout_sec=30))
    assert r.status == "timeout"


def test_context_exceeded_not_retried():
    resp = httpx.Response(400, json=CTX_BODY)
    runner, calls, clock = _build([resp, _ok()])
    r = runner.run(_mission())
    assert r.status == "failed"
    assert calls["n"] == 1
    assert clock.sleeps == []
    assert "context exceeded" in r.reason


@pytest.mark.parametrize("status", [502, 503, 504])
def test_context_exceeded_wins_over_retryable_status(status):
    runner, calls, clock = _build([httpx.Response(status, json=CTX_BODY), _ok()])
    r = runner.run(_mission())
    assert r.status == "failed"
    assert calls["n"] == 1
    assert clock.sleeps == []


def test_context_exceeded_wins_over_model_unloaded_message():
    body = {"error": {"type": "exceed_context_size_error",
                      "message": "model unloaded"}}
    runner, calls, _ = _build([httpx.Response(500, json=body), _ok()])
    assert runner.run(_mission()).status == "failed"
    assert calls["n"] == 1


@pytest.mark.parametrize("message", ["model unloaded", "x model unloaded y"])
def test_model_unloaded_envelope_matches_any_status(message):
    for status in (200, 400, 500, 599):
        runner, calls, _ = _build([_unloaded(status, message), _ok()])
        assert runner.run(_mission()).status == "completed", status
        assert calls["n"] == 2


def test_model_unloaded_over_64kib_body_not_retried():
    pad = "x" * 70000
    body = json.dumps({"error": {"message": "model unloaded"}, "pad": pad})
    assert len(body) > 65536
    runner, calls, _ = _build([httpx.Response(500, text=body), _ok()])
    assert runner.run(_mission()).status == "failed"
    assert calls["n"] == 1


def test_model_unloaded_invalid_json_not_retried():
    runner, calls, _ = _build([httpx.Response(500, text="model unloaded {"), _ok()])
    assert runner.run(_mission()).status == "failed"
    assert calls["n"] == 1


@pytest.mark.parametrize("message", [123, None, ["model unloaded"],
                                     {"a": "model unloaded"}])
def test_model_unloaded_non_string_message_not_retried(message):
    resp = httpx.Response(500, json={"error": {"message": message}})
    runner, calls, _ = _build([resp, _ok()])
    assert runner.run(_mission()).status == "failed"
    assert calls["n"] == 1


def test_model_unloaded_non_dict_error_not_retried():
    for payload in ({"error": "model unloaded"}, ["model unloaded"],
                    {"message": "model unloaded"}):
        runner, calls, _ = _build([httpx.Response(500, json=payload), _ok()])
        assert runner.run(_mission()).status == "failed"
        assert calls["n"] == 1


def test_500_without_envelope_not_retried():
    for resp in (httpx.Response(500, text="boom"),
                 httpx.Response(500, json={"error": {"message": "oops"}}),
                 httpx.Response(500, json={"detail": "x"})):
        runner, calls, clock = _build([resp, _ok()])
        r = runner.run(_mission())
        assert r.status == "failed"
        assert calls["n"] == 1
        assert clock.sleeps == []


@pytest.mark.parametrize("status", [400, 401, 404, 429])
def test_other_4xx_not_retried(status):
    runner, calls, _ = _build([httpx.Response(status, text="no"), _ok()])
    assert runner.run(_mission()).status == "failed"
    assert calls["n"] == 1


@pytest.mark.parametrize("exc_factory", [
    lambda: httpx.ProxyError("proxy"),
    lambda: httpx.UnsupportedProtocol("bad scheme"),
    lambda: httpx.PoolTimeout("pool"),
    lambda: httpx.CloseError("close"),
    lambda: httpx.LocalProtocolError("local"),
])
def test_non_transient_exceptions_not_retried(exc_factory):
    runner, calls, clock = _build([exc_factory(), _ok()])
    r = runner.run(_mission())
    assert r.status in ("failed", "timeout")
    assert calls["n"] == 1
    assert clock.sleeps == []


def test_proxy_and_unsupported_protocol_fail():
    for exc in (httpx.ProxyError("p"), httpx.UnsupportedProtocol("u")):
        runner, _, _ = _build([exc, _ok()])
        assert runner.run(_mission()).status == "failed"


def test_pool_timeout_is_timeout_and_not_retried():
    runner, calls, _ = _build([httpx.PoolTimeout("pool"), _ok()])
    assert runner.run(_mission()).status == "timeout"
    assert calls["n"] == 1


@pytest.mark.parametrize("exc_factory", [
    lambda: httpx.ConnectError("c"), lambda: httpx.ReadError("r"),
    lambda: httpx.WriteError("w"), lambda: httpx.RemoteProtocolError("p"),
])
def test_four_transient_exceptions_are_retried(exc_factory):
    runner, calls, clock = _build([exc_factory(), _ok()])
    assert runner.run(_mission()).status == "completed"
    assert calls["n"] == 2
    assert clock.sleeps == [2]


def test_read_error_while_streaming_body_is_retried():
    class Broken(httpx.SyncByteStream):
        def __iter__(self):
            yield b"{"
            raise httpx.ReadError("connection reset")

    first = httpx.Response(200, stream=Broken())
    runner, calls, _ = _build([first, _ok()])
    assert runner.run(_mission()).status == "completed"
    assert calls["n"] == 2


def test_read_timeout_not_retried():
    runner, calls, clock = _build([httpx.ReadTimeout("slow"), _ok()])
    assert runner.run(_mission()).status == "timeout"
    assert calls["n"] == 1
    assert clock.sleeps == []


def test_malformed_ok_body_not_retried():
    runner, calls, _ = _build([httpx.Response(200, text="not json"), _ok()])
    assert runner.run(_mission()).status == "failed"
    assert calls["n"] == 1


def test_retry_does_not_consume_turns():
    # max_turns=2: 1 turn 目は tool 呼び出し (再試行 1 回)、2 turn 目で最終回答
    counter = {"n": 0}
    runner, calls, _ = _build(
        [_conn(), _ok(TOOL_CALL), _html(502), _html(503), _ok()],
        registry=_registry(counter))
    r = runner.run(_mission(max_turns=2))
    assert r.status == "completed"
    assert calls["n"] == 5
    assert counter["n"] == 1


def test_retry_does_not_run_tool_twice_and_max_turns_boundary():
    # 再試行が turn に数えられるなら max_turns=1 の 1 要求目で尽きる
    counter = {"n": 0}
    runner, calls, _ = _build([_conn(), _conn(), _ok(TOOL_CALL)],
                              registry=_registry(counter))
    r = runner.run(_mission(max_turns=1))
    assert r.status == "max_turns"
    assert calls["n"] == 3
    assert counter["n"] == 1


def test_transient_failure_logs_retry_lines(caplog):
    runner, _, _ = _build([_html(502), _conn(), _ok()])
    with caplog.at_level(logging.WARNING, logger="agentic_fx.local_runner"):
        runner.run(_mission())
    lines = [rec.getMessage() for rec in caplog.records
             if "transient failure" in rec.getMessage()]
    assert lines == [
        "llama-swap transient failure; retry 1/2 kind=http_502",
        "llama-swap transient failure; retry 2/2 kind=connecterror",
    ]


def test_no_retry_log_when_not_transient(caplog):
    runner, _, _ = _build([httpx.Response(400, json=CTX_BODY)])
    with caplog.at_level(logging.WARNING, logger="agentic_fx.local_runner"):
        runner.run(_mission())
    assert not any("transient failure" in rec.getMessage()
                   for rec in caplog.records)


def test_retries_reset_per_turn():
    runner, calls, clock = _build(
        [_conn(), _conn(), _ok(TOOL_CALL), _conn(), _conn(), _ok()])
    r = runner.run(_mission())
    assert r.status == "completed"
    assert calls["n"] == 6
    assert clock.sleeps == [2, 5, 2, 5]


def test_model_unloaded_match_ignores_case():
    runner, calls, _ = _build([_unloaded(500, "Model Unloaded"), _ok()])
    assert runner.run(_mission()).status == "completed"
    assert calls["n"] == 2


def test_abort_during_non_transient_failure_reports_abort_reason():
    clock = Clock()
    event = FakeEvent(clock)

    def fail_and_abort(request):
        event.set()
        return httpx.ProxyError("proxy")

    runner, calls, _ = _build([fail_and_abort], clock=clock, event=event)
    r = runner.run(_mission())
    assert r.status == "failed"
    assert r.reason == "aborted for test"
    assert calls["n"] == 1


def test_http_200_model_unloaded_envelope_is_retried():
    runner, calls, clock = _build([_unloaded(200), _ok()])
    assert runner.run(_mission()).status == "completed"
    assert calls["n"] == 2
    assert clock.sleeps == [2]


def test_http_200_model_unloaded_three_times_fails_with_last_reason():
    runner, calls, clock = _build([
        _unloaded(200, "model unloaded: first"),
        _unloaded(200, "model unloaded: second"),
        _unloaded(200, "model unloaded: last one")])
    r = runner.run(_mission())
    assert r.status == "failed"
    assert calls["n"] == 3
    assert clock.sleeps == [2, 5]
    assert r.reason == "model unloaded: last one"


def test_http_200_ok_is_single_call_without_wait():
    runner, calls, clock = _build([_ok(), _unloaded(200)])
    assert runner.run(_mission()).status == "completed"
    assert calls["n"] == 1
    assert clock.sleeps == []


def test_http_200_with_choices_and_error_envelope_is_not_transient():
    both = httpx.Response(200, json={
        "choices": [{"message": GOOD}],
        "error": {"message": "model unloaded: qwen"}})
    runner, calls, clock = _build([both, _unloaded(200)])
    assert runner.run(_mission()).status == "completed"
    assert calls["n"] == 1
    assert clock.sleeps == []


@pytest.mark.parametrize("status", [200, 500])
def test_deeply_nested_body_does_not_raise(status):
    body = b"[" * 60000
    runner, calls, clock = _build([httpx.Response(status, content=body)])
    r = runner.run(_mission())
    assert r.status == "failed"
    assert calls["n"] == 1
    assert clock.sleeps == []