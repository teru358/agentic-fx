"""web の承認詳細の「評価は <日時> の足まで (<n> 日遅れ)」。値が無い・形が違うときは出さない。"""
from __future__ import annotations

import html

import pytest

from afx_ops import display_time, display_zone
from afx_ops.web import render
from tests.gate.test_reevaluation_display import CHANGE


@pytest.fixture(autouse=True)
def _fresh_zone_state(monkeypatch):
    monkeypatch.setattr(display_zone, "_warned", False)
    display_time.clear_zone_cache()
    yield
    display_time.clear_zone_cache()


def _page(**fields) -> str:
    data = {"id": 7, "kind": "plugin", "status": "pending", "change": dict(CHANGE),
            "payload_sha256": "a" * 64, "display_timezone": "Asia/Tokyo"}
    data.update(fields)
    return html.unescape(render.render_approval(data, None, "overview").decode())


def test_the_overview_shows_the_line_in_the_display_zone():
    page = _page(evaluated_until={"bar": "2026-11-09T11:55:00+00:00", "days_behind": 3})
    assert "<p>評価は 2026-11-09 20:55:00 +09:00 の足まで (3 日遅れ)</p>" in page


@pytest.mark.parametrize("view", [None, "x", {}, {"bar": "x", "days_behind": 1},
                                  {"bar": "2026-11-09T11:55:00+00:00", "days_behind": "3"},
                                  {"bar": "<script>", "days_behind": 1}])
def test_a_missing_or_malformed_value_shows_nothing(view):
    page = _page(evaluated_until=view)
    assert "評価は " not in page and "<script>" not in page


def test_an_old_daemon_without_the_field_shows_nothing():
    assert "評価は " not in _page()
