from __future__ import annotations

from datetime import datetime, timezone

from agentic_fx.core.plugin_files import content_hash_of_dir
from agentic_fx.loops.baseline_monitor import monitor_summary
from agentic_fx.ops.contracts import Principal
from agentic_fx.store import approvals, backtest_runs


NOW = datetime(2026, 10, 30, tzinfo=timezone.utc)


def test_approval_detail_warns_when_deployed_hash_differs_from_comparison_base(ops_env):
    """Removing the live-hash check must make this warning disappear and fail."""
    deployed = ops_env.plugins_root / "s"
    deployed.mkdir()
    (deployed / "plugin.py").write_text("x = 1\n")
    (deployed / "config.yaml").write_text("kind: strategy\n")
    live_hash = content_hash_of_dir(deployed)
    approval_id = ops_env.raw_approval(payload={
        "name": "s", "baseline": {"base_content_hash": "b" * 64,
        "comparison": {"verdict": "improved", "stages": {}}}})

    detail = ops_env.service().approval_detail(Principal.OPERATOR, approval_id)

    assert detail["baseline"]["base_content_hash"] == "b" * 64
    assert detail["baseline_hash_warning"] == {"expected": "b" * 12, "actual": live_hash[:12]}


def _row(conn, *, content_hash, variant, mission_id, pf=1.2, avg_r=0.2, ref=None,
         period=(datetime(2026, 9, 15, tzinfo=timezone.utc), NOW), outcome="not_improved",
         name="s", pair="USDJPY"):
    backtest_runs.save_harness_run(
        conn, scope="holdout_gate", plugin_ref=f"plugins/{name}", content_hash=content_hash,
        kind="strategy", pair=pair, timeframe="1h", source="test", base_interval="1m",
        period=period, metrics={"pf": pf, "avg_r": avg_r}, settings_hash="x",
        core_commit="x", initial_balance=1.0, now=NOW, variant=variant,
        ref_content_hash=ref, mission_id=mission_id, mission_outcome=outcome)


def _adopted(conn, base="b" * 64, window=(datetime(2026, 9, 1, tzinfo=timezone.utc),
                                          datetime(2026, 10, 1, tzinfo=timezone.utc))):
    approved = approvals.create(conn, "plugin", {"name": "s", "content_hash": base}, NOW)
    conn.execute("UPDATE approval_requests SET status='approved' WHERE id=?", (approved,))
    _row(conn, content_hash=base, variant="candidate", mission_id=900, period=window,
         outcome="improved")


def _compare(conn, mission, candidate, *, pf, avg_r, base="b" * 64, submitted=None, **kw):
    _row(conn, content_hash=candidate, variant="candidate", mission_id=mission, pf=pf,
         avg_r=avg_r, **kw)
    _row(conn, content_hash=base, variant="baseline", mission_id=mission, ref=candidate, **kw)
    if submitted:
        approvals.create(conn, "plugin", {"name": "s", "content_hash": candidate, "baseline": {
            "base_content_hash": base, "comparison": {"verdict": submitted, "stages": {}}}}, NOW)


def test_monitor_reads_candidate_and_baseline_rows_and_adoption_window(ops_env):
    """The adoption window comes from the deployed version's own holdout row; a missing
    record is null and is excluded from n."""
    conn = ops_env.conn
    _adopted(conn)
    _compare(conn, 1, "c" * 64, pf=1.2, avg_r=0.2, submitted="improved")
    summary = monitor_summary(conn)
    assert summary == [{"strategy": "s", "attempts": 1,
                        "by_candidate_hash": [{"candidate": "c" * 12, "base": "b" * 12,
                                               "verdict": "improved", "monotone_run": 1}],
                        "not_submitted_share": 0.0, "unavailable_rate": 0.0,
                        "window_overlap": {"mean": 16 / 45, "n": 1}}]


def test_monitor_window_overlap_is_null_and_not_counted_without_an_adoption_record(ops_env):
    conn = ops_env.conn
    _compare(conn, 1, "c" * 64, pf=1.2, avg_r=0.2)
    (row,) = monitor_summary(conn)
    assert row["window_overlap"] == {"mean": None, "n": 0}
    assert row["not_submitted_share"] == 1.0
    assert row["by_candidate_hash"][0]["verdict"] == "not_improved"


