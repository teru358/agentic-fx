"""確認記録の `daemon` は任意の真偽値で、無い旧記録も受け入れる。"""
from __future__ import annotations

import copy

import pytest

from agentic_fx.store.setup_record import (
    SetupRecord, read_setup_record, setup_record_path, write_setup_record)

BASE = {
    "version": 1, "completed_at": "2026-12-12T00:00:00+00:00", "mode": "interactive",
    "settings_schema_version": 8,
    "price": {"result": "ok"}, "llm_trade": {"result": "ok"}, "llm_improve": {"result": "ok"},
    "bridge_plan": "unused", "history": {"source": "yfinance"}, "indicators": {"installed": 0},
    "api": {"enabled": True, "result": "unchecked"}, "ops": {},
    "isolation": {"admitted": "unknown"}, "linger": {"state": "not_checked"},
    "start": {"result": "skipped"}, "unit": "not_installed",
}


def test_a_record_without_daemon_is_accepted(tmp_path):
    write_setup_record(tmp_path, SetupRecord(copy.deepcopy(BASE)))
    read = read_setup_record(tmp_path)
    assert read.state == "ok" and "daemon" not in read.record.data


@pytest.mark.parametrize("value", [True, False])
def test_daemon_round_trips(tmp_path, value):
    data = {**copy.deepcopy(BASE), "daemon": value}
    write_setup_record(tmp_path, SetupRecord(data))
    read = read_setup_record(tmp_path)
    assert read.state == "ok" and read.record.data["daemon"] is value


@pytest.mark.parametrize("value", ["yes", 1, 0, None, "true"])
def test_a_daemon_that_is_not_a_boolean_is_refused(tmp_path, value):
    data = {**copy.deepcopy(BASE), "daemon": value}
    with pytest.raises(ValueError):
        write_setup_record(tmp_path, SetupRecord(data))
    write_setup_record(tmp_path, SetupRecord(copy.deepcopy(BASE)))
    import json
    path = setup_record_path(tmp_path)
    path.write_text(json.dumps(data))
    assert read_setup_record(tmp_path).state == "corrupt"
