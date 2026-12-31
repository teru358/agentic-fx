"""改善の監理の道具から、本物の運用 API と supervisor の繰り返しまでを通す。

loop だけは、DB に実行の行を書く差し替え。"""
from __future__ import annotations

from datetime import timedelta

import pytest

from agentic_fx.ops import keys
from agentic_fx.ops.client import ApiClient
from agentic_fx.ops.contracts import Principal

from ..core._improve_repeat_helpers import NOW, build
from ._api import make_api
from .test_mcp_server import _call


@pytest.fixture
def live(ops_env, monkeypatch):
    ops_env.wall.now = NOW
    directory = keys.key_dir(ops_env.root)
    keys.ensure_initialized(directory, root=ops_env.root)
    keys.enroll(directory, Principal.SUPERVISOR)
    # 相手の process の照合は instance.lock が要るので、ここでは行わない
    monkeypatch.setattr(ApiClient, "_verify", lambda _client, _sock: None)
    sup, _loop = build(ops_env.db_path, ops_env.root, ())
    api = make_api(ops_env, service_kwargs={"improve_supervisor": sup})
    yield api
    api.server.stop(5.0)


def _settle(api):
    assert api.service._directive_job[0].done.wait(10)


def test_a_directive_runs_from_start_to_the_last_run_through_the_tools(live, ops_env):
    root = ops_env.root
    empty = _call(root, "afx_improve")
    assert (empty["seq"], empty["directive"], empty["runs"]) == (0, None, [])

    start = {"action": "start", "seq": 0, "objective": "出来高の指標を軸にする。PF を重視",
             "deadline_at": (NOW + timedelta(days=1)).isoformat(), "max_runs": 2, "runs": 1}
    started = _call(root, "afx_improve_run", start)
    assert started["applied"] is True and started["state"]["running"] is True
    _settle(live)

    seen = _call(root, "afx_improve")
    assert seen["directive"]["remaining_runs"] == 1 and seen["running"] is False
    assert [run["state"] for run in seen["runs"]] == ["completed"]
    # 表示の正規化で句点は「.」になるが、文は欠けない
    assert seen["untrusted_text"]["objective"] == "出来高の指標を軸にする. PF を重視"

    stale = _call(root, "afx_improve_run", {"action": "continue", "seq": 0, "runs": 1})
    assert (stale["applied"], stale["reason"]) == (False, "seq_mismatch")

    more = _call(root, "afx_improve_run",
                 {"action": "continue", "seq": seen["seq"], "runs": 5, "note": "別の足も見る"})
    assert more["applied"] is True
    _settle(live)
    done = _call(root, "afx_improve")
    assert (done["directive"]["state"], done["directive"]["end_reason"]) == ("ended", "used_up")
    assert len(done["runs"]) == 2


def test_a_refused_body_is_told_apart_from_an_unknown_result(live, ops_env):
    past = {"action": "start", "seq": 0, "objective": "目的",
            "deadline_at": (NOW - timedelta(days=1)).isoformat(), "max_runs": 1, "runs": 1}
    refused = _call(ops_env.root, "afx_improve_run", past)
    assert (refused["applied"], refused["reason"]) == (False, "invalid_argument")
    assert _call(ops_env.root, "afx_improve")["directive"] is None


def test_hypothesis_reaches_mcp_through_http(live, ops_env):
    import json

    start = {"action": "start", "seq": 0, "objective": "仮説を調べる",
             "deadline_at": (NOW + timedelta(days=1)).isoformat(), "max_runs": 1, "runs": 1}
    _call(ops_env.root, "afx_improve_run", start)
    _settle(live)
    conn = ops_env.connect()
    mission = conn.execute("SELECT mission_id FROM improve_directive_runs").fetchone()[0]
    conn.execute("DROP TRIGGER improve_run_summaries_no_update")
    conn.execute("DROP TRIGGER improve_run_notices_no_update")
    conn.execute("UPDATE improve_run_summaries SET state='ok', summary_json=? WHERE mission_id=?",
                 (json.dumps({"hypothesis": {"idea": "値動きの仮説", "backlog_id": None}}), mission))
    conn.execute("UPDATE improve_run_notices SET observation_text=NULL WHERE mission_id=?", (mission,))
    conn.commit()
    conn.close()
    response = live.client(Principal.SUPERVISOR).get("/v1/supervise/improve")
    assert response.status_code == 200
    assert response.json()["data"]["runs"][0]["handover"] == ["仮説: 値動きの仮説"]
    assert _call(ops_env.root, "afx_improve")["untrusted_text"]["handover"] == [
        {"no": 1, "mission_id": mission, "lines": ["仮説: 値動きの仮説"]}]