def test_monitor_counts_an_unavailable_submission_that_left_no_baseline_row(ops_env):
    conn = ops_env.conn
    approvals.create(conn, "plugin", {"name": "s", "content_hash": "d" * 64, "mission_id": 5,
                                      "baseline": {"base_content_hash": "b" * 64, "comparison": {
                                          "verdict": "unavailable", "reason": "x",
                                          "stages": {}}}}, NOW)
    (row,) = monitor_summary(conn)
    assert row["attempts"] == 1 and row["unavailable_rate"] == 1.0
    assert row["not_submitted_share"] == 0.0
    assert row["by_candidate_hash"][0]["verdict"] == "unavailable"


def test_a_reevaluation_row_does_not_replace_the_window_the_version_was_adopted_with(ops_env):
    """Dropping the reevaluation exclusion makes the later row win and the overlap change."""
    conn = ops_env.conn
    _adopted(conn)
    later = (datetime(2026, 10, 10, tzinfo=timezone.utc), datetime(2026, 10, 20, tzinfo=timezone.utc))
    _row(conn, content_hash="b" * 64, variant="candidate", mission_id=None, period=later,
         outcome="reevaluation")
    _compare(conn, 1, "1" * 64, pf=1.1, avg_r=0.1)

    (summary,) = monitor_summary(conn)

    assert summary["window_overlap"] == {"mean": 16 / 45, "n": 1}


def test_monitor_reads_adoption_windows_in_one_select_regardless_of_the_row_count(ops_env):
    """Going back to one SELECT per baseline row must raise the counted statements."""
    conn = ops_env.conn
    _adopted(conn)
    for mission in range(1, 9):
        _compare(conn, mission, f"{mission:x}" * 64, pf=1.1, avg_r=0.1)
    seen = []
    conn.set_trace_callback(seen.append)
    try:
        summary = monitor_summary(conn)
    finally:
        conn.set_trace_callback(None)
    window_selects = [q for q in seen if "period_start,period_end" in q or
                      "content_hash,pair,period_start,period_end" in q]
    assert len(window_selects) == 1
    assert summary[0]["window_overlap"] == {"mean": 16 / 45, "n": 8}


def test_monitor_monotone_run_grows_only_while_both_metrics_move_the_same_way(ops_env):
    conn = ops_env.conn
    for mission, (pf, avg_r) in enumerate([(1.1, 0.1), (1.2, 0.2), (1.3, 0.3), (1.3, 0.4),
                                           (1.4, 0.5), (1.2, 0.3)], start=1):
        _compare(conn, mission, f"{mission:x}" * 64, pf=pf, avg_r=avg_r)
    (row,) = monitor_summary(conn)
    assert [h["monotone_run"] for h in row["by_candidate_hash"]] == [1, 2, 3, 1, 2, 2]


def test_the_report_section_is_omitted_and_logged_when_the_monitor_cannot_read(ops_env, caplog):
    """Narrowing the catch back to a few exception types must fail on a deeply nested row."""
    from agentic_fx.loops.improve_loop import ImproveLoop
    conn = ops_env.conn
    _compare(conn, 1, "c" * 64, pf=1.2, avg_r=0.2)
    deep = "[" * 100000 + "]" * 100000
    conn.execute("UPDATE backtest_runs SET metrics_json=? WHERE variant='candidate'", (deep,))
    with caplog.at_level("WARNING"):
        assert ImproveLoop._baseline_monitor_report_section(conn) == ""
    assert "baseline monitor section omitted" in caplog.text
    conn.execute("UPDATE backtest_runs SET metrics_json='{}'")
    assert "## Baseline monitoring" in ImproveLoop._baseline_monitor_report_section(conn)


def test_monitor_monotone_run_restarts_from_the_reversing_step(ops_env):
    conn = ops_env.conn
    for mission, (pf, avg_r) in enumerate([(1.1, 0.1), (1.2, 0.2), (1.3, 0.3), (1.2, 0.2),
                                           (1.1, 0.1), (1.1, 0.1)], start=1):
        _compare(conn, mission, f"{mission:x}" * 64, pf=pf, avg_r=avg_r)
    (row,) = monitor_summary(conn)
    assert [h["monotone_run"] for h in row["by_candidate_hash"]] == [1, 2, 3, 2, 3, 1]


