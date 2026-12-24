"""`/v1/events` の非 200 の分類。一時的な拒否は待って読み直し、直らない原因だけを恒久にする。"""
from __future__ import annotations

import asyncio

import pytest

from afx_ops.api_client import Reply
from afx_ops.bot import adapter as adapter_module
from afx_ops.bot.adapter import BotFailure
from afx_ops.bot.exits import rc_for_reason

from test_event_cursor_init import _Events, _Process, _health, _page


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def make(tmp_path):
    made = []

    def build(*pages):
        client = _Events(*pages)
        proc = _Process(tmp_path, client)
        proc._path = tmp_path / "bot.snapshot"
        proc.clock = _Clock()
        proc.adapter._now = proc.clock
        made.append(proc)
        return proc

    yield build
    for proc in made:
        proc.close()


def _refused(status: int, retry_after: int | None = None) -> Reply:
    return Reply(status, None, "unavailable", retry_after)


# status, 終了理由 (None は待って読み直す)
STATUS_ROWS = [
    (400, "events_invalid"), (401, "events_invalid"), (403, "events_invalid"),
    (404, "events_invalid"), (405, "events_invalid"), (408, None), (409, "events_invalid"),
    (411, "events_invalid"), (413, "events_invalid"), (429, None), (500, None), (502, None),
    (503, None), (504, None),
]


@pytest.mark.parametrize("status, reason", STATUS_ROWS)
def test_each_status_is_either_waited_out_or_permanent(make, status, reason):
    proc = make(_refused(status), _page([_health(1)]))
    proc.start()
    if reason is not None:
        with pytest.raises(BotFailure) as caught:
            proc.poll()
        assert caught.value.reason == reason and rc_for_reason(reason) == 78
        return
    proc.poll()
    assert proc.adapter.gate.state.event_cursor_initialized is False
    proc.clock.now += adapter_module.EVENTS_BACKOFF_SECONDS
    proc.poll()
    assert proc.adapter.gate.state.cursor == 1


@pytest.mark.parametrize("reply", [
    Reply(200, None, None), Reply(200, {"events": []}, None),
    Reply(200, {"events": [], "high_watermark": 1}, "x"), Reply(204, None, None),
    Reply(302, None, None),
])
def test_a_reply_of_the_wrong_shape_stays_permanent(make, reply):
    proc = make(reply)
    proc.start()
    with pytest.raises(BotFailure, match="events_invalid"):
        proc.poll()


def test_the_wait_doubles_up_to_the_cap_and_then_ends_as_transient(make):
    limit = adapter_module.EVENTS_RETRY_LIMIT
    proc = make(*[_refused(503)] * limit)
    proc.start()
    waits = []
    for attempt in range(1, limit):
        proc.poll()
        start = proc.clock.now
        # 待ちの間は問合せない
        proc.clock.now = start + 0.5
        proc.poll()
        assert len(proc.adapter.client.afters) == attempt
        wait = min(2.0 * 2 ** (attempt - 1), 60.0)
        proc.clock.now = start + wait - 0.01
        proc.poll()
        assert len(proc.adapter.client.afters) == attempt
        proc.clock.now = start + wait
        waits.append(wait)
    assert waits == [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0]
    with pytest.raises(BotFailure) as caught:
        proc.poll()
    assert caught.value.reason == "events_unavailable"
    assert rc_for_reason("events_unavailable") == 79
    # 監視窓 (10 分) より前に自分で終わる
    assert sum(waits) < 600


def test_one_good_page_resets_the_count(make):
    limit = adapter_module.EVENTS_RETRY_LIMIT
    proc = make(*[_refused(503)] * (limit - 1), _page([_health(1)]), _refused(503))
    proc.start()
    for _ in range(limit + 1):
        proc.poll()
        proc.clock.now += 1000
    assert proc.adapter.client.pages == []


@pytest.mark.parametrize("retry_after, wait", [(30, 30.0), (1, 2.0), (10_000, 60.0)])
def test_retry_after_lengthens_the_wait_within_the_cap(make, retry_after, wait):
    proc = make(_refused(429, retry_after), _page([_health(1)]))
    proc.start()
    proc.poll()
    proc.clock.now += wait - 0.01
    proc.poll()
    assert len(proc.adapter.client.afters) == 1
    proc.clock.now += 0.01
    proc.poll()
    assert len(proc.adapter.client.afters) == 2


def test_the_rest_of_the_poll_round_keeps_running_while_waiting(make):
    proc = make(_refused(503))
    proc.start()
    asyncio.run(proc.adapter.poll_once())
    asyncio.run(proc.adapter.poll_once())
    assert len(proc.adapter.client.afters) == 1
