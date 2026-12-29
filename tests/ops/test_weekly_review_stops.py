"""週次の停止の提案: 確定した最新の週の停止候補を、今も同じ版が配備されている戦略にだけ、
利用者の確認を待つ依頼にする。承認は依頼の決定と実際の停止を通す。"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from agentic_fx import weekly_review, weekly_review_stops
from agentic_fx.core import review_weeks
from agentic_fx.core.weekly_review_tick import WeeklyReviewTick
from agentic_fx.core.writer_admission import WriteDeferred
from agentic_fx.plugin import read_model_inputs, switch
from agentic_fx.store import plugin_deploy_ops as deploy_store
from agentic_fx.store import supervise_requests as store
from agentic_fx.store import weekly_review as week_store
from agentic_fx.store.db import connect

from ..plugin.test_deploy_disable import _approve, _link_live, _version_with_kind
from .test_change_requests import SUP, _Env

SERIES = {"n": 40, "avg_r": -0.21}


class _Weekly(_Env):
    def deploy(self, name="alpha", artifact="0" * 64, **kw):
        """配備して、前方成績の世代が読める配備の記録を残す。"""
        version = _version_with_kind(self.root, name, artifact, kind="strategy", **kw)
        content, digest, _approval = _approve(self.conn, name, version, now=self.wall())
        live = self.root / name
        if live.is_symlink():
            live.unlink()
        _link_live(self.root, name, version)
        self.record_switch(name, content, digest)
        return content

    def record_switch(self, name, content, artifact):
        op_id = deploy_store.insert_intent(
            self.conn, op_kind="rollback_symlink", name=name, from_kind="symlink",
            to_kind="symlink", from_target="x", to_target=f".versions/{name}/{artifact}",
            retired_path=None, subject_content_hash="c", subject_artifact_hash="a",
            target_content_hash=content, target_artifact_hash=artifact, approval_id=None,
            revoke=False, revoke_row_id=None, force=False, actor="human_cli", now=self.wall())
        deploy_store.set_phase(self.conn, op_id, "done", now=self.wall())

    def generation(self, name):
        inputs = self.inputs(self.conn)
        from agentic_fx.plugin import read_model
        return next(t.generation for t in read_model.forward_targets(inputs)
                    if t.name == name)

    def inputs(self, conn):
        return read_model_inputs.collect_inputs(self.root, conn, raise_retryable=True)

    def label(self):
        return review_weeks.latest_due_week(self.wall())

    def row_of(self, name, content, *, sign="stop_candidate", reasons=(), generation=None):
        source, op_id = generation or self.generation(name)
        return week_store.StrategyRow(
            name=name, content_hash=content, generation_source=source, generation_op_id=op_id,
            generation_started_at=self.wall() - timedelta(weeks=8), state="ok",
            state_reason="stored-words", first_decided_at=self.wall() - timedelta(days=50), n=40,
            wins=10, losses=30, flats=0, r_profit=5.0, r_loss=13.4, series={"all": SERIES},
            holes={}, decisions={}, concentration={}, short_term={}, approval=None, sign=sign,
            reasons=list(reasons))

    def record(self, *rows, label=None, status="completed"):
        label = label or self.label()
        record = week_store.WeekRecord(
            week=label.isoformat(), window_end=review_weeks.week_close_for_label(label),
            finalized_at=self.wall(), evaluated_at=self.wall(), status=status,
            evaluation="normal", degraded={}, inventory_state="normal", inventory_reason=None,
            stopped=[])
        assert week_store.commit_week(self.conn, record, list(rows), []) == week_store.COMMITTED

    def propose(self, **kw):
        kw.setdefault("read_inputs", self.inputs)
        return weekly_review_stops.propose_stops(
            self.conn, plugins_root=self.root, clock=self.wall, **kw)

    def next_week(self, *rows):
        self.env.wall.advance(days=7)
        self.record(*rows)

    def count(self):
        return self.conn.execute("SELECT COUNT(*) FROM supervise_requests").fetchone()[0]


@pytest.fixture
def env(ops_env):
    made = _Weekly(ops_env)
    made.wall = ops_env.wall
    made.settings = ops_env.settings
    return made


def _candidate(env, name="alpha", **kw):
    content = env.deploy(name)
    env.record(env.row_of(name, content, **kw))
    return content


# ------------------------------------------------------------------ 作る

def test_a_stop_candidate_becomes_a_weekly_request_for_seven_days(env):
    content = _candidate(env)

    (request_id,) = env.propose()

    row = env.row(request_id)
    assert (row["origin"], row["kind"], row["state"]) == ("weekly", "strategy_stop", "waiting")
    assert (row["name"], row["content_hash"], row["week"]) == (
        "alpha", content, env.label().isoformat())
    view = env.view(request_id)
    assert view["target"] == {"name": "alpha", "content_hash": content,
                              "generation": switch.deploy_generation(env.conn, "alpha")}
    assert view["choices"] == ["approve", "reject"]
    from datetime import datetime
    assert (datetime.fromisoformat(row["expires_at"])
            - datetime.fromisoformat(row["created_at"])) == timedelta(days=7)
    # 一意の鍵に使うのは、配備の操作の番号でなく評価した版の世代
    assert json.loads(row["generation"]) == list(env.generation("alpha"))
    assert env.event_states(request_id) == ["waiting"]
    assert env.live()


def test_a_tick_between_the_proposal_and_its_notice_does_not_notify_twice(env, monkeypatch):
    _candidate(env)
    original = weekly_review_stops.EventStore

    def tick_first(*args, **kwargs):
        env.service.emit_pending_notices(improve_enabled=False)
        return original(*args, **kwargs)

    monkeypatch.setattr(weekly_review_stops, "EventStore", tick_first)

    (request_id,) = env.propose()

    assert env.event_states(request_id) == ["waiting"]


def test_a_proposal_whose_event_was_lost_is_announced_by_the_tick(env, monkeypatch):
    def broken(*_args):
        raise RuntimeError("disk")

    _candidate(env)
    with monkeypatch.context() as patch:
        patch.setattr(weekly_review_stops.change_requests, "announce_waiting", broken)
        (request_id,) = env.propose()
    assert env.event_states(request_id) == []
    for _ in range(2):
        env.service.emit_pending_notices(improve_enabled=False)
    assert env.event_states(request_id) == ["waiting"]


def test_the_reason_is_built_from_fixed_words_and_numbers(env):
    _candidate(env, reasons=["no_recent_decisions", "unknown-word"])

    (request_id,) = env.propose()

    assert env.row(request_id)["reason_text"] == (
        f"週次の評価 {env.label().isoformat()} で停止候補になりました。機械採点の平均 R は "
        "-0.21 (採点 40 件) で、停止候補の線 -0.05 を下回っています。"
        " 要確認の理由: 直近 2 週に採否のある signal がない。")


@pytest.mark.parametrize("sign", ["above_floor", "near_zero", "insufficient", "indeterminate"])
def test_other_verdicts_are_not_proposed(env, sign):
    _candidate(env, sign=sign)

    assert env.propose() == []
    assert env.count() == 0


def test_the_same_week_is_proposed_once_however_the_request_ended(env):
    _candidate(env)
    (request_id,) = env.propose()
    assert env.propose() == []

    env.service.request_withdraw(SUP, env.key(), request_id)
    assert env.propose() == []
    # 失敗した停止の操作のように、配備の操作の番号だけが進んでも出し直さない
    env.conn.execute("UPDATE sqlite_sequence SET seq=seq+5 WHERE name='plugin_deploy_ops'")
    op = deploy_store.insert_intent(
        env.conn, op_kind="disable_symlink", name="alpha", from_kind="symlink",
        to_kind="absent", from_target="x", to_target=None, retired_path=None,
        subject_content_hash="c", subject_artifact_hash="a", target_content_hash=None,
        target_artifact_hash=None, approval_id=None, revoke=False, revoke_row_id=None,
        force=False, actor="human_cli", now=env.wall())
    deploy_store.set_phase(env.conn, op, "foreign", now=env.wall())
    assert env.propose() == []
    assert env.count() == 1


def test_a_candidate_of_the_following_week_is_proposed_again_after_expiry(env):
    content = _candidate(env)
    (first,) = env.propose()

    env.next_week(env.row_of("alpha", content))
    (second,) = env.propose()

    assert env.row(first)["state"] == "expired"
    assert env.event_states(first) == ["waiting", "expired"]
    assert second != first and env.row(second)["state"] == "waiting"


def test_a_new_week_waits_while_the_previous_request_is_still_open(env):
    content = _candidate(env)
    (first,) = env.propose()

    def expires(at):
        env.conn.execute("UPDATE supervise_requests SET expires_at=? WHERE id=?",
                         (at.isoformat(), first))
        env.conn.commit()

    env.env.wall.advance(days=7)
    env.record(env.row_of("alpha", content))
    expires(env.wall() + timedelta(minutes=1))

    assert env.propose() == []
    assert env.row(first)["state"] == "waiting"

    expires(env.wall())
    (second,) = env.propose()
    assert env.row(first)["state"] == "expired" and env.row(second)["state"] == "waiting"


def test_a_rejected_version_is_not_proposed_again_for_four_weeks(env):
    content = _candidate(env)
    (first,) = env.propose()
    env.decide(first, "reject")
    decided = env.wall()

    for _ in range(3):
        env.next_week(env.row_of("alpha", content))
        assert env.propose() == []

    env.next_week(env.row_of("alpha", content))
    assert env.wall() - decided == timedelta(weeks=4)
    assert len(env.propose()) == 1


def test_the_four_weeks_do_not_cover_another_version(env):
    _candidate(env)
    (first,) = env.propose()
    env.decide(first, "reject")

    content = env.deploy("alpha", "1" * 64, indicator="x")
    env.next_week(env.row_of("alpha", content))

    assert len(env.propose()) == 1


def test_a_rejected_request_of_the_supervisor_also_holds_the_proposal(env):
    _candidate(env)
    request_id = env.stop()["request"]["id"]
    env.decide(request_id, "reject")

    assert env.propose() == []


def test_a_waiting_request_of_the_supervisor_blocks_the_weekly_one(env):
    _candidate(env)
    env.stop()

    assert env.propose() == []
    assert env.count() == 1


def test_the_supervisor_gets_the_number_of_the_weekly_request(env):
    _candidate(env)
    (weekly,) = env.propose()

    reply = env.stop()

    assert (reply["created"], reply["reason"], reply["request"]["id"]) == (
        False, "already_waiting", weekly)


def test_weekly_requests_are_counted_apart_from_the_five_of_the_supervisor(env):
    content = env.deploy("alpha")
    for index in range(5):
        env.policy(text=f"方針 {index}")
    env.record(env.row_of("alpha", content))

    assert len(env.propose()) == 1
    assert store.waiting_count(env.conn) == 5


# ------------------------------------------------------------------ 週の選び方

def test_only_the_latest_confirmed_week_is_looked_at(env):
    content = env.deploy()
    older = env.label()
    env.record(env.row_of("alpha", content), label=older - timedelta(days=7))
    env.record(env.row_of("alpha", content, sign="above_floor"), label=older)

    assert env.propose() == []


def test_an_old_week_is_not_proposed_while_the_latest_due_one_is_missing(env):
    content = env.deploy()
    env.record(env.row_of("alpha", content), label=env.label() - timedelta(days=7))

    assert env.propose() == []


def test_an_aborted_latest_week_proposes_nothing(env):
    content = env.deploy()
    env.record(env.row_of("alpha", content), label=env.label() - timedelta(days=7))
    week_store.commit_aborted(
        env.conn, env.label().isoformat(),
        window_end=review_weeks.week_close_for_label(env.label()), finalized_at=env.wall(),
        reason=week_store.ABORT_PERIOD_EXCEEDED)

    assert env.propose() == []


@pytest.mark.parametrize("back", [timedelta(minutes=1), timedelta(days=8)])
def test_a_clock_that_went_back_creates_nothing(env, back):
    _candidate(env)
    env.env.wall.advance(seconds=-back.total_seconds())

    assert env.propose() == []
    assert env.count() == 0


def test_a_clock_that_went_back_does_not_duplicate_the_request(env):
    _candidate(env)
    (first,) = env.propose()
    env.env.wall.advance(minutes=-5)
    env.conn.execute("UPDATE supervise_requests SET state='expired'")
    env.conn.commit()

    assert env.propose() == []
    assert env.count() == 1


def test_a_clock_that_went_back_does_not_shorten_the_rejection(env):
    content = env.deploy()
    request_id = env.stop()["request"]["id"]
    env.decide(request_id, "reject")
    env.env.wall.advance(days=-7)
    env.record(env.row_of("alpha", content))

    assert env.propose() == []


# ------------------------------------------------------------------ 版の照合

def test_another_deployed_version_is_not_proposed(env):
    _candidate(env)
    env.deploy("alpha", "1" * 64, indicator="x")

    assert env.propose() == []


def test_the_same_content_deployed_again_is_not_proposed(env):
    content = _candidate(env)
    link = (env.root / "alpha").readlink()
    env.record_switch("alpha", content, link.name)

    assert env.propose() == []


def test_a_strategy_that_is_no_longer_deployed_is_not_proposed(env):
    _candidate(env)
    (env.root / "alpha").unlink()

    assert env.propose() == []


def test_the_row_must_match_the_content_that_is_live(env):
    env.deploy()
    env.record(env.row_of("alpha", "0" * 64))

    assert env.propose() == []


@pytest.mark.parametrize("change", ["generation", "version"])
def test_a_deployment_that_moves_during_the_scan_is_left_to_the_next_run(env, change):
    content = _candidate(env)

    def scan_then_move(conn):
        inputs = env.inputs(conn)
        if change == "generation":
            env.record_switch("alpha", content, (env.root / "alpha").readlink().name)
        else:
            env.deploy("alpha", "1" * 64, indicator="x")
        return inputs

    assert env.propose(read_inputs=scan_then_move) == []
    assert env.count() == 0


def test_a_link_replaced_without_a_record_during_the_scan_is_not_proposed(env):
    _candidate(env)
    other = _version_with_kind(env.root, "alpha", "1" * 64, kind="strategy", indicator="x")

    def scan_then_replace(conn):
        inputs = env.inputs(conn)
        (env.root / "alpha").unlink()
        _link_live(env.root, "alpha", other)
        return inputs

    assert env.propose(read_inputs=scan_then_replace) == []


def test_one_unreadable_strategy_does_not_drop_the_others(env, monkeypatch):
    alpha, beta = env.deploy("alpha"), env.deploy("beta")
    env.record(env.row_of("alpha", alpha), env.row_of("beta", beta))
    original = weekly_review_stops.change_requests.strategy_state

    def state(conn, root, name):
        if name == "alpha":
            raise weekly_review_stops.change_requests.TargetUnreadable()
        return original(conn, root, name)

    monkeypatch.setattr(weekly_review_stops.change_requests, "strategy_state", state)

    (request_id,) = env.propose()
    assert env.row(request_id)["name"] == "beta"


def test_a_request_made_during_the_scan_is_not_duplicated(env):
    _candidate(env)

    def scan_then_request(conn):
        env.stop()
        return env.inputs(conn)

    assert env.propose(read_inputs=scan_then_request) == []
    assert env.count() == 1


def test_nothing_is_scanned_when_there_is_nothing_to_propose(env):
    _candidate(env)
    env.propose()

    def never(conn):
        raise AssertionError("scanned")

    assert env.propose(read_inputs=never) == []


def test_the_rows_of_a_real_evaluation_match_the_live_version(env, monkeypatch):
    env.env.wall.advance(days=-14)
    content = env.deploy()
    env.env.wall.advance(days=14)
    env.conn.execute("UPDATE approval_requests SET "
                     "payload_json=json_set(payload_json, '$.kind', 'strategy')")
    env.conn.commit()
    label = env.label()
    weekly_review.finalize_week(
        env.conn, env.conn, label, review_weeks.week_close_for_label(label), now=env.wall(),
        read_inputs=env.inputs, settings=env.settings)
    (row,) = week_store.strategies_of(env.conn, label.isoformat())
    assert row["content_hash"] == content
    # 標本は無いので判定と数値だけを差し替え、版の欄は評価が書いたまま使う
    verdict = {**row, "sign": "stop_candidate", "n": 40, "series": {"all": SERIES}}
    monkeypatch.setattr(week_store, "strategies_of", lambda conn, label: [verdict])

    assert len(env.propose()) == 1


# ------------------------------------------------------------------ 決定と書込み

def test_approving_a_weekly_request_disables_the_strategy(env):
    _candidate(env)
    (request_id,) = env.propose()

    job = env.decide(request_id)

    assert job["result"] == {"outcome": "disabled", "status": "done"}
    assert not env.live()


def test_nothing_is_written_while_the_writer_is_busy(env):
    _candidate(env)

    def busy():
        raise WriteDeferred()

    with pytest.raises(WriteDeferred):
        env.propose(write_scope=busy)
    assert env.count() == 0
    assert len(env.propose()) == 1


# ------------------------------------------------------------------ 週次の処理から

def _tick(env, propose, **kw):
    def finalize(conn, label, close_at, now):
        env.record(env.row_of("alpha", kw_content[0]), label=label)

    kw_content = [env.deploy()]
    return WeeklyReviewTick(open_conn=lambda: connect(env.env.db_path), finalize=finalize,
                            clock=env.wall, propose=propose, **kw)


def test_a_stop_right_after_the_week_is_confirmed_is_made_up_by_the_next_run(env):
    made = []

    def propose(conn):
        if not made:
            made.append(None)
            raise RuntimeError("cut")
        made.extend(weekly_review_stops.propose_stops(
            conn, plugins_root=env.root, read_inputs=env.inputs, clock=env.wall))

    tick = _tick(env, propose)
    tick.run_once(env.wall())
    assert week_store.week_exists(env.conn, env.label().isoformat()) and env.count() == 0

    tick.run_once(env.wall())

    assert env.count() == 1 and env.row(made[1])["state"] == "waiting"


def test_catching_up_proposes_only_for_the_latest_week(env):
    seen = []
    tick = _tick(env, lambda conn: seen.extend(weekly_review_stops.propose_stops(
        conn, plugins_root=env.root, read_inputs=env.inputs, clock=env.wall)))
    start = env.label() - timedelta(days=7)
    from agentic_fx.store import alert_state
    alert_state.set(env.conn, alert_state.WEEKLY_REVIEW_START_KEY,
                    f'{{"week": "{start.isoformat()}"}}', now=env.wall())

    tick.run_once(env.wall())

    assert len(week_store.recorded_weeks(env.conn)) == 2
    assert [env.row(request_id)["week"] for request_id in seen] == [env.label().isoformat()]


def test_a_failing_proposal_stops_neither_the_confirmation_nor_the_report(env):
    reports = []

    def propose(conn):
        raise RuntimeError("boom")

    tick = _tick(env, propose, report=lambda conn, label: reports.append(label))
    tick.run_once(env.wall())

    assert week_store.week_exists(env.conn, env.label().isoformat())
    assert reports == [env.label().isoformat()]


def test_nothing_is_proposed_when_the_service_is_stopping(env):
    import threading
    stop, seen = threading.Event(), []
    stop.set()

    _tick(env, seen.append, stop_event=stop).run_once(env.wall())

    assert seen == []


def test_old_origin_produces_a_stop_request_with_unscored_reason(env):
    from tests.store.forward_world import Maker

    env.env.wall.advance(days=-130)
    content = env.deploy()
    env.env.wall.advance(days=130)
    env.conn.execute("UPDATE approval_requests SET payload_json=json_set(payload_json, '$.kind', 'strategy')")
    env.conn.commit()
    label = env.label()
    end = review_weeks.week_close_for_label(label)
    maker = Maker(env.conn)
    maker.decide(at=end - timedelta(days=100), plugin='alpha', content_hash=content)
    for i in range(30):
        maker.decide(at=end - timedelta(days=20, minutes=i), plugin='alpha',
                     content_hash=content, result='sl', pnl=-50.0)
    for i in range(8):
        maker.decide(at=end - timedelta(days=1, minutes=i), plugin='alpha',
                     content_hash=content, result='data_insufficient')
    weekly_review.finalize_week(env.conn, env.conn, label, end, now=env.wall(),
                                read_inputs=env.inputs, settings=env.settings)
    (row,) = week_store.strategies_of(env.conn, label.isoformat())
    assert row['sign'] == 'stop_candidate'
    assert 'unscored_share' in row['reasons']
    (request_id,) = env.propose()
    assert '採点できない採否が多い (8/38 件)' in env.row(request_id)['reason_text']
