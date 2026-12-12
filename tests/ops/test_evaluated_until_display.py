"""承認詳細の「評価は <日時> の足まで (<n> 日遅れ)」: ops の材料、ctl・shell の表示、afx-ops の写しとの一致。"""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentic_fx.ops import client, evaluated_until_view

from .test_reevaluation_decision_lane import OPERATOR, Fixture, _shell
from tests.history_support import NOW, ready_evidence


def _afx_ops_module():
    path = Path(__file__).resolve().parents[2] / "afx-ops" / "afx_ops" / "evaluated_until_text.py"
    spec = importlib.util.spec_from_file_location("afx_ops_evaluated_until_text", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules[spec.name]
    return module


def _afx_ops_display_time():
    path = Path(__file__).resolve().parents[2] / "afx-ops" / "afx_ops" / "display_time.py"
    spec = importlib.util.spec_from_file_location("afx_ops_display_time_copy", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules[spec.name]
    return module


@pytest.fixture
def fx(ops_env):
    return Fixture(ops_env)


def _set_guard(fx, guard):
    payload = json.loads(fx.row()["payload_json"])
    if guard is ...:
        payload.pop("history_guard")
    else:
        payload["history_guard"] = guard
    fx.conn.execute("UPDATE approval_requests SET payload_json=? WHERE id=?",
                    (json.dumps(payload), fx.approval_id))
    fx.conn.commit()


def _late_evidence(days=3):
    evidence = ready_evidence(source="mt5", base_interval="5m", now=NOW - timedelta(days=days))
    evidence["checked_at"] = NOW.isoformat()
    return evidence


# ---------------------------------------------------------------- ops の材料

def test_the_detail_carries_only_the_evaluated_bar_and_the_days_behind(fx, ops_env):
    _set_guard(fx, _late_evidence(3))
    detail = ops_env.service().approval_detail(OPERATOR, fx.approval_id)
    view = detail["evaluated_until"]
    assert set(view) == {"bar", "days_behind"} and view["days_behind"] == 3
    assert datetime.fromisoformat(view["bar"]).tzinfo is not None


@pytest.mark.parametrize("guard", [..., None, "x", {}, {"latest_confirmed_bar": {}},
                                   {"latest_confirmed_bar": {"A": "bad"}, "checked_at": "x",
                                    "dataset": {"source": "mt5", "base_interval": "5m"}}])
def test_a_missing_or_unreadable_evidence_gives_null(fx, ops_env, guard):
    _set_guard(fx, guard)
    detail = ops_env.service().approval_detail(OPERATOR, fx.approval_id)
    assert "evaluated_until" in detail and detail["evaluated_until"] is None


# ---------------------------------------------------------------- ctl の表示

def test_the_ctl_detail_shows_the_line_in_the_display_zone():
    view = {"bar": "2026-11-09T11:55:00+00:00", "days_behind": 3}
    text = client.format_approval_detail(
        {"id": 7, "kind": "plugin", "status": "pending", "display_timezone": "Asia/Tokyo",
         "evaluated_until": view})
    assert "評価は 2026-11-09 20:55:00 +09:00 の足まで (3 日遅れ)" in text.split("\n")


@pytest.mark.parametrize("view", [None, "x", [], {}, {"bar": "x", "days_behind": 1},
                                  {"bar": "2026-11-09T11:55:00", "days_behind": 1},
                                  {"bar": "2026-11-09T11:55:00+00:00", "days_behind": "3"},
                                  {"bar": "2026-11-09T11:55:00+00:00", "days_behind": True},
                                  {"bar": "2026-11-09T11:55:00+00:00", "days_behind": -1},
                                  {"bar": 5, "days_behind": 1}])
def test_a_malformed_value_adds_no_line(view):
    text = client.format_approval_detail({"id": 7, "kind": "plugin", "status": "pending",
                                          "evaluated_until": view})
    assert "評価は " not in text and "approval #7" in text


# ---------------------------------------------------------------- shell と ctl と afx-ops の一致

def test_the_shell_ctl_and_web_wording_are_the_same(fx, ops_env):
    from agentic_fx.plugin import switch  # noqa: F401
    _set_guard(fx, _late_evidence(3))
    service = ops_env.service()
    detail = service.approval_detail(OPERATOR, fx.approval_id)
    detail["display_timezone"] = "UTC"
    ctl = [line for line in client.format_approval_detail(detail).split("\n")
           if line.startswith("評価は ")]
    shell = [line for line in _shell(ops_env, service)._approval_detail(fx.approval_id).split("\n")
             if line.startswith("評価は ")]
    other = _afx_ops_module()
    web = other.line(detail["evaluated_until"], lambda value: value)
    assert len(ctl) == len(shell) == 1 and web is not None
    assert ctl[0].split(" の足まで")[1] == shell[0].split(" の足まで")[1]
    assert shell[0].endswith("の足まで (3 日遅れ)") and ctl[0].endswith("の足まで (3 日遅れ)")
    assert web.endswith("の足まで (3 日遅れ)")


def test_the_afx_ops_copy_matches_the_daemon_side():
    other = _afx_ops_module()
    assert other.LINE_FORMAT == evaluated_until_view.LINE_FORMAT
    assert other.MAX_DAYS == evaluated_until_view.MAX_DAYS
    bar = datetime(2026, 11, 9, 11, 55, tzinfo=timezone.utc).isoformat()
    for view in ({"bar": bar, "days_behind": 0}, {"bar": bar, "days_behind": 36500},
                 {"bar": bar, "days_behind": 36501}, {"bar": bar, "days_behind": True},
                 {"bar": "2026-11-09T11:55:00", "days_behind": 1}, {"bar": bar},
                 None, "x", {"bar": bar, "days_behind": 2, "extra": 1}):
        daemon = evaluated_until_view.lines(view, lambda value: f"<{value}>")
        assert other.line(view, lambda value: f"<{value}>") == (daemon[0] if daemon else None)


# ---------------------------------------------------------------- 範囲外の日時

_OVERFLOWING_BARS = ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:00+00:00",
                     "9999-12-31T23:59:59.999999+00:00"]
_ZONES = ["UTC", "Asia/Tokyo", "America/New_York", "Pacific/Kiritimati", "Etc/GMT+12"]


@pytest.mark.parametrize("bar", _OVERFLOWING_BARS + ["0001-01-01T00:00:00+00:00"])
def test_the_detail_of_an_evidence_with_an_extreme_bar_still_opens(fx, ops_env, bar):
    evidence = _late_evidence(3)
    evidence["latest_confirmed_bar"] = {"USDJPY": bar}
    _set_guard(fx, evidence)
    detail = ops_env.service().approval_detail(OPERATOR, fx.approval_id)
    if bar in _OVERFLOWING_BARS:
        assert detail["evaluated_until"] is None
    text = client.format_approval_detail(dict(detail, display_timezone="Asia/Tokyo"))
    assert "approval #" in text


@pytest.mark.parametrize("zone", _ZONES)
@pytest.mark.parametrize("bar", ["0001-01-01T00:00:00+00:00", "9999-12-31T23:59:00+00:00"])
def test_the_display_of_a_bar_at_the_limits_never_raises_in_any_zone(bar, zone):
    view = {"bar": bar, "days_behind": 0}
    display = _afx_ops_display_time()
    ctl = evaluated_until_view.lines(view, lambda value: client._when(value, zone))
    web = _afx_ops_module().line(view, lambda value: display.convert_or_raw(
        value, zone, display.PRECISION_SECOND, raw=value, utc_fallback=True))
    assert len(ctl) == 1 and ctl[0].startswith("評価は ")
    assert web is not None and web.startswith("評価は ")
