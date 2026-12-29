"""signal の計算と配備の切替の照合を、実際の配備の操作 (rollback) で確かめる。"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from agentic_fx import weekly_review
from agentic_fx.backtest.metrics import REPLAY_RULES
from agentic_fx.plugin import deploy_rollback, loader, read_model_inputs
from agentic_fx.plugin import signal_producer as sp
from agentic_fx.plugin.loader import PluginMeta
from agentic_fx.plugin.read_model import ReadInputs
from agentic_fx.plugin.resolve import ResolvedIndicatorSet
from agentic_fx.store import approvals as approvals_store
from tests.history_support import ready_evidence
from tests.plugin._conc_support import Activity, Sandbox, lock_is_free
from tests.plugin.conftest import SETTINGS
from tests.plugin.deploy_world import World, at
from tests.plugin.test_signal_producer import SOURCE, _open_result, _seed_flat

HOUR = datetime(2026, 10, 16, 12, 0, tzinfo=timezone.utc)
TICK = HOUR + timedelta(hours=1, seconds=31)
NEXT = TICK + timedelta(minutes=1)


class _World(World):
    """戦略 sma の a → b を配備した状態。どちらも戻り先にできる。"""

    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.a, self.b = (self.version("sma", tag, kind="strategy") for tag in ("a", "b"))
        first = self._approved(self.a, 1)
        self.journal("sma", "approve", None, self.a, 1, first)
        second = self._approved(self.b, 2)
        self.journal("sma", "approve", self.a, self.b, 2, second)
        self.link("sma", self.b)
        _seed_flat(self.conn, HOUR - timedelta(hours=3), 8 * 60 + 1)
        self.activity = Activity()
        self.producer = sp.SignalProducer()

    def _approved(self, version, minute):
        payload = {"name": "sma", "kind": "strategy",
                   "content_hash": loader.content_hash(version),
                   "artifact_hash": version.name, "history_guard": ready_evidence()}
        aid = approvals_store.create(self.conn, "plugin", payload, at(minute))
        approvals_store.apply_decision(self.conn, aid, "approved", decided_by="human",
                                       now=at(minute))
        return aid

    def rollback(self, version, now):
        deploy_rollback.rollback_plugin(
            self.conn, self.root, "sma", to=version.name, revoke=False, force=False,
            now=now, settings=SETTINGS)
        assert (self.root / "sma").readlink().name == version.name

    def meta(self, version):
        return PluginMeta(
            name="sma", kind="strategy", path=version, params={}, timeframe="1h",
            pairs=("USDJPY",), max_bars=2, content_hash=loader.content_hash(version),
            artifact_hash=version.name)

    def evaluate(self, now, sandbox, version=None):
        meta = self.meta(version or self.b)
        resolved = {(meta.name, meta.content_hash): ResolvedIndicatorSet(
            inventory_root=self.root, items=(), all_pinned=False)}
        return self.producer.evaluate_due_plugins(
            self.conn, plugins=[meta], now=now, source=SOURCE, sandbox_run=sandbox,
            settings=SETTINGS, resolved_by_identity=resolved, activity=self.activity,
            plugins_root=self.root)

    def status(self, version=None):
        meta = self.meta(version or self.b)
        return self.producer.evaluation_status("sma", meta.content_hash, "USDJPY")

    def count(self):
        return self.conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0]

    def generation(self):
        """(操作の識別子, 復元した世代の始まり)。どちらも決まっていること。"""
        marker = sp._operation_marker(self.conn, "sma")
        restored = sp._restored_generation(self.conn, "sma")
        assert marker is not sp._UNKNOWN_GENERATION and restored is not None
        assert restored[1] is not None
        return marker, restored[1]


@pytest.fixture
def world(tmp_path):
    return _World(tmp_path)


def _skip_event(reason):
    return ("plugin_skipped_generation", f"name=sma reason={reason}")


def test_round_trip_during_the_computation_saves_nothing(world):
    before = world.generation()

    def switch_away_and_back():
        world.rollback(world.a, TICK)
        world.rollback(world.b, TICK)

    assert world.evaluate(TICK, Sandbox(_open_result(), on_call=switch_away_and_back)) == 0
    assert world.count() == 0
    assert world.generation()[0] != before[0]
    assert world.status().reason == "deployment_changed"
    assert world.activity.events == [_skip_event("deployment_changed")]
    # 次の tick で同じ足を計算し、新しい世代の signal になる
    assert world.evaluate(NEXT, Sandbox(_open_result())) == 1
    assert world.status().reason is None


def test_switch_between_the_tick_and_the_computation_waits_for_the_next_tick(world):
    world.generation()
    world.rollback(world.a, TICK + timedelta(seconds=1))
    world.rollback(world.b, TICK + timedelta(seconds=2))
    sandbox = Sandbox(_open_result())

    assert world.evaluate(TICK, sandbox) == 0
    assert sandbox.calls == []
    assert world.status().reason == "tick_before_deployment"
    assert world.activity.events == [_skip_event("tick_before_deployment")]

    assert world.evaluate(NEXT, sandbox) == 1
    created = world.conn.execute("SELECT created_at FROM signals").fetchone()[0]
    assert datetime.fromisoformat(created) >= world.generation()[1]


def test_rolled_back_version_is_saved_in_its_own_generation(world):
    world.rollback(world.a, TICK - timedelta(seconds=1))
    assert TICK - timedelta(seconds=2) < world.generation()[1] < TICK
    assert world.evaluate(TICK, Sandbox(_open_result()), version=world.a) == 1


def _break_journal_time(world):
    world.conn.execute("UPDATE plugin_switch_journal SET updated_at='broken'")
    world.conn.commit()


def test_unknown_generation_at_the_start_does_not_stop_signals(world):
    _break_journal_time(world)
    assert world.evaluate(TICK, Sandbox(_open_result())) == 1
    assert world.activity.events == []


def test_generation_unreadable_only_at_save_does_not_stop_signals(world):
    world.generation()
    sandbox = Sandbox(_open_result(), on_call=lambda: _break_journal_time(world))
    assert world.evaluate(TICK, sandbox) == 1
    assert world.activity.events == []


def test_busy_database_while_reading_the_generation_does_not_stop_signals(
        world, monkeypatch):
    def busy(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(read_model_inputs, "read_db_inputs", busy)
    assert world.evaluate(TICK, Sandbox(_open_result())) == 1
    assert world.activity.events == []


def test_rows_filtered_by_name_give_the_same_target_as_all_rows(world):
    world.deploy("other", world.version("other", "o"), None, 3)
    broken = world.version("sm", "x", kind="strategy")
    world.deploy("sm", broken, None, 4)
    world.rollback(world.a, at(5))
    world.conn.execute(
        "UPDATE plugin_switch_journal SET updated_at='broken' WHERE name='sm'")
    world.conn.commit()

    def target(name, *, only=None):
        inputs = ReadInputs(**read_model_inputs.read_db_inputs(world.conn, name=only))
        found = weekly_review.targets_as_of(inputs, at(600))
        return ([t for t in found.targets if t.name == name],
                [s for s in found.stopped if s["name"] == name])

    for name in ("sma", "sm", "other"):
        assert target(name, only=name) == target(name)


def test_real_approval_and_rollback_during_the_computation_save_nothing(world, monkeypatch):
    from agentic_fx.plugin import switch

    def passing(plugin_dir, *, settings):
        from agentic_fx.plugin.gate_pytest import GateResult
        return GateResult(passed=True, returncode=0, stdout_tail="", duration_sec=0.1)

    monkeypatch.setattr("agentic_fx.plugin.switch.run_gate_pytest", passing)
    staged = world.root / "_staging" / "9" / "sma"
    staged.mkdir(parents=True)
    for name in ("plugin.py", "config.yaml", "test_plugin.py"):
        (staged / name).write_bytes((world.b / name).read_bytes())
    (staged / "plugin.py").write_text(
        (world.b / "plugin.py").read_text().replace("# b", "# c"))
    digest = loader.artifact_hash_bytes(*(
        (staged / name).read_bytes()
        for name in ("plugin.py", "config.yaml", "test_plugin.py")))
    payload = {"name": "sma", "kind": "strategy", "candidate_origin": "staging",
               "candidate_path": "plugins/_staging/9/sma",
               "content_hash": loader.content_hash(staged), "artifact_hash": digest,
               "history_guard": ready_evidence(), "replay_rules": REPLAY_RULES,
               "history_epoch": switch.history_epoch(world.conn)}
    third = approvals_store.create(world.conn, "plugin", payload, at(30))
    before = world.generation()

    def approve_then_roll_back():
        outcome = switch.approve_candidate(
            world.conn, third, decided_by="human", now=TICK,
            plugins_root=world.root, settings=SETTINGS)
        assert outcome.outcome == "deployed", outcome
        world.rollback(world.b, TICK)

    assert world.evaluate(TICK, Sandbox(_open_result(), on_call=approve_then_roll_back)) == 0
    assert world.count() == 0
    assert world.generation()[0] != before[0]
    assert world.status().reason == "deployment_changed"


def _with_clock(world, now):
    world.producer = sp.SignalProducer(clock=lambda: now)


def test_clock_set_back_after_a_deployment_does_not_hold_signals(world):
    """世代の始まりが今の時計より先なら、世代不明として版の照合だけで保存する。"""
    world.rollback(world.a, TICK + timedelta(hours=2))
    _with_clock(world, TICK)
    assert world.evaluate(TICK, Sandbox(_open_result()), version=world.a) == 1
    assert world.activity.events == []


def test_records_that_contradict_the_live_version_are_unknown(world):
    """記録は b、実際の配備は a。復元した版が実際の版と違うので、時刻で見送らない。"""
    world.conn.execute("UPDATE plugin_switch_journal SET updated_at=? WHERE new_target LIKE ?",
                       ((TICK + timedelta(minutes=30)).isoformat(), f"%{world.b.name}"))
    world.conn.commit()
    world.link("sma", world.a)
    _with_clock(world, TICK + timedelta(days=1))
    assert world.evaluate(TICK, Sandbox(_open_result()), version=world.a) == 1
    assert world.activity.events == []


def test_one_deployment_delays_a_bar_only_for_ticks_before_it(world):
    world.rollback(world.a, TICK + timedelta(seconds=1))
    _with_clock(world, TICK + timedelta(seconds=2))
    sandbox = Sandbox(_open_result())
    assert world.evaluate(TICK, sandbox, version=world.a) == 0
    assert world.evaluate(TICK + timedelta(seconds=2), sandbox, version=world.a) == 1


def test_history_is_restored_only_outside_the_name_lock(world, monkeypatch):
    real = read_model_inputs.read_db_inputs
    free = []

    def probe(*args, **kwargs):
        free.append(lock_is_free(world.root, "sma"))
        return real(*args, **kwargs)

    monkeypatch.setattr(read_model_inputs, "read_db_inputs", probe)
    assert world.evaluate(TICK, Sandbox(_open_result())) == 1
    assert free == [True]


def test_marker_unreadable_only_at_save_does_not_stop_signals(world, monkeypatch):
    real = sp._operation_marker
    calls = []

    def second_fails(conn, name):
        calls.append(name)
        return real(conn, name) if len(calls) == 1 else sp._UNKNOWN_GENERATION

    monkeypatch.setattr(sp, "_operation_marker", second_fails)
    assert world.evaluate(TICK, Sandbox(_open_result())) == 1
    assert calls == ["sma", "sma"]


def test_the_marker_is_read_through_indexes(world):
    plan = [row["detail"] for row in world.conn.execute(
        "EXPLAIN QUERY PLAN " + sp._OPERATION_MARKER_SQL, ("sma", "sma", "sma"))]
    reads = [line for line in plan if "plugin_" in line]
    assert len(reads) == 3, plan
    assert "USING INDEX ix_plugin_switch_journal_name (name=?)" in reads[0]
    for line in reads[1:]:
        assert "INDEX ix_plugin_deploy_ops_name (name=?)" in line


def test_marker_indexes_are_added_to_an_old_database(world):
    from agentic_fx.store.db import init_db

    names = ("ix_plugin_switch_journal_name", "ix_plugin_deploy_ops_name")

    def present():
        return {row[0] for row in world.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name IN (?,?)", names)}

    for name in names:
        world.conn.execute(f"DROP INDEX {name}")
    world.conn.commit()
    assert present() == set()
    init_db(world.conn)
    init_db(world.conn)
    assert present() == set(names)


def test_an_older_operation_finishing_later_changes_the_marker(world):
    """検査に失敗して残った古い op は、後の番号の op の後でも完了しうる。"""
    old = world.intent("sma", phase="needs_retry", fail_reason="verify_failed",
                       from_ver=world.b, to_ver=world.a)
    world.rollback(world.a, TICK)
    before = sp._operation_marker(world.conn, "sma")
    world.conn.execute("UPDATE plugin_deploy_ops SET phase='done', fail_reason=NULL "
                       "WHERE op_id=?", (old,))
    world.conn.commit()
    assert sp._operation_marker(world.conn, "sma") != before


def test_a_failing_clock_does_not_stop_signals(world):
    def broken():
        raise RuntimeError("clock")

    world.producer = sp.SignalProducer(clock=broken)
    assert world.evaluate(TICK, Sandbox(_open_result())) == 1
