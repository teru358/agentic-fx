"""status の data: 停止理由と次の操作 (daemon の API)。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agentic_fx.ops.contracts import ShellCaller
from agentic_fx.datafeed.outage import EMPTY_REPORT
from tests.ops.test_service_api_wiring import _app
from tests.test_service_app import NOW, _init

KEYS = {"state", "epoch", "phase", "next_action", "observe_failed", "problems", "stopped_since",
        "source"}


def _seed(app, **cols):
    app.outage._ensure_row(NOW)
    sets = ", ".join(f"{k}=?" for k in cols)
    app.outage.conn.execute(f"UPDATE datafeed_outage_state SET {sets} WHERE id=1",
                            tuple(cols.values()))
    app.outage.conn.commit()


def _data(app):
    return app.ops.status(ShellCaller.SHELL)["data"]


def test_ready_status_data_has_the_guidance_and_nothing_to_operate(tmp_path):
    _init(tmp_path)
    app = _app(tmp_path)
    app.outage.observe(NOW, EMPTY_REPORT)   # 起動待ちの観測を済ませる
    try:
        data = _data(app)
        assert set(data) == KEYS
        assert (data["state"], data["phase"], data["next_action"]) == ("ready", "ready", "none")
        assert data["problems"] == [] and data["stopped_since"] is None
    finally:
        app.close()


@pytest.mark.parametrize("word", ["stopped", "degraded", "restricted"])
def test_every_saved_stop_word_is_shown_as_one_stop_that_recovers_by_itself(tmp_path, word):
    _init(tmp_path)
    app = _app(tmp_path)
    app.outage.observe(NOW, EMPTY_REPORT)
    try:
        _seed(app, state=word, epoch=5, entered_degraded_at=NOW.isoformat(),
              recovered_notified_epoch=5, migration_confirmation_pending=1,
              resume_requested_at=NOW.isoformat(), resume_last_result="rejected_watermark")
        # 別の読み取りが ready を返しても、data の state は案内と同じ行から作る
        app.outage.state_from = lambda conn: "ready"
        data = _data(app)
        assert set(data) == KEYS
        assert (data["state"], data["phase"], data["next_action"]) == ("stopped", "stopped", "wait_recovery")
        assert (data["epoch"], data["stopped_since"]) == (5, NOW.isoformat())
    finally:
        app.close()


def test_a_guidance_read_failure_is_unknown_and_keeps_the_state_read_once(tmp_path):
    _init(tmp_path)
    app = _app(tmp_path)
    reads = []

    class _Outage:
        def state_from(self, conn):
            reads.append(1)
            return "ready"

    try:
        fn = app.ops._status_provider
        cells = dict(zip(fn.__code__.co_freevars, fn.__closure__))
        original = cells["outage"].cell_contents
        cells["outage"].cell_contents = _Outage()
        try:
            data = app.ops.status(ShellCaller.SHELL)["data"]
        finally:
            cells["outage"].cell_contents = original
        assert len(reads) == 1
        assert data["state"] == "ready"
        assert (data["phase"], data["next_action"]) == ("unknown", "check_status")
        from agentic_fx.datafeed.outage import unknown_guidance
        assert {k: v for k, v in data.items() if k != "state"} == unknown_guidance()
    finally:
        app.close()


def test_the_guidance_does_not_touch_the_scheduler_connection(tmp_path, monkeypatch):
    _init(tmp_path)
    app = _app(tmp_path)
    try:
        _seed(app, state="degraded", epoch=2, recovered_notified_epoch=2)
        expected = _data(app)
        with monkeypatch.context() as scoped:
            scoped.setattr(app.outage, "conn", SimpleNamespace(
                execute=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("outage.conn used"))))
            assert _data(app) == expected
    finally:
        app.close()


def test_a_machine_still_waiting_for_its_first_observation_says_so(tmp_path):
    _init(tmp_path)
    app = _app(tmp_path)
    try:
        data = _data(app)
        assert (data["state"], data["phase"], data["next_action"]) == (
            "stopped", "starting", "wait_recovery")
    finally:
        app.close()
