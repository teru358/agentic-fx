"""重なりの入力 (承認が使った評価の提案・配備の signal) と、提案の掃除。"""
from __future__ import annotations

import json
import zlib
from contextlib import contextmanager
from datetime import timedelta

import pytest

from agentic_fx import overlap_view
from agentic_fx.ops import mcp_server
from agentic_fx.plugin import loader
from agentic_fx.plugin.read_model_inputs import collect_inputs
from agentic_fx.plugin.strategy_adapter import normalize_strategy_payload
from agentic_fx.store import approvals as approvals_store
from agentic_fx.store import backtest_runs, signals, strategy_proposals
from agentic_fx.weekly_review import targets_as_of
from tests.plugin.deploy_world import World, at

HOUR = 3600


class Overlaps(World):
    """提案を持つ評価と承認を作り、配備まで行う。"""

    def evaluate(self, name: str, content: str, proposals, *, record=True) -> dict:
        start, end = at(-600_000), at(0)
        run_id = backtest_runs.save_harness_run(
            self.conn, scope="in_sample", plugin_ref=f"plugins/{name}", content_hash=content,
            kind="strategy", pair="USDJPY", timeframe="1h", source="dukascopy",
            base_interval="1m", period=(start, end), metrics={}, settings_hash="s",
            core_commit="c", initial_balance=1.0, now=end)
        run_ids = {"in_sample": {"USDJPY": run_id}, "holdout": {}}
        if record:
            strategy_proposals.save(self.conn, run_ids["in_sample"],
                                    strategy_proposals.pack(proposals))
        self.conn.commit()
        return run_ids

    def candidate(self, name: str, proposals, **kwargs) -> dict:
        return {"name": name, "kind": "strategy", "content_hash": "c" * 64,
                "run_ids": self.evaluate(name, "c" * 64, proposals, **kwargs)}

    def ship(self, name: str, tag: str, proposals, minute: int, *, previous=None,
             status="approved", run_ids=True, **kwargs):
        version = self.version(name, tag, kind="strategy")
        content = loader.content_hash(version)
        payload = {"name": name, "kind": "strategy", "content_hash": content,
                   "artifact_hash": version.name}
        if run_ids:
            payload["run_ids"] = self.evaluate(name, content, proposals, **kwargs)
        approval_id = approvals_store.create(self.conn, "plugin", payload, at(minute))
        if status != "pending":
            approvals_store.apply_decision(self.conn, approval_id, status,
                                           decided_by="human", now=at(minute))
        if status == "approved":
            self.journal(name, "approve", previous, version, minute, approval_id)
            self.link(name, version)
        return version, payload


def hours(count, *, step=100, side=1, shift=0):
    base = int(at(-500_000).timestamp())
    return tuple(("USDJPY", base + (i * step + shift) * HOUR, side) for i in range(count))


@pytest.fixture
def world(tmp_path):
    return Overlaps(tmp_path)


def lines(world, payload):
    return overlap_view.approval_lines(world.conn, payload, world.root, at(10))


def test_the_approval_compares_the_candidate_with_the_deployed_versions(world):
    world.ship("twin", "a", hours(20), 1)
    world.ship("opposite", "a", hours(20, side=-1), 2)
    world.ship("half", "a", hours(40, step=50), 3)
    world.ship("few", "a", hours(19), 4)
    world.ship("old_style", "a", (), 5, run_ids=False)
    world.ship("candidate", "a", hours(20), 6)
    text = lines(world, world.candidate("candidate", hours(20)))
    assert text[0].startswith("評価の番号: in-sample USDJPY #")
    assert text[1] == overlap_view.HEADER
    assert text[2].startswith("  twin: 候補の 100% (20/20 件)、相手の 100% (20/20 件)")
    assert text[3].startswith("  half: 候補の 100% (20/20 件)、相手の 50% (20/40 件)")
    assert text[4].startswith("  opposite: 候補の 0%")
    assert "幅 前後 4 時間" in text[2] and "期間 " in text[2]
    assert text[5:] == ["  比べる記録が無い戦略: 1"]
    assert not any("candidate" in line for line in text[1:])


