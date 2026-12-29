"""反映の進行役: 各段で落とす・file を変える・停止を重ねる。

DB・設定 file・交換は本物で、受付・モデルの確認・systemd・再起動だけを差し替える。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentic_fx.config import load_settings_text
from agentic_fx.core import unit_admission as ua
from agentic_fx.ops import settings_apply as A
from agentic_fx.ops import settings_requests as R
from agentic_fx.setup import last_good as L
from agentic_fx.setup import settings_exchange as X
from agentic_fx.setup.running_settings import RunningSettings
from agentic_fx.store import db
from agentic_fx.store import supervise_requests as store

TEXT = (Path(__file__).parents[1] / "fixtures/settings_examples/v10.yaml").read_text()
NOW = datetime(2026, 12, 27, 3, 0, tzinfo=timezone.utc)
HUMAN = "# 人の編集\n" + TEXT
KEPT = "settings.yaml.apply-1"


class Intake:
    def __init__(self, idle_after=0):
        self.owner, self.log, self.idle_after = None, [], idle_after

    def close_intake(self, owner):
        self.owner = owner
        self.log.append("close")
        return True

    def open_intake(self, owner):
        if self.owner != owner:
            return False
        self.owner = None
        self.log.append("open")
        return True

    def intake_idle(self):
        self.idle_after -= 1
        return self.idle_after < 0

    def try_close_intake(self, owner):
        return self.intake_idle() and self.close_intake(owner)

    def intake_view(self):
        return False, False


class Stop(threading.Event):
    """待ちを実時間でなく、時計を進めることで表す。"""
    def __init__(self):
        super().__init__()
        self.now, self.on_wait = 0.0, lambda: None

    def wait(self, timeout=None):
        self.now += timeout
        self.on_wait()
        return self.is_set()


class Rig:
    def __init__(self, tmp_path, *, mode="changes", roles=("improve", "trade")):
        self.root = tmp_path
        (tmp_path / "config").mkdir()
        self.path = R.settings_path(tmp_path)
        self.path.write_text(TEXT)
        self.candidate = TEXT.replace("consecutive_gate_reject: 10", "consecutive_gate_reject: 9")
        assert self.candidate != TEXT
        if mode == "file":
            self.path.write_text(self.candidate)
        self.conn = self.connect()
        db.init_db(self.conn)
        running = RunningSettings(TEXT, load_settings_text(TEXT))
        base = self.path.read_bytes()
        snapshot = {"candidate_sha256": X.digest(self.candidate), "base_sha256": X.digest(base),
                    "running_sha256": running.sha256, "pairs": list(running.settings.pairs),
                    "changes": [], "warnings": [], "schedule": None,
                    "models": [{"role": role} for role in roles]}
        with store.transaction(self.conn):
            self.id = store.create(
                self.conn, kind=store.KIND_SETTINGS_APPLY, target_key="settings_apply",
                target={"mode": mode, "paths": []}, snapshot=snapshot, body=self.candidate,
                reason_text="r", now=NOW)
            store.set_state(self.conn, self.id, store.RUNNING, NOW)
            store.set_stage(self.conn, self.id, store.STAGE_DRAINING, after=None)
        self.stop, self.improve, self.trade = Stop(), Intake(), Intake()
        self.restarts, self.trials, self.activity = [], [], []
        self.hooks = {}
        self.refusal = None
        self.apply = self.build(running)

    def connect(self):
        return db.connect(self.root / "a.db")

    def hook(self, name, default):
        self.hooks.get(name, lambda: None)()
        return default

    def swap_in(self, *args, **kwargs):
        self.hook("before_swap", None)
        swap = X.swap_in(*args, **kwargs)
        self.hook("after_swap", None)
        return swap

    def trial(self, role):
        def run(settings, stop):
            assert settings.alert.consecutive_gate_reject == 9
            self.trials.append((role, self.improve.owner is not None,
                                self.trade.owner is not None))
            result = self.hook(f"try_{role}", True)
            return self.hooks.get(f"{role}_works", lambda: result)()
        return run

    def build(self, running, **over):
        parts = dict(
            try_improve_model=self.trial("improve"), try_trade_model=self.trial("trade"),
            request_restart=lambda: self.restarts.append(1), improve_wait_sec=100,
            trade_wait_sec=50, answer_sec=0, swap_in=self.swap_in, monotonic=lambda: self.stop.now,
            probes=R.Probes(check_restart=lambda: self.hook(
                "check_unit", ua.RestartCheck(self.refusal, True))))
        parts.update(over)
        return A.SettingsApply(
            self.root, running, improve=self.improve, trade=self.trade,
            connect=lambda: self.hook("connect", None) or self.connect(), clock=lambda: NOW,
            stop_event=self.stop, parts=A.Parts(**parts),
            activity=SimpleNamespace(
                write=lambda category, event, text: self.activity.append((event, text))))

    def run(self):
        self.apply.run(self.id)
        return self.row

    @property
    def row(self):
        row = store.get(self.conn, self.id)
        return row["state"], row["stage"], row["outcome"]

    @property
    def detail(self):
        return json.loads(store.get(self.conn, self.id)["detail_json"] or "{}")

    def files(self):
        return {p.name: p.read_text() for p in self.path.parent.iterdir()}

    def order(self, status="open", pair="USDJPY"):
        self.conn.execute(
            "INSERT INTO orders (pair,direction,entry_type,horizon,status,created_at,updated_at) "
            "VALUES (?,'long','market','day',?,?,?)", (pair, status, "t", "t"))
        self.conn.commit()

    def assert_reopened(self):
        assert self.improve.owner is None and self.trade.owner is None
        assert self.restarts == []

    def next_start(self, text=None):
        """次の process: 今の file を読み、残った行を決める。"""
        text = self.path.read_text() if text is None else text
        self.apply = self.build(RunningSettings(text, load_settings_text(text)))
        self.apply.flush(self.conn)
        return self.row


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def save(rig, text=HUMAN):
    def run():
        temporary = rig.root / "editor.tmp"
        temporary.write_text(text)
        os.replace(temporary, rig.path)
    return run


def test_the_whole_way_hands_off_and_keeps_intakes_closed(rig):
    rig.improve.idle_after = rig.trade.idle_after = 3
    assert rig.run() == ("running", "handed_off", None)
    assert rig.trials == [("improve", True, False), ("trade", True, True)]
    assert rig.files() == {"settings.yaml": rig.candidate, KEPT: TEXT}
    assert rig.restarts == [1]
    assert rig.improve.owner and rig.trade.owner


def test_only_changed_roles_are_tried_and_file_mode_does_not_swap(tmp_path):
    rig = Rig(tmp_path, mode="file", roles=())
    rig.hooks["before_swap"] = lambda: pytest.fail("交換した")
    assert rig.run() == ("running", "handed_off", None)
    assert rig.trials == [] and rig.files() == {"settings.yaml": rig.candidate}
    assert rig.restarts == [1]


def test_a_linked_file_edited_by_hand_is_applied_and_stays_linked(tmp_path):
    rig = Rig(tmp_path, mode="file")
    rig.path.rename(rig.root / "real.yaml")
    rig.path.symlink_to(rig.root / "real.yaml")
    assert rig.run() == ("running", "handed_off", None)
    assert rig.path.is_symlink() and rig.restarts == [1]
    rig.next_start()
    rig.apply.note_cycle(ok=True, marked=True)
    rig.apply.flush(rig.conn)
    assert rig.row == ("done", "handed_off", "applied_protected")


def boom():
    raise RuntimeError("secret value")


FAILURES = {
    "improve never idle": (dict(improve=10**6), {}, "failed", "improve_wait_timeout"),
    "trade never idle": (dict(trade=10**6), {}, "failed", "trade_wait_timeout"),
    "improve model": ({}, {"improve_works": lambda: False}, "failed", "model_check_failed"),
    "trade model": ({}, {"trade_works": lambda: False}, "failed", "model_check_failed"),
    "unit changed": (dict(refusal=ua.UNIT_NOT_RESTARTING), {}, "failed", "unit_not_restarting"),
    "unit lost": (dict(refusal=ua.NOT_UNDER_SYSTEMD), {}, "failed", "unit_not_restarting"),
    "improve trial raises": ({}, {"try_improve": boom}, "failed", "internal_error"),
    "trade trial raises": ({}, {"try_trade": boom}, "failed", "internal_error"),
    "unit check raises": ({}, {"check_unit": boom}, "failed", "internal_error"),
    "swap raises": ({}, {"before_swap": boom}, "failed", "internal_error"),
}


@pytest.mark.parametrize("name", FAILURES)
def test_failure_before_handoff_reopens_and_changes_nothing(rig, name, caplog):
    given, hooks, state, outcome = FAILURES[name]
    rig.improve.idle_after = given.get("improve", 0)
    rig.trade.idle_after = given.get("trade", 0)
    rig.refusal = given.get("refusal")
    rig.hooks = hooks
    assert rig.run() == (state, "draining", outcome)
    rig.assert_reopened()
    assert rig.files() == {"settings.yaml": TEXT}
    assert "secret value" not in caplog.text


def test_waits_are_bounded_by_their_own_limits(rig):
    rig.improve.idle_after = 10**6
    rig.run()
    assert rig.stop.now == 100
    rig.assert_reopened()


@pytest.mark.parametrize("moment", ["try_improve", "try_trade", "check_unit", "before_swap"])
def test_file_saved_while_waiting_is_kept_and_invalidates(rig, moment):
    rig.hooks[moment] = save(rig)
    assert rig.run() == ("invalidated", "draining", "file_changed")
    rig.assert_reopened()
    assert rig.files() == {"settings.yaml": HUMAN} and rig.detail == {}


def test_kept_file_is_reported(rig):
    def swap(*_args, **_kw):
        return X.Swap("changed", KEPT)
    rig.apply = rig.build(rig.apply.running, swap_in=swap)
    assert rig.run()[2] == "file_changed"
    assert rig.detail == {"kept_file": KEPT}


def test_failed_exchange_is_a_failure(rig):
    (rig.path.parent / KEPT).write_text(HUMAN)
    assert rig.run() == ("failed", "draining", "exchange_failed")
    assert rig.detail == {"kept_file": KEPT}
    assert rig.files() == {"settings.yaml": TEXT, KEPT: HUMAN}
    rig.assert_reopened()


def test_order_on_a_dropped_pair_invalidates(rig):
    row = store.get(rig.conn, rig.id)
    snapshot = {**json.loads(row["snapshot_json"]), "pairs": ["EURUSD"]}
    rig.conn.execute("UPDATE supervise_requests SET snapshot_json=?", (json.dumps(snapshot),))
    rig.conn.commit()
    rig.hooks["try_trade"] = rig.order
    assert rig.run() == ("invalidated", "draining", "target_changed")
    rig.assert_reopened()


class Broken:
    """段の記録だけを、書く前か commit の後に落とす。"""
    def __init__(self, conn, *, after_commit, blind=False):
        self._conn, self._after, self._armed = conn, after_commit, False
        #: 落ちた後の読み直しも落とす
        self._blind, self._broken = blind, False

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def execute(self, sql, *args):
        if self._broken and sql.startswith("SELECT"):
            raise sqlite3.OperationalError("disk I/O error")
        if sql.startswith("UPDATE supervise_requests SET stage"):
            if not self._after:
                self._broken = self._blind
                raise sqlite3.OperationalError("disk I/O error")
            self._armed = True
        return self._conn.execute(sql, *args)

    def commit(self):
        self._conn.commit()
        if self._armed:
            self._armed, self._broken = False, self._blind
            raise sqlite3.OperationalError("disk I/O error")


@pytest.mark.parametrize("edited", [False, True])
def test_unrecorded_handoff_puts_the_file_back(rig, edited):
    rig.apply._connect = lambda: Broken(rig.connect(), after_commit=False)
    if edited:
        rig.hooks["after_swap"] = save(rig)
    assert rig.run() == ("failed", "draining", "internal_error")
    rig.assert_reopened()
    assert rig.files() == ({"settings.yaml": HUMAN, KEPT: TEXT} if edited
                           else {"settings.yaml": TEXT})
    assert rig.detail == ({"kept_file": KEPT} if edited else {})


def test_recorded_handoff_restarts_even_if_the_commit_reports_an_error(rig):
    rig.apply._connect = lambda: Broken(rig.connect(), after_commit=True)
    assert rig.run() == ("running", "handed_off", None)
    assert rig.restarts == [1] and rig.improve.owner and rig.trade.owner


@pytest.mark.parametrize("mode", ["changes", "file"])
@pytest.mark.parametrize("after_commit", [False, True])
def test_a_handoff_that_cannot_be_read_back_goes_on_to_the_restart(tmp_path, mode, after_commit):
    rig = Rig(tmp_path, mode=mode)
    rig.apply._connect = lambda: Broken(rig.connect(), after_commit=after_commit, blind=True)
    state = rig.run()
    assert state == ("running", "handed_off" if after_commit else "draining", None)
    assert rig.restarts == [1] and rig.improve.owner and rig.trade.owner
    assert rig.path.read_text() == rig.candidate, "file は戻さない"
    assert store.recent_applies(rig.conn, NOW) == int(after_commit)
    assert rig.next_start() == ("running", "handed_off", None), "候補を読んだので再起動はした"
    rig.apply.note_cycle(ok=True, marked=True)
    rig.apply.flush(rig.conn)
    assert rig.row[0] == "done"
    assert store.recent_applies(rig.conn, NOW) == 1


@pytest.mark.parametrize("moment", ["wait_improve", "try_improve", "try_trade", "check_unit",
                                    "after_swap"])
def test_a_stop_before_handoff_leaves_the_result_to_the_next_start(rig, moment):
    if moment == "wait_improve":
        rig.improve.idle_after, rig.stop.on_wait = 10**6, rig.stop.set
    rig.hooks[moment] = rig.stop.set
    # 停止で打ち切られた確認は False を返す
    rig.hooks["improve_works"] = rig.hooks["trade_works"] = lambda: not rig.stop.is_set()
    assert rig.run() == ("running", "draining", None)
    assert rig.restarts == [], "人の停止を反映の再起動にしない"
    swapped = moment == "after_swap"
    assert rig.path.read_text() == (rig.candidate if swapped else TEXT)
    assert rig.next_start() == (("running", "handed_off", None) if swapped else
                                ("failed", "draining", "stopped_before_apply"))
    if swapped:
        rig.apply.note_cycle(ok=True, marked=True)
        rig.apply.flush(rig.conn)
        assert rig.row == ("done", "handed_off", "applied_protected")


def test_result_that_could_not_be_written_is_written_later(rig):
    rig.hooks["connect"] = boom
    assert rig.run() == ("running", "draining", None)
    rig.assert_reopened()
    assert rig.apply.flush(rig.conn) == [rig.id]
    assert rig.row == ("failed", "draining", "internal_error")
    assert rig.apply.flush(rig.conn) == []


@pytest.mark.parametrize("error", [RuntimeError, MemoryError])
def test_thread_that_cannot_start_does_not_block_the_only_slot(rig, monkeypatch, error):
    monkeypatch.setattr(threading.Thread, "start",
                        lambda self: (_ for _ in ()).throw(error("no threads")))
    rig.apply.start(rig.id)
    rig.apply.flush(rig.conn)
    assert rig.row == ("failed", "draining", "internal_error")


# ---------------------------------------------------------------- 起動の後

@pytest.mark.parametrize("ok, marked, position, outcome", [
    (True, True, True, "applied_protected"),
    (True, False, False, "applied_protected"),
    (True, False, True, "applied_unverified"),
    (False, True, True, "applied_unverified"),
    (False, True, False, "applied_unverified"),
])
def test_applied_settings_finish_after_the_first_cycle(rig, ok, marked, position, outcome):
    if position:
        rig.order()
    rig.run()
    assert rig.next_start() == ("running", "handed_off", None)
    rig.apply.note_cycle(ok=ok, marked=marked)
    rig.apply.note_cycle(ok=not ok, marked=not marked)  # 最初の周だけを数える
    rig.apply.flush(rig.conn)
    assert rig.row == ("done", "handed_off", outcome)
    assert rig.files() == {"settings.yaml": rig.candidate}, "承認した時の古い file は消す"


def test_edited_old_file_survives_the_cleanup(rig):
    rig.run()
    (rig.path.parent / KEPT).write_text(HUMAN)
    rig.next_start()
    rig.apply.note_cycle(ok=True, marked=True)
    rig.apply.flush(rig.conn)
    assert rig.files()[KEPT] == HUMAN and rig.detail == {"kept_file": KEPT}


def test_edit_between_handoff_and_start_is_unknown(rig):
    rig.run()
    save(rig)()
    assert rig.next_start() == ("unknown", "handed_off", "outcome_unknown")
    assert rig.files() == {"settings.yaml": HUMAN, KEPT: TEXT}
    assert rig.detail == {"kept_file": KEPT}


def failed_start(rig, text=None):
    """`text` での起動が落ち、次の process が控えで起動するときの印と、その process の設定。"""
    (rig.root / "data").mkdir(exist_ok=True)
    sha256 = X.digest(rig.candidate if text is None else text)
    reasons = (L.Reason("start_failed", "RuntimeError"),)
    L.write_mark(rig.root, sha256, reasons)
    return RunningSettings(TEXT, load_settings_text(TEXT), L.Fallback(sha256, reasons, NOW))


def start_on(rig, running):
    rig.apply = rig.build(running)
    rig.apply.flush(rig.conn)
    return rig.row


CAUSE = {"start_error": "起動の途中で失敗しました: RuntimeError"}


def test_a_candidate_that_did_not_start_is_failed_and_the_file_is_put_back(rig):
    rig.run()
    assert start_on(rig, failed_start(rig)) == ("failed", "handed_off", "start_failed")
    assert rig.files() == {"settings.yaml": TEXT} and rig.detail == CAUSE
    assert store.recent_applies(rig.conn, NOW) == 1, "短い間の回数に数える"


def test_a_stop_between_the_put_back_and_the_result_gives_the_same_result(rig):
    rig.run()
    running = failed_start(rig)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(A.SettingsApply, "_remember", lambda *_a: boom())
        with pytest.raises(RuntimeError):
            start_on(rig, running)
    assert rig.files() == {"settings.yaml": TEXT}
    assert rig.row == ("running", "handed_off", None)
    # 戻した file で普通に起動する
    assert rig.next_start() == ("failed", "handed_off", "start_failed")
    assert rig.detail == CAUSE


def test_a_stop_before_the_hand_off_was_recorded_is_treated_the_same(rig):
    X.swap_in(rig.path, rig.candidate.encode(), base_sha256=X.digest(TEXT), request_id=rig.id)
    assert start_on(rig, failed_start(rig)) == ("failed", "handed_off", "start_failed")
    assert rig.files() == {"settings.yaml": TEXT}


def test_a_human_edit_after_the_failed_start_is_not_touched(rig):
    rig.run()
    save(rig)()
    assert start_on(rig, failed_start(rig)) == ("failed", "handed_off", "start_failed")
    assert rig.files() == {"settings.yaml": HUMAN, KEPT: TEXT}
    assert rig.detail == {**CAUSE, "kept_file": KEPT}


def test_an_edited_old_file_is_not_put_back(rig):
    rig.run()
    (rig.path.parent / KEPT).write_text(HUMAN)
    start_on(rig, failed_start(rig))
    assert rig.files() == {"settings.yaml": rig.candidate, KEPT: HUMAN}
    assert rig.detail["kept_file"] == KEPT


def test_a_file_the_user_wrote_stays_when_it_did_not_start(tmp_path):
    rig = Rig(tmp_path, mode="file")
    rig.run()
    assert start_on(rig, failed_start(rig)) == ("failed", "handed_off", "start_failed")
    assert rig.files() == {"settings.yaml": rig.candidate} and rig.detail == CAUSE


def test_a_mark_of_another_file_changes_nothing(rig):
    rig.run()
    running = failed_start(rig, HUMAN)
    save(rig)()
    assert start_on(rig, running) == ("unknown", "handed_off", "outcome_unknown")


@pytest.mark.parametrize("mode", ["changes", "file"])
def test_hand_off_clears_only_the_mark_of_the_candidate(tmp_path, mode):
    rig = Rig(tmp_path, mode=mode)
    failed_start(rig)
    rig.run()
    assert L.read_mark(rig.root) is None


def test_hand_off_keeps_the_mark_of_another_file(rig):
    failed_start(rig, HUMAN)
    rig.run()
    assert L.read_mark(rig.root).sha256 == X.digest(HUMAN)


def test_a_mark_that_cannot_be_cleared_does_not_stop_the_hand_off(rig, monkeypatch):
    monkeypatch.setattr(L, "clear_mark", lambda *_a, **_kw: boom())
    assert rig.run() == ("running", "handed_off", None) and rig.restarts == [1]


def test_candidate_left_by_a_crash_before_the_exchange_is_removed(rig):
    (rig.path.parent / KEPT).write_text(rig.candidate)
    assert rig.next_start() == ("failed", "draining", "stopped_before_apply")
    assert rig.files() == {"settings.yaml": TEXT} and rig.detail == {}


def test_leftovers_are_read_again_when_the_start_could_not(rig, monkeypatch):
    original = store.running
    monkeypatch.setattr(store, "running", lambda conn: boom())
    with pytest.raises(RuntimeError):
        rig.next_start()
    monkeypatch.setattr(store, "running", original)
    rig.apply.flush(rig.conn)
    assert rig.row == ("failed", "draining", "stopped_before_apply")


def test_a_request_started_here_is_not_taken_for_a_leftover(rig):
    rig.apply._started_here.add(rig.id)
    rig.apply.flush(rig.conn)
    assert rig.row == ("running", "draining", None)


def test_event_is_emitted_for_the_result(rig):
    rig.hooks["improve_works"] = lambda: False
    rig.run()
    event = rig.conn.execute("SELECT fields_json FROM ops_events ORDER BY id DESC").fetchone()
    assert json.loads(event[0]) == {"kind": "settings_apply", "state": "failed",
                                    "origin": "supervisor"}
    assert rig.activity == [("settings_apply_finished",
                             "request=1 state=failed outcome=model_check_failed")]


def test_expected_age_is_not_an_issue_for_running_rows(rig):
    assert not store.has_due(rig.conn, NOW + timedelta(days=9))