def test_monitor_keeps_runs_apart_per_deployed_version(ops_env):
    conn = ops_env.conn
    _compare(conn, 1, "1" * 64, pf=1.1, avg_r=0.1, base="a" * 64)
    _compare(conn, 2, "2" * 64, pf=1.2, avg_r=0.2, base="b" * 64)
    (row,) = monitor_summary(conn)
    assert [h["monotone_run"] for h in row["by_candidate_hash"]] == [1, 1]


# ---- 通知用 DTO (daemon の GET) と承認詳細の各面 ----

import json  # noqa: E402

import pytest  # noqa: E402

from agentic_fx import improve_notice_codes as codes  # noqa: E402
from agentic_fx.ops import client  # noqa: E402

from ._improve_seed import seed  # noqa: E402


def _metrics(pf, avg_r, trades=40):
    return {"pf": pf, "avg_r": avg_r, "trades": trades, "win_rate": 0.51,
            "max_drawdown": 0.0731, "total_pnl": 123.5, "kill_switch_latches": 0,
            "evaluable": True}


def _comparison(verdict="improved", mode="enforce", reason="holdout_exceeds"):
    in_sample = {"USDJPY": {"candidate": _metrics(1.91, 0.41, 700),
                            "deployed": _metrics(1.71, 0.31, 600), "verdict": verdict}}
    holdout = {"USDJPY": {"candidate": _metrics(1.31, 0.21), "deployed": _metrics(1.17, 0.11),
                          "verdict": verdict}}
    return {"mode": mode, "verdict": verdict, "reason": reason,
            "stages": {"in_sample": in_sample, "holdout": holdout}}


def _submitted(env, baseline):
    payload = {"name": "s"}
    if baseline is not None:
        payload["baseline"] = baseline
    approval = env.raw_approval(payload=payload)
    return seed(env, notice=codes.NOTICE_SUBMITTED, approval_id=approval)


def _run(env, mission_id):
    return env.service().improve_run(Principal.OPERATOR, mission_id)


def test_an_improved_submission_returns_only_the_four_holdout_items_per_version(ops_env):
    """Returning the whole comparison, in_sample or other metrics must fail here."""
    mission = _submitted(ops_env, {"base_content_hash": "b" * 64, "comparison": _comparison()})
    assert _run(ops_env, mission)["comparison"] == {"holdout": {"USDJPY": {
        "candidate": {"pf": 1.31, "avg_r": 0.21, "trades": 40, "evaluable": True},
        "deployed": {"pf": 1.17, "avg_r": 0.11, "trades": 40, "evaluable": True}}}}
    text = json.dumps(_run(ops_env, mission))
    for hidden in ("0.0731", "123.5", "1.91", "0.51"):
        assert hidden not in text


@pytest.mark.parametrize("verdict,mode", [("not_improved", "shadow"), ("unavailable", "enforce"),
                                          ("unavailable", "shadow")])
def test_a_submission_that_did_not_improve_carries_no_numbers(ops_env, verdict, mode):
    """Removing the improved-only gate in the DTO must fail here."""
    mission = _submitted(ops_env, {"base_content_hash": "b" * 64,
                                   "comparison": _comparison(verdict, mode, "x")})
    data = _run(ops_env, mission)
    assert "comparison" not in data
    text = json.dumps(data)
    for hidden in ("1.31", "1.17", "1.91", "0.0731"):
        assert hidden not in text


@pytest.mark.parametrize("baseline", [
    None, {"ref_plugin_ref": "plugins/s", "variant": "baseline"},
    {"base_content_hash": "b" * 64, "comparison": "x"},
    {"base_content_hash": "b" * 64, "comparison": {"verdict": "improved", "stages": []}},
    {"base_content_hash": "b" * 64, "comparison": {"verdict": "improved",
                                                    "stages": {"holdout": {"P": 1}}}}])
def test_a_legacy_or_malformed_payload_gives_no_comparison_and_does_not_fail(ops_env, baseline):
    data = _run(ops_env, _submitted(ops_env, baseline))
    assert "comparison" not in data and data["approval"] is not None


