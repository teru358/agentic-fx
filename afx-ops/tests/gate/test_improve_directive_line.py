"""監理の指示から始まった改善の通知に添える、指示の残り。"""
from __future__ import annotations

import pytest

from afx_ops import improve_events
from afx_ops.gate.improve_render import render_improve_finish, render_improve_start

_BASE = {"state": "started", "trigger": "manual", "result_code": None, "reason_code": None,
         "tool_calls": None, "ref": "improve:7"}
_LEFT = {"directive_remaining_runs": 2, "directive_deadline_epoch": 1800000000}
_LINE = "監理の指示: 残り 2 回 / 期限 <t:1800000000:f>"


def _fields(**extra):
    return {key: value for key, value in {**_BASE, **extra}.items() if key != "ref"}


def test_the_two_values_are_accepted_together_only():
    assert improve_events.valid_fields(_fields(**_LEFT))
    assert improve_events.valid_fields(_fields())
    for key in _LEFT:
        assert not improve_events.valid_fields(_fields(**{key: 1}))
    for bad in (-1, True, "2", 1.0):
        assert not improve_events.valid_fields(
            _fields(**{**_LEFT, "directive_remaining_runs": bad}))


@pytest.mark.parametrize("detail", [None, {"backend": "local", "model": "m"}])
def test_the_start_notice_says_it_came_from_a_directive(detail):
    assert _LINE in render_improve_start({**_BASE, **_LEFT}, detail)
    assert "監理" not in render_improve_start(dict(_BASE), detail)


def test_the_finish_notice_without_detail_says_it_too():
    payload = {**_BASE, "state": "finished", "result_code": "failed", "reason_code": "timeout",
               **_LEFT}
    assert _LINE in render_improve_finish(payload, None)


_UNLIMITED = {"repeat_run": 3, "repeat_max_runs": None, "repeat_elapsed_sec": 720,
              "repeat_duration_sec": 3600, "directive_remaining_runs": None,
              "directive_deadline_epoch": 1800000000}


def test_no_limit_is_accepted_as_null_and_said_so():
    assert improve_events.valid_fields(_fields(**_UNLIMITED))
    text = render_improve_start({**_BASE, **_UNLIMITED},
                                {"backend": "local", "model": "m"})
    assert "監理の指示: 回数の上限なし / 期限 <t:1800000000:f>" in text
    assert "繰り返し 3 回目 · 12m/1h00m" in text


@pytest.mark.parametrize("missing", ["repeat_max_runs", "directive_remaining_runs"])
def test_a_limit_must_be_stated_even_when_there_is_none(missing):
    fields = _fields(**_UNLIMITED)
    del fields[missing]
    assert not improve_events.valid_fields(fields)
