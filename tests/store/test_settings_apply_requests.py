"""設定の反映の依頼の行: 遷移・段・同時 1 件・反映の回数。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx.store import db
from agentic_fx.store import supervise_requests as store

NOW = datetime(2026, 12, 27, 3, 0, tzinfo=timezone.utc)


@pytest.fixture
def conn(tmp_path):
    conn = db.connect(tmp_path / "a.db")
    db.init_db(conn)
    return conn


def make(conn, kind=store.KIND_SETTINGS_APPLY):
    return store.create(conn, kind=kind, target_key=kind, target={}, snapshot={}, body="x",
                        reason_text="r", now=NOW)


def test_running_can_become_invalidated_with_a_detail(conn):
    request_id = make(conn)
    assert store.set_state(conn, request_id, store.RUNNING, NOW, decided_by="a")
    assert store.set_state(conn, request_id, store.INVALIDATED, NOW, outcome="file_changed",
                           detail={"kept_file": "k"})
    row = store.get(conn, request_id)
    assert (row["state"], json.loads(row["detail_json"])) == ("invalidated", {"kept_file": "k"})
    assert not store.set_state(conn, request_id, store.DONE, NOW)


def test_stage_moves_one_way_and_only_while_running(conn):
    request_id = make(conn)
    assert not store.set_stage(conn, request_id, store.STAGE_DRAINING, after=None)
    store.set_state(conn, request_id, store.RUNNING, NOW)
    assert not store.set_stage(conn, request_id, store.STAGE_HANDED_OFF,
                               after=store.STAGE_DRAINING)
    assert store.set_stage(conn, request_id, store.STAGE_DRAINING, after=None)
    assert store.set_stage(conn, request_id, store.STAGE_HANDED_OFF, after=store.STAGE_DRAINING)
    assert not store.set_stage(conn, request_id, store.STAGE_HANDED_OFF,
                               after=store.STAGE_DRAINING)
    with pytest.raises(sqlite3.IntegrityError):
        store.set_stage(conn, request_id, "other", after=store.STAGE_HANDED_OFF)


def test_waiting_and_running_count_as_the_one_open_request(conn):
    make(conn, kind="policy_add")
    assert store.open_settings_apply(conn) is None
    request_id = make(conn)
    assert store.open_settings_apply(conn)["id"] == request_id
    store.set_state(conn, request_id, store.RUNNING, NOW)
    assert store.open_settings_apply(conn)["id"] == request_id
    store.set_state(conn, request_id, store.FAILED, NOW)
    assert store.open_settings_apply(conn) is None


def test_only_applies_that_reached_the_restart_are_counted(conn):
    for stage, finished in [("handed_off", NOW), ("handed_off", None), ("draining", NOW),
                            ("handed_off", NOW - timedelta(minutes=31))]:
        request_id = make(conn)
        conn.execute("UPDATE supervise_requests SET state=?, stage=?, finished_at=? WHERE id=?",
                     ("done", stage, finished and finished.isoformat(), request_id))
    assert store.recent_applies(conn, NOW) == 2