@pytest.mark.parametrize("key,value", [("evaluable", None), ("evaluable", 1),
                                       ("trades", None), ("trades", 4.0), ("trades", True), ("trades", -1),
                                       ("pf", "1.3"), ("avg_r", [1]), ("pf", float("nan"))])
def test_a_comparison_with_a_malformed_metric_is_omitted_and_logged(ops_env, caplog, key, value):
    comparison = _comparison()
    comparison["stages"]["holdout"]["USDJPY"]["candidate"][key] = value
    mission = _submitted(ops_env, {"base_content_hash": "b" * 64, "comparison": comparison})
    with caplog.at_level("WARNING"):
        data = _run(ops_env, mission)
    assert "comparison" not in data
    assert "improve comparison metrics malformed; comparison omitted" in caplog.text
    assert "1.31" not in caplog.text and "1.17" not in caplog.text


def test_a_missing_metric_key_omits_the_comparison(ops_env):
    comparison = _comparison()
    del comparison["stages"]["holdout"]["USDJPY"]["deployed"]["evaluable"]
    mission = _submitted(ops_env, {"base_content_hash": "b" * 64, "comparison": comparison})
    assert "comparison" not in _run(ops_env, mission)


def test_a_comparison_with_null_pf_and_avg_r_is_kept(ops_env):
    comparison = _comparison()
    for side in ("candidate", "deployed"):
        comparison["stages"]["holdout"]["USDJPY"][side].update(pf=None, avg_r=None)
    mission = _submitted(ops_env, {"base_content_hash": "b" * 64, "comparison": comparison})
    assert _run(ops_env, mission)["comparison"]["holdout"]["USDJPY"]["candidate"]["pf"] is None


def test_a_not_improved_rejection_carries_no_comparison(ops_env):
    mission = seed(ops_env, notice=codes.NOTICE_NOT_IMPROVED)
    assert "comparison" not in _run(ops_env, mission)


def _detail(env, baseline, **payload):
    approval = env.raw_approval(payload={"name": "s", **payload,
                                         **({"baseline": baseline} if baseline else {})})
    return env.service().approval_detail(Principal.OPERATOR, approval)


def test_approval_detail_passes_the_comparison_through_for_the_cli(ops_env):
    detail = _detail(ops_env, {"base_content_hash": "b" * 64, "comparison": _comparison()})
    shown = client.format_approval_detail(detail)
    assert "配備中の版 (同条件で再評価)" in shown
    assert "判定=改善" in shown and "base_content_hash=" + "b" * 12 in shown
    assert "in_sample USDJPY 候補" in shown and "holdout USDJPY 配備中の版" in shown
    assert "pf=1.17" in shown


@pytest.mark.parametrize("verdict,mode,reason,label", [
    ("not_improved", "shadow", "x", "未改善 (観測のみ)"),
    ("unavailable", "enforce", "baseline_unhealthy", "比較不能 (baseline_unhealthy)")])
def test_the_cli_verdict_label(ops_env, verdict, mode, reason, label):
    detail = _detail(ops_env, {"base_content_hash": "b" * 64,
                               "comparison": _comparison(verdict, mode, reason)})
    assert "判定=" + label in client.format_approval_detail(detail)


def test_the_cli_shows_a_hash_mismatch_warning_only_when_the_hashes_differ(ops_env):
    deployed = ops_env.plugins_root / "s"
    deployed.mkdir()
    (deployed / "plugin.py").write_text("x = 1\n")
    (deployed / "config.yaml").write_text("kind: strategy\n")
    live = content_hash_of_dir(deployed)
    stale = _detail(ops_env, {"base_content_hash": "b" * 64, "comparison": _comparison()})
    assert "警告: 配備中の版の hash が比較時と異なります" in client.format_approval_detail(stale)
    fresh = _detail(ops_env, {"base_content_hash": live, "comparison": _comparison()})
    assert fresh["baseline_hash_warning"] is None
    assert "警告" not in client.format_approval_detail(fresh)