def test_missing_and_deleted_records_are_not_called_no_overlap(world):
    world.ship("twin", "a", hours(20), 1, record=False)
    assert lines(world, {"name": "x", "kind": "strategy"})[0] == overlap_view.NO_EVALUATION_LINE
    none = lines(world, world.candidate("x", hours(20), record=False))
    assert none[1] == overlap_view.HEADER + ": この候補の提案の記録なし"
    text = lines(world, world.candidate("x", hours(20)))
    assert text[2:] == ["  比べる記録が無い戦略: 1"]


def test_zero_proposals_is_a_record(world):
    world.ship("twin", "a", hours(20), 1)
    text = lines(world, world.candidate("x", ()))
    assert "候補 0 件、相手 20 件" in text[2]


def test_only_strategies_get_lines_and_failures_stay_inside(world, monkeypatch):
    assert lines(world, {"name": "x", "kind": "indicator"}) == []
    payload = world.candidate("x", hours(20))
    monkeypatch.setattr(overlap_view, "collect_inputs",
                        lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    assert lines(world, payload)[-1] == overlap_view.UNREADABLE_LINE


def test_rollback_uses_the_evaluation_of_the_restored_version(world):
    a, payload_a = world.ship("twin", "a", hours(20), 1)
    b, _ = world.ship("twin", "b", hours(20, side=-1), 2, previous=a)
    op = world.intent("twin", from_ver=b, to_ver=a, minute=3)
    from agentic_fx.store import plugin_deploy_ops
    plugin_deploy_ops.set_phase(world.conn, op, "done", now=at(3))
    world.link("twin", a)
    text = lines(world, world.candidate("x", hours(20)))
    assert "候補の 100%" in text[2]


def _signal(world, name, content, bar_ts, direction, minute):
    payload = normalize_strategy_payload(
        {"action": "open", "direction": direction, "entry_type": "market",
         "stop_loss": 149.0, "take_profit": 151.0, "rationale": "r"}, "USDJPY",
        {"live_source": "mt5", "source": "mt5", "interval": "1h",
         "bar_time": bar_ts.isoformat(), "bars_origin": "mt5:1h"})
    assert signals.add(
        world.conn, plugin=name, content_hash=content, pair="USDJPY", timeframe="1h",
        bar_ts=bar_ts.isoformat(), kind="strategy", payload=payload,
        contract_version="executable_v1", now=at(minute)) is not None


def test_deployed_strategies_are_compared_by_the_signals_of_their_generation(world):
    a, payload_a = world.ship("alpha", "a", (), 1)
    b, payload_b = world.ship("beta", "a", (), 2)
    for i in range(25):
        bar = at(100) + timedelta(hours=10 * i)
        _signal(world, "alpha", payload_a["content_hash"], bar, "long", 101 + i)
        _signal(world, "beta", payload_b["content_hash"], bar + timedelta(hours=1), "long",
                101 + i)
    # 配備より前に保存した signal は数えない
    _signal(world, "alpha", payload_a["content_hash"], at(-5000), "long", -5000)
    end = at(20_000)
    inputs = collect_inputs(world.root, world.conn)
    live = overlap_view.live_overlaps(world.conn, inputs, targets_as_of(inputs, end).targets,
                                      end)
    ((result, first, second),) = live.pairs
    assert (first, second) == ("alpha", "beta") and live.uncomputed == {}
    assert (result.a.count, result.a.hits, result.b.count, result.b.hits) == (25, 25, 25, 25)
    weekly = overlap_view.weekly_lines(live)
    assert weekly[0].startswith("- alpha と beta: alphaの 100% (25/25 件)")
    assert weekly[-1] == overlap_view.UNEXCLUDED_NOTE.strip()
    assert overlap_view.strongest_partner(live, "beta").startswith("最も重なる相手 alpha")
    assert "alpha" in json.loads(overlap_view.weekly_json(world.conn, inputs, end))[0]


def test_weekly_json_never_raises(world):
    assert json.loads(overlap_view.weekly_json(world.conn, object(), at(0))) == [
        "重なりは計算できませんでした"]


# ------------------------------------------------------------ 掃除

def _state(world, payload) -> tuple:
    run_id = payload["run_ids"]["in_sample"]["USDJPY"]
    state = world.conn.execute("SELECT proposals_state FROM backtest_runs WHERE id=?",
                               (run_id,)).fetchone()[0]
    return state, strategy_proposals.load(world.conn, run_id) is not None


def test_cleanup_keeps_what_pending_deployed_and_rollback_versions_refer_to(world):
    a, deployed_before = world.ship("twin", "a", hours(3), 1)
    _b, deployed_now = world.ship("twin", "b", hours(3), 2, previous=a)
    _, pending = world.ship("other", "p", hours(3), 3, status="pending")
    _, rejected = world.ship("third", "r", hours(3), 4, status="rejected")
    gone_version, gone = world.ship("twin", "g", hours(3), 5, status="approved")
    world.link("twin", _b)
    for path in gone_version.iterdir():
        path.unlink()
    gone_version.rmdir()
    assert strategy_proposals.prune(world.conn, world.root) == 2
    for kept in (deployed_before, deployed_now, pending):
        assert _state(world, kept) == ("recorded", True)
    for removed in (rejected, gone):
        assert _state(world, removed) == ("deleted", False)
    assert strategy_proposals.prune(world.conn, world.root) == 0
    assert world.conn.execute("SELECT count(*) FROM backtest_runs").fetchone()[0] == 5
    assert lines(world, rejected)[1] == overlap_view.HEADER + ": この候補の提案は記録を消した"


def test_cleanup_removes_nothing_when_a_payload_is_unreadable(world):
    _, rejected = world.ship("third", "r", hours(3), 4, status="rejected")
    world.conn.execute("INSERT INTO approval_requests (kind, payload_json, status, created_at) "
                       "VALUES ('plugin', '{', 'pending', ?)", (at(5).isoformat(),))
    world.conn.commit()
    assert strategy_proposals.prune(world.conn, world.root) == 0
    assert _state(world, rejected) == ("recorded", True)
    assert strategy_proposals.prune(world.conn, world.root / "missing") == 0


# ------------------------------------------------------------ 移行

def test_old_tables_gain_the_columns(tmp_path):
    from agentic_fx.store import db

    conn = db.connect(tmp_path / "old.db")
    db.init_db(conn)
    conn.execute("DROP TABLE strategy_proposals")
    for table, column in (("backtest_runs", "proposals_state"),
                          ("backtest_runs", "proposals_count"),
                          ("review_weeks", "overlap_json")):
        conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    conn.commit()
    db.init_db(conn)
    names = {row[1] for row in conn.execute("PRAGMA table_info(backtest_runs)")}
    assert {"proposals_state", "proposals_count"} <= names
    assert "overlap_json" in {r[1] for r in conn.execute("PRAGMA table_info(review_weeks)")}
    assert conn.execute("SELECT count(*) FROM strategy_proposals").fetchone()[0] == 0


def test_the_weekly_tick_runs_the_cleanup_and_survives_its_failure(world):
    from agentic_fx.core.weekly_review_tick import WeeklyReviewTick

    seen = []

    def tidy(conn, _scope):
        seen.append(conn)
        raise RuntimeError("boom")

    tick = WeeklyReviewTick(open_conn=lambda: world.conn, finalize=lambda *a: None, tidy=tidy)
    tick._tidy_records(world.conn)
    assert seen == [world.conn]
    # 失敗した掃除は次の実行がやり直す
    tick._tidy_records(world.conn)
    assert len(seen) == 2


def test_the_cleanup_runs_once_after_start_and_again_after_a_week_is_finalized(world):
    from agentic_fx.core.weekly_review_tick import WeeklyReviewTick

    seen = []
    tick = WeeklyReviewTick(open_conn=lambda: world.conn, finalize=lambda *a: None,
                            tidy=lambda conn, _scope: seen.append(conn))
    tick._tidy_records(world.conn)
    tick._tidy_records(world.conn)
    assert len(seen) == 1
    moment = at(0)
    tick._attempt(world.conn, moment.date(), moment, moment)
    tick._tidy_records(world.conn)
    assert len(seen) == 2


def test_the_cleanup_stays_due_when_the_attempt_record_is_deferred_after_a_finalized_week(world):
    from agentic_fx.core.weekly_review_tick import WeeklyReviewTick
    from agentic_fx.core.writer_admission import WriteDeferred

    seen = []
    tick = WeeklyReviewTick(open_conn=lambda: world.conn, finalize=lambda *a: None,
                            tidy=lambda conn, _scope: seen.append(conn))
    tick._tidy_records(world.conn)
    moment = at(0)

    def deferred(*_args):
        raise WriteDeferred()

    tick._update = deferred
    with pytest.raises(WriteDeferred):
        tick._attempt(world.conn, moment.date(), moment, moment)
    tick._tidy_records(world.conn)
    assert len(seen) == 2


def test_the_agent_view_of_runs_has_no_proposal_columns(world):
    world.evaluate("x", "c" * 64, hours(1))
    (row,) = backtest_runs.in_sample_view(world.conn)
    assert not any(key.startswith("proposals") for key in row)


def test_a_reevaluation_approval_gives_a_deployed_version_its_record(world):
    """再評価は配備を切り替えないので、同じ版の後の承認の評価を読む。"""
    _version, old = world.ship("twin", "a", (), 1, run_ids=False)
    assert lines(world, world.candidate("x", hours(20)))[2:] == ["  比べる記録が無い戦略: 1"]
    payload = {**old, "run_ids": world.evaluate("twin", old["content_hash"], hours(20))}
    approval_id = approvals_store.create(world.conn, "plugin", payload, at(5))
    approvals_store.apply_decision(world.conn, approval_id, "approved",
                                   decided_by="human", now=at(5))
    text = lines(world, world.candidate("x", hours(20)))
    assert text[2].startswith("  twin: 候補の 100%")
    assert text[2].endswith(f"相手の承認 #{approval_id}")


def test_a_redacted_live_partner_keeps_its_approval_number_on_supervise(world):
    """監理の面で相手の名前が伏せ字になっても、承認の番号で引ける。"""
    name = "ema_rsi_pullback_london_breakout_v2_usdjpy_h1"
    _v, long_payload = world.ship(name, "a", (), 1)
    _w, other = world.ship("beta", "a", (), 2)
    for i in range(3):
        bar = at(100) + timedelta(hours=10 * i)
        _signal(world, name, long_payload["content_hash"], bar, "long", 101 + i)
        _signal(world, "beta", other["content_hash"], bar, "long", 101 + i)
    inputs = collect_inputs(world.root, world.conn)
    end = at(10_000)
    live = overlap_view.live_overlaps(
        world.conn, inputs, targets_as_of(inputs, end).targets, end)
    line = overlap_view.strongest_partner(live, "beta")
    number = approvals_store.latest_approved_for_identity(
        world.conn, name, long_payload["content_hash"])["id"]
    shown = mcp_server.clean({"strategies": [{"name": "beta", "overlap": line}]})
    text = shown["strategies"][0]["overlap"]
    assert f"相手の承認 #{number}" in text and "相手 3 件" in text


def _live(world, end=None):
    inputs = collect_inputs(world.root, world.conn)
    end = end or at(10_000)
    return overlap_view.live_overlaps(
        world.conn, inputs, targets_as_of(inputs, end).targets, end)


def _pair_with_signals(world, count=3):
    payloads = {}
    for minute, name in ((1, "alpha"), (2, "beta")):
        _v, payloads[name] = world.ship(name, "a", (), minute)
    for i in range(count):
        bar = at(100) + timedelta(hours=10 * i)
        for name, payload in payloads.items():
            _signal(world, name, payload["content_hash"], bar, "long", 101 + i)
    return payloads


def test_signals_outside_the_window_are_not_read(world, monkeypatch):
    payloads = _pair_with_signals(world)
    end = at(100) + timedelta(weeks=30)
    for i in range(3):
        _signal(world, "alpha", payloads["alpha"]["content_hash"],
                end - timedelta(days=1, hours=i), "long", 200 + i)
    monkeypatch.setattr(overlap_view, "MAX_SIGNAL_ROWS", 3)
    live = _live(world, end)
    assert live.uncomputed == {}
    result, _a, _b = live.best["alpha"]
    assert (result.a.count, result.b.count) == (3, 0)


def test_too_many_signals_are_not_counted_as_none(world, monkeypatch):
    _pair_with_signals(world)
    monkeypatch.setattr(overlap_view, "MAX_SIGNAL_ROWS", 2)
    live = _live(world)
    assert set(live.uncomputed) == {"alpha", "beta"} and not live.pairs
    assert overlap_view.strongest_partner(live, "alpha") == (
        "戦略の重なり: 計算できません (件数が多い)")
    assert "件数が多く計算できない戦略: 2" in overlap_view.weekly_lines(live)


@pytest.mark.parametrize("column,value", [
    ("payload_json", "{"), ("payload_json", '{"direction": "up"}'), ("bar_ts", "yesterday"),
    # 形を直せず取り下げた古い行 (`normalization_failed`) も、向きが読めなければ同じ
    ("payload_json", '{"action": "open"}')])
def test_an_unreadable_signal_row_drops_the_rate_of_its_strategy(world, column, value):
    _pair_with_signals(world)
    world.conn.execute(
        f"UPDATE signals SET {column}=? WHERE id=(SELECT min(id) FROM signals "
        "WHERE plugin='alpha')", (value,))
    world.conn.commit()
    live = _live(world)
    assert set(live.uncomputed) == {"alpha"} and not live.pairs
    assert overlap_view.strongest_partner(live, "alpha") == (
        "戦略の重なり: この戦略の signal は読めません")
    assert overlap_view.strongest_partner(live, "beta") == (
        "戦略の重なり: 比べる相手なし、比べられない相手 1")
    assert "読めない戦略: 1" in overlap_view.weekly_lines(live)


@pytest.mark.parametrize("blob", [b"broken", zlib.compress(b"[[1,1]]")[:-3],
                                  zlib.compress(b"[[1,7]]"), zlib.compress(b"[]")])
def test_a_broken_record_is_unreadable_and_not_missing(world, blob):
    _v, partner = world.ship("twin", "a", hours(20), 1)
    payload = world.candidate("x", hours(20))

    def spoil(run_ids):
        world.conn.execute("UPDATE strategy_proposals SET proposals=? WHERE run_id=?",
                           (blob, run_ids["in_sample"]["USDJPY"]))

    spoil(partner["run_ids"])
    assert lines(world, payload)[2:] == ["  読めない戦略: 1"]
    spoil(payload["run_ids"])
    assert lines(world, payload)[1:] == [overlap_view.HEADER + ": この候補の提案は読めません"]


def test_an_oversized_record_is_not_expanded(world, monkeypatch):
    world.ship("twin", "a", hours(200), 1)
    payload = world.candidate("x", hours(20))
    monkeypatch.setattr(overlap_view, "MAX_PROPOSAL_BYTES", 1000)
    assert lines(world, payload)[2:] == ["  件数が多く計算できない戦略: 1"]
    monkeypatch.setattr(overlap_view, "MAX_PROPOSAL_BYTES", 100)
    assert lines(world, payload)[1:] == [
        overlap_view.HEADER + ": この候補の提案は計算できません (件数が多い)"]


def test_cleanup_without_candidates_opens_no_write_transaction(world):
    world.ship("twin", "a", hours(20), 1)
    statements = []
    world.conn.set_trace_callback(statements.append)
    assert strategy_proposals.prune(world.conn, world.root) == 0
    world.conn.set_trace_callback(None)
    assert not [s for s in statements if s.startswith("BEGIN")]


def test_cleanup_keeps_a_record_referred_to_after_the_candidates_were_chosen(
        world, monkeypatch):
    run_ids = [world.evaluate("x", "c" * 64, hours(2)) for _ in range(3)]
    real = strategy_proposals._referenced

    def then_an_approval_arrives(conn, root):
        keep = real(conn, root)
        approvals_store.create(conn, "plugin", {
            "name": "x", "kind": "strategy", "content_hash": "c" * 64,
            "run_ids": run_ids[1]}, at(5))
        conn.commit()
        return keep

    monkeypatch.setattr(strategy_proposals, "_referenced", then_an_approval_arrives)
    monkeypatch.setattr(strategy_proposals, "PRUNE_BATCH", 2)
    scopes = []

    @contextmanager
    def scope():
        scopes.append(1)
        yield

    assert strategy_proposals.prune(world.conn, world.root, scope) == 2
    assert len(scopes) == 2
    left = [r[0] for r in world.conn.execute("SELECT run_id FROM strategy_proposals")]
    assert left == [run_ids[1]["in_sample"]["USDJPY"]]
