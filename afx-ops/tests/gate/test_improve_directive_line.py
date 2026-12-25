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