def test_the_service_warns_about_a_hash_mismatch_only_while_the_approval_is_pending(ops_env):
    deployed = ops_env.plugins_root / "s"
    deployed.mkdir()
    (deployed / "plugin.py").write_text("x = 1\n")
    (deployed / "config.yaml").write_text("kind: strategy\n")
    approval = ops_env.raw_approval(payload={"name": "s", "baseline": {
        "base_content_hash": "b" * 64, "comparison": _comparison()}})
    service = ops_env.service()
    assert service.approval_detail(Principal.OPERATOR, approval)["baseline_hash_warning"]
    for status in ("approved", "rejected", "expired"):
        ops_env.conn.execute("UPDATE approval_requests SET status=? WHERE id=?",
                             (status, approval))
        ops_env.conn.commit()
        detail = service.approval_detail(Principal.OPERATOR, approval)
        assert detail["baseline_hash_warning"] is None
        assert "警告" not in client.format_approval_detail(detail)


@pytest.mark.parametrize("baseline", [None, {"ref_plugin_ref": "plugins/s"},
                                      {"base_content_hash": "b" * 64}])
def test_a_legacy_payload_shows_no_table_on_the_service_and_the_cli(ops_env, baseline):
    detail = _detail(ops_env, baseline)
    assert detail["baseline_hash_warning"] is None
    shown = client.format_approval_detail(detail)
    assert "配備中の版" not in shown and "警告" not in shown


def test_the_cli_formatter_accepts_a_detail_from_an_older_daemon():
    shown = client.format_approval_detail({"id": 1, "kind": "plugin", "status": "pending"})
    assert "配備中の版" not in shown


def test_a_mission_without_a_comparison_serializes_exactly_as_before(ops_env):
    """The key is present only when there is a value; adding it unconditionally must fail."""
    mission = seed(ops_env, notice=codes.NOTICE_NOT_IMPROVED)
    data = _run(ops_env, mission)
    assert json.dumps(data, sort_keys=True) == json.dumps({
        "id": mission, "backend": "local", "model": "qwen", "elapsed_sec": 261,
        "snapshot": {"trigger": "scheduled", "result_code": "gate_failed",
                     "reason_code": "not_improved", "tool_calls": 10,
                     "observation_text": None},
        "report_state": "none", "approval": None, "floor": None,
        "summary": {"version": 1, "state": "empty", "items": {}}}, sort_keys=True)
    improved = _submitted(ops_env, {"base_content_hash": "b" * 64, "comparison": _comparison()})
    assert "comparison" in _run(ops_env, improved)


_EIGHT = ("pf", "trades", "win_rate", "avg_r", "max_drawdown", "total_pnl",
          "kill_switch_latches", "evaluable")


def test_the_dd_column_follows_the_replay_rules_of_the_result():
    from agentic_fx.commands import Commands
    line = Commands._comparison_metrics_line
    old = line("x", _metrics(1.9, 0.4))
    assert "kill_switch_latches=0" in old and "dd_trips" not in old
    new = {k: v for k, v in _metrics(1.9, 0.4).items() if k != "kill_switch_latches"}
    shown = line("x", {**new, "dd_trips": 41, "replay_rules": 2})
    assert "dd_trips=41 replay_rules=2 evaluable=True" in shown
    assert "kill_switch_latches" not in shown


def test_the_cli_table_shows_eight_metrics_and_each_pair_verdict(ops_env):
    shown = client.format_approval_detail(_detail(
        ops_env, {"base_content_hash": "b" * 64, "comparison": _comparison()}))
    for stage in ("in_sample", "holdout"):
        assert f"{stage} USDJPY 判定=improved" in shown
        for side in ("候補", "配備中の版"):
            (line,) = [ln for ln in shown.split("\n")
                       if ln.startswith(f"{stage} USDJPY {side}:")]
            for key in _EIGHT:
                assert f" {key}=" in " " + line.split(": ", 1)[1]
    assert "win_rate=0.51" in shown and "total_pnl=123.5" in shown and "evaluable=True" in shown


def test_monitor_reads_the_metrics_of_every_compared_pair(ops_env):
    conn = ops_env.conn
    for mission, (candidate, eur) in enumerate((("c", 1.3), ("d", 1.2), ("e", 1.1)), start=1):
        _compare(conn, mission, candidate * 64, pf=1.0, avg_r=0.1)
        _compare(conn, mission, candidate * 64, pf=eur, avg_r=eur - 1, pair="EURUSD")

    (row,) = monitor_summary(conn)

    assert row["attempts"] == 3
    assert row["by_candidate_hash"][-1]["pair_runs"] == {"EURUSD": 3, "USDJPY": 1}
