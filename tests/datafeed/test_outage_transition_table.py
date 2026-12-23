"""停止と回復、開場時間による episode と通知の境界。"""
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.datafeed.outage_transition import Facts, KeyView, outage_transition

NOW = datetime(2026, 11, 18, 10, tzinfo=timezone.utc)


def row(state="ready", **kw):
    return {"state": state, "epoch": 5, "entered_degraded_at": None,
            "restricted_since": None, "ready_since": None, **kw}


def facts(now=NOW, *, kind="healthy", flat=True, **kw):
    key = KeyView(("USDJPY", "1m"), True,
                  {"failed": "failed", "empty": "empty"}.get(kind, "ok"),
                  kind == "stalled", None)
    return Facts(now=now, flat=flat, keys=(key,), healthy=kind == "healthy",
                 read_error=kind == "unreadable", **kw)


@pytest.mark.parametrize("state", ["ready", "stopped", "restricted", "degraded"])
@pytest.mark.parametrize("kind", ["healthy", "stalled", "failed", "empty", "unreadable"])
@pytest.mark.parametrize("flat", [False, True])
def test_state_table(state, kind, flat):
    nxt, eff = outage_transition(row(state), facts(kind=kind, flat=flat))
    assert nxt["state"] == ("ready" if kind == "healthy" else "stopped")
    assert nxt["epoch"] == (6 if state == "ready" and kind != "healthy" else 5)
    assert eff.blocked is (kind == "unreadable")


@pytest.mark.parametrize("seconds,epoch", [(299, 5), (300, 5), (301, 6)])
def test_restop_boundary(seconds, epoch):
    origin = NOW - timedelta(hours=1)
    nxt, eff = outage_transition(
        row(ready_since=(NOW - timedelta(seconds=seconds)).isoformat(),
            entered_degraded_at=origin.isoformat()), facts(kind="failed"))
    assert nxt["epoch"] == epoch
    assert nxt["entered_degraded_at"] == (origin if epoch == 5 else NOW).isoformat()
    assert eff.activities[0][0] == "datafeed_stopped"
    assert f"continued={epoch == 5}" in eff.activities[0][1]


def test_restop_counts_only_open_time():
    start = datetime(2026, 11, 20, 21, 58, tzinfo=timezone.utc)
    end = datetime(2026, 11, 22, 22, 3, tzinfo=timezone.utc)
    nxt, _ = outage_transition(row(ready_since=start.isoformat(),
                                   entered_degraded_at=NOW.isoformat()),
                                facts(end, kind="failed"))
    assert nxt["epoch"] == 5
    assert nxt["entered_degraded_at"] == NOW.isoformat()


@pytest.mark.parametrize("state", ["restricted", "degraded", "stopped"])
@pytest.mark.parametrize("has_origin", [False, True])
def test_legacy_origin_fallback_and_epoch(state, has_origin):
    origin = NOW - timedelta(minutes=20)
    nxt, _ = outage_transition(row(state, restricted_since=origin.isoformat() if has_origin else None),
                                facts(kind="failed"))
    assert nxt["epoch"] == 5
    assert nxt["entered_degraded_at"] == (origin if has_origin else NOW).isoformat()


@pytest.mark.parametrize("flat,seconds,want", [
    (False, 599, False), (False, 600, True), (False, 601, True),
    (True, 1799, False), (True, 1800, True), (True, 1801, True)])
def test_stop_notice_boundary(flat, seconds, want):
    _, eff = outage_transition(row("stopped", entered_degraded_at=(NOW - timedelta(seconds=seconds)).isoformat()),
                                facts(kind="failed", flat=flat))
    assert (("stopped", "") in eff.notices) is want


@pytest.mark.parametrize("seconds,want", [(299, False), (300, True), (301, True)])
@pytest.mark.parametrize("behind", [False, True])
def test_resumed_notice_waits_for_ready_time_and_protection(seconds, want, behind):
    _, eff = outage_transition(row(ready_since=(NOW - timedelta(seconds=seconds)).isoformat()),
                                facts(noticed=True, protection_behind=behind))
    assert (("resumed", "") in eff.notices) is (want and not behind)


def test_bad_tick_wins_over_resumed_at_exactly_five_minutes():
    nxt, eff = outage_transition(row(ready_since=(NOW - timedelta(minutes=5)).isoformat()),
                                facts(kind="failed", noticed=True))
    assert nxt["state"] == "stopped"
    assert ("resumed", "") not in eff.notices


def test_recovery_sets_ready_since_without_announcing_immediately():
    nxt, eff = outage_transition(row("degraded", entered_degraded_at=NOW.isoformat()),
                                facts(flat=False, noticed=True))
    assert nxt["ready_since"] == NOW.isoformat()
    assert eff.notices == ()
    assert eff.activities == (("datafeed_recovered", f"epoch=5 stopped_since={NOW:%Y-%m-%dT%H:%M:%SZ}"),)


def test_stop_activity_separates_one_minute_and_upper_reasons():
    keys = (KeyView(("USDJPY", "1m"), True, "failed", False, None),
            KeyView(("EURUSD", "1h"), False, "empty", True, None))
    _, eff = outage_transition(row(), Facts(now=NOW, flat=True, keys=keys, healthy=False))
    text = eff.activities[0][1]
    assert "one_m_failed=[('USDJPY', '1m')]" in text
    assert "upper_empty=[('EURUSD', '1h')]" in text
    assert "upper_stalled=[('EURUSD', '1h')]" in text


def test_old_awaiting_record_allows_a_timed_stop_but_existing_stop_does_not_repeat():
    origin = (NOW - timedelta(minutes=30)).isoformat()
    _, eff = outage_transition(row("stopped", entered_degraded_at=origin), facts(kind="failed", noticed=True))
    assert eff.notices == (("stopped", ""),)
    _, eff = outage_transition(row("stopped", entered_degraded_at=origin),
                                facts(kind="failed", noticed=True, stopped_recorded=True))
    assert eff.notices == ()
