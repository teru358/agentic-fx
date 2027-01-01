from __future__ import annotations

import pytest

from afx_ops.notify.payload import PayloadError, encode_event


EVENTS = {
    "news_source_freshness": ("news:4", {
        "name": "boj", "state": "stale", "days": 10, "line_days": 4, "empty": 0,
    }),
    "ops_request_terminal": ("audit:12", {
        "endpoint_code": "policy", "result_code": "ok",
        "authenticated_principal": "operator",
    }),
    "approval_state_changed": ("approval:3", {
        "state": "rejected", "decision_code": "reject", "decided_by": "api:approver",
    }),
    "job_state_changed": ("job:" + "0123456789abcdef" * 2, {
        "job_kind": "ask", "state": "done", "result_code": "ok",
    }),
    "guard_state_changed": ("instance", {
        "guard_kind": "kill_switch", "state": "released", "generation": 2,
    }),
    "service_health_changed": ("instance", {
        "component_code": "api", "health_code": "ok",
    }),
    "event_stream_health": ("instance", {
        "failure_count": 1, "first_failed_at": None, "last_failed_at": None,
    }),
}


@pytest.mark.parametrize("code", sorted(EVENTS))
def test_each_event_code_projects_only_its_allowed_fields(code):
    ref, fields = EVENTS[code]
    event = {"id": 9, "ts": "2026-10-11T00:00:00+00:00", "code": code,
             "ref": ref, "fields": fields}

    payload = encode_event(event)

    expected = {"event_id": 9, "ts": "2026-10-11T00:00:00+00:00", "code": code,
                "ref": ref}
    expected.update({key: value for key, value in fields.items() if key != "decided_by"})
    assert payload == expected
    assert "decided_by" not in payload


def test_approval_event_without_decided_by_is_still_delivered():
    event = {"id": 4, "ts": "2026-10-11T00:00:00+00:00", "code": "approval_state_changed",
             "ref": "approval:3", "fields": {"state": "pending", "decision_code": "none"}}
    assert encode_event(event) == {"event_id": 4, "ts": "2026-10-11T00:00:00+00:00",
                                   "code": "approval_state_changed", "ref": "approval:3",
                                   "state": "pending", "decision_code": "none"}


def test_decided_by_is_checked_when_present_but_never_sent():
    event = {"id": 4, "ts": "2026-10-11T00:00:00+00:00", "code": "approval_state_changed",
             "ref": "approval:3", "fields": {"state": "pending", "decision_code": "none",
                                             "decided_by": "has spaces"}}
    with pytest.raises(PayloadError):
        encode_event(event)


@pytest.mark.parametrize("event", [
    {"id": 1, "ts": "2026-10-11T00:00:00+00:00", "code": "unknown", "ref": "x", "fields": {}},
    {"id": 1, "ts": "2026-10-11T00:00:00+00:00", "code": "service_health_changed",
     "ref": "instance", "fields": {"component_code": "api", "health_code": "ok", "extra": "x"}},
    {"id": True, "ts": "2026-10-11T00:00:00+00:00", "code": "service_health_changed",
     "ref": "instance", "fields": {"component_code": "api", "health_code": "ok"}},
    {"id": 1, "ts": "free text", "code": "service_health_changed",
     "ref": "instance", "fields": {"component_code": "api", "health_code": "ok"}},
    {"id": 1, "ts": "2026-10-11T00:00:00+00:00", "code": "service_health_changed",
     "ref": "instance", "fields": {"component_code": "api"}},
    {"id": 1, "ts": "2026-10-11T00:00:00+00:00", "code": "unknown_code",
     "ref": "audit:12", "fields": {"endpoint_code": "policy", "result_code": "ok",
                                   "authenticated_principal": "operator"}},
    {"id": 1, "ts": "2026-10-11T00:00:00+00:00", "code": "job_state_changed",
     "ref": "job:0123", "fields": {"job_kind": "ask", "state": "done", "result_code": "ok"}},
    {"id": 1, "ts": "2026-10-11T00:00:00+00:00", "code": "event_stream_health",
     "ref": "instance", "fields": {"failure_count": -1, "first_failed_at": None,
                                   "last_failed_at": None}},
])
def test_invalid_or_extra_event_content_fails_closed(event):
    with pytest.raises(PayloadError):
        encode_event(event)


GATE_KEYS = ("gate_warnings", "similar_to", "scale_columns")


def test_no_event_code_may_carry_an_indicator_gate_field():
    from afx_ops.notify.payload import ALLOWED_FIELDS
    for code, fields in ALLOWED_FIELDS.items():
        assert not set(GATE_KEYS) & set(fields), code


@pytest.mark.parametrize("key", GATE_KEYS)
@pytest.mark.parametrize("code", sorted(EVENTS))
def test_an_event_carrying_a_gate_field_is_refused_not_forwarded(code, key):
    ref, fields = EVENTS[code]
    event = {"id": 9, "ts": "2026-10-11T00:00:00+00:00", "code": code, "ref": ref,
             "fields": {**fields, key: ["scale_dependent"]}}
    with pytest.raises(PayloadError):
        encode_event(event)


@pytest.mark.parametrize("key", GATE_KEYS)
def test_a_submitted_improve_notice_with_a_gate_field_is_refused(key):
    event = {"id": 9, "ts": "2026-10-11T00:00:00+00:00", "code": "improve_run_changed",
             "ref": "improve:5",
             "fields": {"state": "finished", "trigger": "scheduled",
                        "result_code": "submitted", "reason_code": None,
                        "tool_calls": 3, key: ["scale_dependent"]}}
    with pytest.raises(PayloadError):
        encode_event(event)


@pytest.mark.parametrize("state", ["stopped", "contact_stopped", "awaiting_resume", "resume_requested",
                                   "resume_accepted", "resume_rejected", "resume_already_ready",
                                   "resumed"])
@pytest.mark.parametrize("generation", [None, 0, 66])
def test_data_feed_guard_event_passes_the_existing_payload_check(state, generation):
    event = {"id": 5, "ts": "2026-10-11T00:00:00+00:00", "code": "guard_state_changed", "ref": "instance",
             "fields": {"guard_kind": "data_feed", "state": state, "generation": generation}}
    assert encode_event(event) == {"event_id": 5, "ts": "2026-10-11T00:00:00+00:00",
                                   "code": "guard_state_changed", "ref": "instance",
                                   "guard_kind": "data_feed", "state": state, "generation": generation}
