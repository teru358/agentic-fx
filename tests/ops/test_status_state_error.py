"""状態ファイルを読めない間の status は kill switch 欄だけ「不明」にして続行する。"""
import fcntl
import os
import threading

import pytest

from agentic_fx.core.paper_dd import PaperDDHealth
from agentic_fx.ops.contracts import ErrorCode, OpsError, Principal
from agentic_fx.store.state import AppState, StateStore


def _service(ops_env, *, record_only=False):
    store = StateStore(ops_env.state._path, must_exist=True)
    store.save(AppState(initialized=True))
    overrides = {"state_store": store}
    if record_only:
        overrides["paper_dd_health"] = PaperDDHealth(threading.RLock())
    return ops_env.service(**overrides), store


def test_a_readable_state_keeps_the_existing_shape(ops_env):
    service, _ = _service(ops_env)
    kill_switch = service.status(Principal.OPS_WEB)["kill_switch"]
    assert set(kill_switch) == {"latched", "generation", "latched_at",
                                "reconcile_required"}


@pytest.mark.parametrize("content,expected", [
    (None, "missing"),
    ("{not json", "unreadable"),
    ("[]", "unreadable"),
    ('{"initialized": true}', "unreadable"),
    ("[" * 100_000, "unreadable"),
])
def test_an_unreadable_state_gives_a_partial_status(ops_env, content, expected):
    service, store = _service(ops_env)
    path = store._path
    if content is None:
        path.unlink()
    else:
        path.write_text(content, encoding="utf-8")
    data = service.status(Principal.OPS_WEB)
    assert data["kill_switch"] == {"state_error": expected}
    assert "latched" not in data["kill_switch"]


def test_the_other_fields_of_status_are_still_returned(ops_env):
    service, store = _service(ops_env)
    store._path.unlink()
    data = service.status(Principal.OPS_WEB)
    healthy_service, healthy_store = _service(ops_env)
    healthy_store.save(AppState(initialized=True))
    healthy = healthy_service.status(Principal.OPS_WEB)
    assert set(data) == set(healthy)
    assert data["kill_switch"] == {"state_error": "missing"}


def test_record_only_is_added_next_to_the_error(ops_env):
    service, store = _service(ops_env, record_only=True)
    store._path.unlink()
    assert service.status(Principal.OPS_WEB)["kill_switch"] == {
        "state_error": "missing", "record_only": True}
    store._path.write_text("{", encoding="utf-8")
    assert service.status(Principal.OPS_WEB)["kill_switch"] == {
        "state_error": "unreadable", "record_only": True}


def test_a_lock_deadline_keeps_its_mapping_and_is_not_a_state_error(ops_env):
    service, store = _service(ops_env)
    fd = os.open(str(store._path) + ".lock", os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with pytest.raises(OpsError) as raised:
            service.status(Principal.OPS_WEB, deadline=ops_env.mono() - 1.0)
    finally:
        os.close(fd)
    assert raised.value.code is ErrorCode.REQUEST_TIMEOUT


def test_a_cancelled_wait_keeps_its_mapping(ops_env):
    service, store = _service(ops_env)
    service.stop_event.set()
    fd = os.open(str(store._path) + ".lock", os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with pytest.raises(OpsError) as raised:
            service.status(Principal.OPS_WEB)
    finally:
        os.close(fd)
    assert raised.value.code is ErrorCode.UNAVAILABLE


def test_performance_stays_unknown_when_the_state_is_missing(ops_env):
    service, store = _service(ops_env)
    store._path.unlink()
    data = service.performance(Principal.OPS_WEB, "7d")
    assert data["current"]["kill_switch"] is None


@pytest.mark.parametrize("record_only", [True, False])
@pytest.mark.parametrize("cause", ["missing", "unreadable"])
def test_the_partial_dto_passes_through_the_ctl_formatter(record_only, cause):
    from agentic_fx.ops.client import format_status
    kill_switch = {"state_error": cause}
    if record_only:
        kill_switch["record_only"] = True
    text = format_status({"kill_switch": kill_switch, "balance": 1.0,
                          "equity": 2.0, "orders": {"active": 0}})
    assert "残高" in text and "kill switch:" in text
