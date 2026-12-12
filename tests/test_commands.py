from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from agentic_fx.activity import ActivityLog, Category
from agentic_fx.plugin import switch as plugin_switch
from agentic_fx.cli_surface import render_shell_help
from agentic_fx.commands import Commands
from agentic_fx.ops.kill_switch_marker_view import MARKER_PENDING_NOTICE
from agentic_fx.config import load_settings
from agentic_fx.core.contracts import FixedClock
from agentic_fx.core.health_latch import HealthLatch
from agentic_fx.core.paper_broker import PaperBroker
from agentic_fx.datafeed.outage import IngestTickReport, OutageStateMachine
from agentic_fx.store import approvals
from agentic_fx.store.db import connect, init_db
from agentic_fx.store.state import StateStore
from tests.fixtures.wiring_envs import (
    approve_indicator_v2 as _approve_indicator_v2,
    deploy_strategy as _deploy_strategy,
    shell_env as _shell_env,
    submit_indicator_v2 as _submit_indicator_v2,
)

NOW = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
SETTINGS = load_settings(
    Path(__file__).resolve().parents[1] / "config" / "settings.yaml.example")


class _LatchBroker(PaperBroker):
    """PaperBroker の subclass。dd_policy_for は厳密な型で見るので LATCH になる。"""


def _commands(tmp_path, broker_cls=PaperBroker):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    state = StateStore(tmp_path / "s.json")
    activity = ActivityLog(tmp_path / "logs" / "activity.log")
    (tmp_path / "logs").mkdir(exist_ok=True)
    (tmp_path / "logs" / "agentic.log").write_text(
        "line1\nline2\nline3\n", encoding="utf-8")
    trade_loop = MagicMock()
    trade_loop.ask_once.return_value = "回答です"
    health_latch = HealthLatch()
    cmds = Commands(conn=conn, state_store=state,
                    broker=broker_cls(conn, SETTINGS, FixedClock(NOW)),
                    trade_loop=trade_loop, activity=activity,
                    log_dir=tmp_path / "logs", clock=FixedClock(NOW),
                    health_latch=health_latch)
    return conn, state, activity, cmds


def _commands_with_outage(tmp_path, broker_cls=PaperBroker):
    conn, state, activity, cmds = _commands(tmp_path, broker_cls)
    outage = OutageStateMachine(
        conn, hard_keys=frozenset({("USDJPY", "1m")}),
        interval_widths={"1m": timedelta(minutes=1)},
        grace=timedelta(seconds=30), storage_source="mt5-live",
        activity=activity)
    cmds.outage = outage
    return conn, state, activity, cmds, outage


def _degrade(outage, now):
    # 猶予なし (最初の失敗 tick で停止) にして、停止中の表示を確かめる
    outage.flat_stall_max_sec = 0
    report = IngestTickReport(
        attempted=frozenset({("USDJPY", "1m")}), succeeded=frozenset(),
        failed=frozenset({(("USDJPY", "1m"), "ConnectError")}),
        deferred=frozenset(), empty=frozenset())
    return outage.observe(now, report)


# --- [outage-stop-and-backfill]: `data resume` + status ---

def test_status_shows_ready_data_line_by_default(tmp_path):
    _, _, _, cmds, _ = _commands_with_outage(tmp_path)
    out = cmds.dispatch("status")
    assert "data: ready (epoch 0)" in out


def test_status_shows_degraded_data_line(tmp_path):
    _, _, _, cmds, outage = _commands_with_outage(tmp_path)
    assert _degrade(outage, NOW) == "degraded"
    out = cmds.dispatch("status")
    assert "data: DEGRADED" in out
    assert "epoch 1" in out
    assert "未処理建玉" in out


def test_status_says_when_the_state_could_not_be_saved_and_new_risk_is_stopped(
        tmp_path, monkeypatch):
    import sqlite3
    _, _, _, cmds, outage = _commands_with_outage(tmp_path)

    def crash(**kwargs):
        raise sqlite3.OperationalError("injected crash")

    monkeypatch.setattr(outage, "_save_state", crash)
    with pytest.raises(sqlite3.OperationalError):
        _degrade(outage, NOW)

    out = cmds.dispatch("status")
    assert "data: ready (epoch 0)" in out
    assert "状態の保存に失敗中" in out
    assert "新規リスクは停止" in out


def _stall(conn, outage, now):
    """1m の確定足が 10 分前で止まった状態の観測 (建玉なし → restricted になる)。"""
    from agentic_fx.core.contracts import Bar
    from agentic_fx.store.ohlcv import upsert_cache_bars
    upsert_cache_bars(conn, [Bar("USDJPY", "1m", now - timedelta(minutes=10),
                                 1, 1, 1, 1, 1)], source="mt5-live")
    conn.commit()
    report = IngestTickReport(
        attempted=frozenset({("USDJPY", "1m")}), succeeded=frozenset({("USDJPY", "1m")}),
        failed=frozenset(), deferred=frozenset(), empty=frozenset())
    return outage.observe(now, report), report


def test_status_shows_restricted_origin_and_deadline(tmp_path):
    conn, _, _, cmds, outage = _commands_with_outage(tmp_path)
    assert _stall(conn, outage, NOW)[0] == "restricted"
    out = cmds.dispatch("status")
    assert "data: RESTRICTED" in out
    assert "since 2026-07-22 11:52:30 +00:00" in out
    assert "deadline 2026-07-22 12:22:30 +00:00" in out
    assert "since None" not in out


def test_status_shows_where_a_degraded_state_came_from_when_it_rose_from_restricted(tmp_path):
    conn, _, _, cmds, outage = _commands_with_outage(tmp_path)
    _, report = _stall(conn, outage, NOW)
    later = NOW + timedelta(minutes=31)
    assert outage.observe(later, report) == "degraded"
    out = cmds.dispatch("status")
    assert "data: DEGRADED" in out
    assert "since 2026-07-22 12:31:00 +00:00" in out
    assert "restricted from 2026-07-22 11:52:30 +00:00" in out


def test_status_shows_no_restricted_origin_for_a_degraded_state_that_never_was_restricted(
        tmp_path):
    _, _, _, cmds, outage = _commands_with_outage(tmp_path)
    assert _degrade(outage, NOW) == "degraded"
    assert "restricted from" not in cmds.dispatch("status")


def test_status_shows_unprocessed_breakdown_by_pair(tmp_path):
    from agentic_fx.core.contracts import Bar
    from agentic_fx.store import orders
    from agentic_fx.store.ohlcv import upsert_cache_bars

    conn, _, _, cmds, outage = _commands_with_outage(tmp_path)
    upsert_cache_bars(conn, [Bar("USDJPY", "1m",
                                 datetime(2026, 7, 22, 11, 57, tzinfo=timezone.utc),
                                 1, 1, 1, 1, 1)], source="mt5-live")
    assert _degrade(outage, NOW) == "degraded"  # gap_start = watermark = 11:57
    orders.insert(
        conn, pair="USDJPY", direction="long", entry_type="market",
        horizon="day", status="open",
        now=datetime(2026, 7, 22, 11, 30, tzinfo=timezone.utc),
        quantity=0.1, avg_fill_price=148.0,
        filled_at=datetime(2026, 7, 22, 11, 30, tzinfo=timezone.utc).isoformat())
    upsert_cache_bars(conn, [Bar("USDJPY", "1m",
                                 datetime(2026, 7, 22, 12, 2, tzinfo=timezone.utc),
                                 1, 1, 1, 1, 1)], source="mt5-live")
    cmds.clock = FixedClock(datetime(2026, 7, 22, 12, 5, tzinfo=timezone.utc))
    out = cmds.dispatch("status")
    # lower_bound = next_expected_trading_time(11:57) = 11:58、
    # latest_confirmed = 12:02 (cutoff = 12:05 - 1min - 30s = 12:03:30) →
    # bars = (12:02-11:58)/1min + 1 = 5。
    assert "USDJPY: 1 positions / ~5 bars" in out


def test_status(tmp_path):
    _, _, _, cmds = _commands(tmp_path, _LatchBroker)
    out = cmds.dispatch("status")
    assert "1,000,000" in out
    # F3: kill switch と orders 行の表示確認
    assert "アクティブ orders: 0" in out
    assert "kill switch: ok" in out  # kill_switch_latched=False


def test_status_for_paper_shows_record_only(tmp_path):
    _, _, _, cmds = _commands(tmp_path)
    out = cmds.dispatch("status")
    assert "kill switch: 記録のみ (paper)" in out


def test_status_latched(tmp_path):
    """F3: kill_switch_latched=True の表示確認。"""
    _, state, _, cmds = _commands(tmp_path, _LatchBroker)
    state.update(kill_switch_latched=True)
    out = cmds.dispatch("status")
    assert "LATCHED" in out


def test_status_shows_process_health_latch_reasons(tmp_path):
    _, _, _, cmds = _commands(tmp_path)
    cmds.health_latch.record_failure("disk full")

    out = cmds.dispatch("status")

    assert "health: LATCHED (disk full)" in out


def test_log_tail(tmp_path):
    _, _, _, cmds = _commands(tmp_path)
    out = cmds.dispatch("log 2")
    assert "line2" in out and "line1" not in out


def test_log_zero_returns_empty(tmp_path):
    """W5: `log 0` は全ログを流さず空文字を返す。"""
    _, _, _, cmds = _commands(tmp_path)
    out = cmds.dispatch("log 0")
    assert out == ""


def test_log_negative_returns_empty(tmp_path):
    """W5: 負の n も同じガードで空文字を返す。"""
    _, _, _, cmds = _commands(tmp_path)
    out = cmds.dispatch("log -1")
    assert out == ""


def test_activity_filter(tmp_path):
    _, _, activity, cmds = _commands(tmp_path)
    activity.write(Category.TRADE, "order_opened", "x")
    activity.write(Category.NEWS, "collected", "y")
    out = cmds.dispatch("activity 10 TRADE")
    assert "order_opened" in out and "collected" not in out


def test_ask_delegates(tmp_path):
    _, _, _, cmds = _commands(tmp_path)
    out = cmds.dispatch("ask 今の相場は？")
    assert "回答です" in out
    # F3: 質問文が正しく渡されることを確認
    cmds.trade_loop.ask_once.assert_called_once_with("今の相場は？")


def test_status_shows_generation_and_time_only_while_latched(tmp_path):
    conn, state, activity, cmds = _commands(tmp_path, _LatchBroker)
    assert "kill switch: ok\n" in cmds.dispatch("status")
    state.update(kill_switch_latched=True)
    state.update(kill_switch_latched_at="2026-07-22T03:04:05+00:00")
    s = state.load()
    out = cmds.dispatch("status")
    assert (f"kill switch: LATCHED gen={s.kill_switch_generation} "
            "since=2026-07-22 03:04:05 +00:00") in out


def test_killswitch_reconcile_is_not_a_shell_operation_and_changes_nothing(tmp_path):
    conn, state, activity, cmds = _commands(tmp_path, _LatchBroker)
    state.update(kill_switch_latched=True)
    marker = tmp_path / "s.json.reset-in-progress"
    marker.write_text('{"kind": "kill_switch_reset", '
                      '"requested_generation": 1, "started_at": "T"}')
    before = ((tmp_path / "s.json").read_bytes(), marker.read_bytes(),
              activity.tail(50, Category.SYSTEM))
    for form in ("killswitch reconcile", "killswitch reconcile confirm",
                 "killswitch reconcile bogus"):
        assert cmds.dispatch(form) == render_shell_help()
    assert "killswitch reconcile" not in render_shell_help()
    assert ((tmp_path / "s.json").read_bytes(), marker.read_bytes(),
            activity.tail(50, Category.SYSTEM)) == before


def test_status_with_a_pending_marker_shows_the_one_notice_and_no_operation(tmp_path):
    conn, state, activity, cmds = _commands(tmp_path, _LatchBroker)
    state.update(kill_switch_latched=True)
    (tmp_path / "s.json.reset-in-progress").write_text("{}")
    out = cmds.dispatch("status")
    assert MARKER_PENDING_NOTICE in out
    assert "reconcile" not in out


_REMOVED_WORDS = [
    "approve", "approve {aid}", "reject", "reject {aid}", "reject {aid} 理由",
    "approval retry", "approval retry {aid}", "killswitch reset", "killswitch reset {gen}",
    "killswitch reset 99", "data resume", "data resume --acknowledge", "stop"]


def _unchanged_snapshot(conn, state, activity, outage, tmp_path):
    return {
        "approvals": [tuple(r) for r in conn.execute("SELECT * FROM approval_requests")],
        "journal": [tuple(r) for r in conn.execute("SELECT * FROM plugin_switch_journal")],
        "audit": [tuple(r) for r in conn.execute("SELECT * FROM ops_requests")],
        "state_file": (tmp_path / "s.json").read_bytes(),
        "marker": state.reconcile_marker(),
        "outage": outage.status(),
        "activity": activity.tail(200),
    }


@pytest.mark.parametrize("form", _REMOVED_WORDS)
def test_the_removed_words_return_only_the_help_and_change_nothing(tmp_path, form):
    """承認・却下・再試行・保護の回復・停止は shell の命令ではない。help を返すだけで、
    承認行・journal・状態ファイル・outage の要求・監査・activity は変わらない。"""
    conn, state, activity, cmds, outage = _commands_with_outage(tmp_path, _LatchBroker)
    plugins_dir = tmp_path / "plugins"
    (plugins_dir / ".locks").mkdir(parents=True)
    cmds.plugins_root = plugins_dir
    cmds.settings = SETTINGS
    approval_id = _pending_plugin_approval(conn)
    state.update(kill_switch_latched=True)
    gen = state.load().kill_switch_generation
    assert _degrade(outage, NOW) == "degraded"
    before = _unchanged_snapshot(conn, state, activity, outage, tmp_path)

    out = cmds.dispatch(form.format(aid=approval_id, gen=gen))

    assert out == render_shell_help()
    assert _unchanged_snapshot(conn, state, activity, outage, tmp_path) == before
    assert state.load().kill_switch_latched is True


def test_unknown_shows_help(tmp_path):
    _, _, _, cmds = _commands(tmp_path)
    out = cmds.dispatch("nonsense")
    assert "status" in out
    # help から行が落ちる退化の pin (レビュー 1 周目 ローカル LLM)。
    # `reflect retry` は `reflection_abandoned` からの唯一の復帰手段なので、
    # help に載っていないと運用者が辿り着けない。
    assert "reflect retry" in out


def test_backlog_note_transitions_open_and_writes_activity(tmp_path):
    conn, _, activity, cmds = _commands(tmp_path)
    conn.execute("INSERT INTO improvement_backlog "
                 "(id, idea, source, status, created_at, updated_at) "
                 "VALUES (5, 'fact', 'user', 'open', ?, ?)",
                 (NOW.isoformat(), NOW.isoformat()))
    conn.commit()

    out = cmds.dispatch("backlog note 5")

    assert "note" in out
    assert conn.execute("SELECT status FROM improvement_backlog WHERE id=5").fetchone()[0] == "note"
    assert any("backlog_noted" in row for row in activity.tail(10, Category.IMPROVE))


def test_backlog_note_rejects_selected_row(tmp_path):
    conn, _, _, cmds = _commands(tmp_path)
    conn.execute("INSERT INTO improvement_backlog "
                 "(id, idea, source, status, created_at, updated_at) "
                 "VALUES (5, 'busy', 'user', 'selected', ?, ?)",
                 (NOW.isoformat(), NOW.isoformat()))
    conn.commit()

    out = cmds.dispatch("backlog note 5")

    assert "できません" in out
    assert conn.execute("SELECT status FROM improvement_backlog WHERE id=5").fetchone()[0] == "selected"


# ---------------------------------------------------------------------------
# [unprofitable-note-hygiene] 設計書 v2.0 §2-7 / §4 N10 (code-review #2):
# 人間コマンド (`backlog note`/`reopen`/`reject`) は origin_mission_id/
# origin_outcome (系譜) を一切触らない。`backlog.set_status` の UPDATE は
# status/last_result/updated_at のみを書くため、専用列方式では構造的に
# 干渉しないはずだが、それを実測で pin する (逆変異: UPDATE 文に
# `origin_outcome=NULL` などを混ぜると red)。
# ---------------------------------------------------------------------------

def _insert_annotated_row(conn, *, id_, status, mission_id=7):
    conn.execute(
        "INSERT INTO improvement_backlog "
        "(id, idea, source, status, created_at, updated_at, idea_norm, "
        "origin_mission_id, origin_outcome) "
        "VALUES (?, ?, 'agent', ?, ?, ?, ?, ?, 'unprofitable')",
        (id_, f"annotated idea {id_}", status, NOW.isoformat(),
         NOW.isoformat(), f"annotated idea {id_}", mission_id))
    conn.commit()


def test_n10_backlog_note_leaves_origin_columns_untouched(tmp_path):
    conn, _, _, cmds = _commands(tmp_path)
    _insert_annotated_row(conn, id_=11, status="open")

    out = cmds.dispatch("backlog note 11")

    assert "note" in out
    row = conn.execute(
        "SELECT origin_mission_id, origin_outcome FROM improvement_backlog "
        "WHERE id=11").fetchone()
    assert row["origin_mission_id"] == 7
    assert row["origin_outcome"] == "unprofitable"


def test_n10_backlog_reopen_leaves_origin_columns_untouched(tmp_path):
    conn, _, _, cmds = _commands(tmp_path)
    _insert_annotated_row(conn, id_=12, status="note")

    out = cmds.dispatch("backlog reopen 12")

    assert "open" in out
    row = conn.execute(
        "SELECT origin_mission_id, origin_outcome FROM improvement_backlog "
        "WHERE id=12").fetchone()
    assert row["origin_mission_id"] == 7
    assert row["origin_outcome"] == "unprofitable"


def test_n10_backlog_reject_leaves_origin_columns_untouched(tmp_path):
    conn, _, _, cmds = _commands(tmp_path)
    _insert_annotated_row(conn, id_=13, status="open")

    out = cmds.dispatch("backlog reject 13")

    assert "rejected" in out
    row = conn.execute(
        "SELECT origin_mission_id, origin_outcome FROM improvement_backlog "
        "WHERE id=13").fetchone()
    assert row["origin_mission_id"] == 7
    assert row["origin_outcome"] == "unprofitable"


def test_transcript_json_not_leaked(tmp_path):
    """Regression: transcript_json (sensitive) must not appear in dispatch output."""
    conn, _, _, cmds = _commands(tmp_path)
    # Insert a mission with sensitive sentinel in transcript_json
    sentinel = "SECRET_TRANSCRIPT_MARKER"
    conn.execute(
        """INSERT INTO missions
        (loop, runner, model, status, started_at, transcript_json)
        VALUES (?, ?, ?, ?, ?, ?)""",
        ("trade", "local", "test-model", "completed", NOW.isoformat(), f'{{"{sentinel}"}}')
    )
    conn.commit()

    out = cmds.dispatch("status")
    # Sentinel must NOT appear, but loop name must
    assert sentinel not in out
    assert "trade" in out


def test_ask_with_exception(tmp_path):
    """F1: trade_loop.ask_once が例外を投げても dispatch は文字列を返す。"""
    conn, state, activity, _ = _commands(tmp_path)
    # trade_loop を例外を投げるモックに置き換える
    cmds = Commands(conn=conn, state_store=state, activity=activity,
                    broker=PaperBroker(conn, SETTINGS, FixedClock(NOW)),
                    trade_loop=MagicMock(ask_once=MagicMock(
                        side_effect=RuntimeError("Test error"))),
                    log_dir=tmp_path / "logs", clock=FixedClock(NOW))
    out = cmds.dispatch("ask 質問")
    # 例外を投げずに文字列を返すこと
    assert isinstance(out, str)
    assert "エラー" in out


def test_status_with_broken_state_json(tmp_path):
    """F1: state.json が破損しても dispatch は文字列を返す。"""
    # state.json に不正 JSON を書き込む
    (tmp_path / "s.json").write_text("{invalid json", encoding="utf-8")
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    state = StateStore(tmp_path / "s.json")
    activity = ActivityLog(tmp_path / "logs" / "activity.log")
    (tmp_path / "logs").mkdir(exist_ok=True)
    cmds = Commands(conn=conn, state_store=state, activity=activity,
                    broker=PaperBroker(conn, SETTINGS, FixedClock(NOW)),
                    trade_loop=MagicMock(),
                    log_dir=tmp_path / "logs", clock=FixedClock(NOW))
    out = cmds.dispatch("status")
    # 例外を投げずに文字列を返すこと
    assert isinstance(out, str)
    # 汎用の「エラー」ではなく、kill switch 欄が理由つきの「不明」になる
    assert "kill switch: 不明 (状態ファイルが読めません)" in out
    assert "invalid json" not in out and "残高" in out


def test_reflect_retry_deletes_attempt_row(tmp_path):
    conn, _state, _activity, cmd = _commands(tmp_path)
    now = cmd.clock.now()
    conn.execute("INSERT INTO orders (pair,direction,entry_type,horizon,status,"
                 "created_at,updated_at) VALUES ('USDJPY','long','market','day',"
                 "'closed',?,?)", (now.isoformat(), now.isoformat()))
    oid = conn.execute("SELECT id FROM orders").fetchone()[0]
    from agentic_fx.store import reflection_attempts
    reflection_attempts.bump(conn, oid, now=now, reason="boom")
    assert cmd.dispatch(f"reflect retry {oid}") == f"order #{oid} を reflection 再試行対象へ戻しました"
    assert reflection_attempts.attempts_of(conn, oid) == 0


def test_reflect_retry_rejects_unknown_order(tmp_path):
    """Task 15: 存在しない order への `reflect retry` は成功メッセージを
    返さない。台帳に無い id を「戻しました」と報告すると、運用者は
    abandon が解けたと誤認して調査をやめる (`reflection_abandoned` の
    activity から辿る唯一の復帰手段がこのコマンドである)。"""
    conn, _state, _activity, cmd = _commands(tmp_path)
    out = cmd.dispatch("reflect retry 999")
    assert "再試行対象へ戻しました" not in out
    assert "does not exist" in out


def test_reflect_retry_rejects_open_order(tmp_path):
    """F3 (レビュー 1 周目 codex Minor-3): `reflect retry` は order の存在
    しか検査していなかった。まだ open な order へ retry を発行すると
    (reflection はそもそも closed 前提のため) 台帳を無意味に触るだけで、
    運用者に誤った成功メッセージを返す。"""
    conn, _state, _activity, cmd = _commands(tmp_path)
    now = cmd.clock.now()
    conn.execute("INSERT INTO orders (pair,direction,entry_type,horizon,status,"
                 "created_at,updated_at) VALUES ('USDJPY','long','market','day',"
                 "'open',?,?)", (now.isoformat(), now.isoformat()))
    oid = conn.execute("SELECT id FROM orders").fetchone()[0]
    out = cmd.dispatch(f"reflect retry {oid}")
    assert "再試行対象へ戻しました" not in out
    assert "closed ではありません" in out
    assert "status=open" in out


def test_reflect_retry_rejects_already_reflected_order(tmp_path):
    """F3: 既に reflection 済みの order へ retry を発行しても、reflection は
    `run_pending` の SQL (`r.order_id IS NULL`) で最初から除外されるため
    台帳を触っても無意味 — 運用者に誤解を与えないよう明示的に拒否する。"""
    from agentic_fx.store import reflections
    conn, _state, _activity, cmd = _commands(tmp_path)
    now = cmd.clock.now()
    conn.execute("INSERT INTO orders (pair,direction,entry_type,horizon,status,"
                 "created_at,updated_at) VALUES ('USDJPY','long','market','day',"
                 "'closed',?,?)", (now.isoformat(), now.isoformat()))
    oid = conn.execute("SELECT id FROM orders").fetchone()[0]
    reflections.save(conn, oid, "既存の振り返り", now)
    out = cmd.dispatch(f"reflect retry {oid}")
    assert "再試行対象へ戻しました" not in out
    assert "既に reflection 済みです" in out


def test_reflect_retry_notes_when_no_attempt_row_existed(tmp_path):
    """F3: 台帳に試行記録が無い closed order (= まだ一度も失敗していない)
    への retry は成功として扱うが、文言末尾に「(台帳に試行記録なし)」を
    付けて運用者へ「これは何も戻していない」ことを明示する。"""
    conn, _state, _activity, cmd = _commands(tmp_path)
    now = cmd.clock.now()
    conn.execute("INSERT INTO orders (pair,direction,entry_type,horizon,status,"
                 "created_at,updated_at) VALUES ('USDJPY','long','market','day',"
                 "'closed',?,?)", (now.isoformat(), now.isoformat()))
    oid = conn.execute("SELECT id FROM orders").fetchone()[0]
    out = cmd.dispatch(f"reflect retry {oid}")
    assert out == (f"order #{oid} を reflection 再試行対象へ戻しました"
                   " (台帳に試行記録なし)")


def test_reflect_retry_writes_activity(tmp_path):
    """`reflect retry` の介入が activity に残ることの pin (レビュー 1 周目
    ローカル LLM)。`activity.write` を消しても台帳削除の assert は通るため、
    **人間の介入が監査に残らなくなる**変異が生き残っていた。"""
    conn, _state, _activity, cmd = _commands(tmp_path)
    now = cmd.clock.now()
    conn.execute("INSERT INTO orders (pair,direction,entry_type,horizon,status,"
                 "created_at,updated_at) VALUES ('USDJPY','long','market','day',"
                 "'closed',?,?)", (now.isoformat(), now.isoformat()))
    oid = conn.execute("SELECT id FROM orders").fetchone()[0]
    from agentic_fx.store import reflection_attempts
    reflection_attempts.bump(conn, oid, now=now, reason="boom")
    cmd.dispatch(f"reflect retry {oid}")
    lines = [ln for ln in (tmp_path / "logs" / "activity.log").read_text(
        encoding="utf-8").splitlines() if "reflection_requeued" in ln]
    assert len(lines) == 1
    assert f"order_id={oid}" in lines[0]


def test_reflect_retry_rejects_extra_arguments(tmp_path):
    """`len(args) == 2` の pin (レビュー 1 周目 ローカル LLM)。`>= 2` へ
    緩めると `reflect retry <id> <ゴミ>` を受理してしまい、打ち間違いが
    黙って実行される。"""
    conn, _state, _activity, cmd = _commands(tmp_path)
    now = cmd.clock.now()
    conn.execute("INSERT INTO orders (pair,direction,entry_type,horizon,status,"
                 "created_at,updated_at) VALUES ('USDJPY','long','market','day',"
                 "'closed',?,?)", (now.isoformat(), now.isoformat()))
    oid = conn.execute("SELECT id FROM orders").fetchone()[0]
    out = cmd.dispatch(f"reflect retry {oid} extra")
    assert "再試行対象へ戻しました" not in out


def test_approval_detail_shows_in_sample_and_holdout_metrics(tmp_path):
    """[approval-payload-missing-gate-metrics] 是正 (A4 10 回目 claude #69
    観測 A、2026-09-11): `approval <id>` は payload の in_sample/holdout
    (pf/trades/avg_r/max_drawdown) を表示する — approve/reject する前に
    人間が場外 (holdout) の成績を読める。"""
    conn, _, _, cmds = _commands(tmp_path)
    approval_id = approvals.create(
        conn, kind="plugin",
        payload={
            "name": "sma_cross_usdjpy", "content_hash": "h1",
            "eval_timeframe": "1h",
            "in_sample": {"USDJPY": {
                "pf": 1.474, "trades": 193, "avg_r": 0.188,
                "max_drawdown": 0.0373}},
            "holdout": {
                "pf": 0.904, "trades": 54, "avg_r": -0.037,
                "max_drawdown": 0.0392},
        },
        now=NOW)

    out = cmds.dispatch(f"approval {approval_id}")

    assert f"approval #{approval_id}" in out
    assert "kind=plugin" in out
    assert "in_sample USDJPY: pf=1.474 trades=193 avg_r=0.188" in out
    assert "holdout: pf=0.904 trades=54 avg_r=-0.037 max_drawdown=0.0392" in out


def test_approval_detail_missing_metrics_show_dash(tmp_path):
    """holdout/in_sample が無い旧 payload (indicator kind 等) でも例外に
    ならず `-` を表示する。"""
    conn, _, _, cmds = _commands(tmp_path)
    approval_id = approvals.create(
        conn, kind="plugin",
        payload={"name": "myind", "content_hash": "h1"}, now=NOW)

    out = cmds.dispatch(f"approval {approval_id}")

    assert "in_sample: -" in out
    assert "holdout: -" in out


def test_approval_detail_shows_profitability_floor_fields(tmp_path):
    """[profitability-floor] T1 Step 1-8 (2026-09-13): `bless_candidate`
    のフロア警告 payload (`floor_warning`/`floor_detail`/
    `profitability_floor`) が `afx> approval <id>` に表示される。"""
    conn, _, _, cmds = _commands(tmp_path)
    approval_id = approvals.create(
        conn, kind="plugin",
        payload={
            "name": "myst", "content_hash": "h1",
            "floor_warning": "unprofitable",
            "floor_detail": "in_sample: USDJPY: pf=0.5",
            "profitability_floor": {
                "min_pf": 1.0, "require_positive_avg_r": True,
                "require_holdout_evaluable": False}},
        now=NOW)

    out = cmds.dispatch(f"approval {approval_id}")

    assert "floor_warning=unprofitable" in out
    assert "floor_detail=in_sample: USDJPY: pf=0.5" in out
    assert "profitability_floor=" in out
    assert "min_pf" in out


def test_approval_detail_omits_floor_fields_when_absent(tmp_path):
    """フロア関連 payload キーが無い (通常の合格 approval) 場合は行を
    出さない (fail-soft、T0 実装の既存契約の回帰確認)。"""
    conn, _, _, cmds = _commands(tmp_path)
    approval_id = approvals.create(
        conn, kind="plugin",
        payload={"name": "myind", "content_hash": "h1"}, now=NOW)

    out = cmds.dispatch(f"approval {approval_id}")

    assert "floor_warning=" not in out
    assert "floor_detail=" not in out
    assert "profitability_floor=" not in out


def test_approval_detail_shows_archive_path_by_mission_content_hash(tmp_path):
    """approval-quality 設計書 §C ([archive-artifact-hash-vs-submitted]):
    `approval <id>` は payload の `mission_id`/`content_hash` で
    `candidate_archives` を引き、`archive=<path>` を出力に追加する。
    run12 観測 C の実データ形 — payload の `artifact_hash` は self-test
    書き直しでずれるため、archive 行自体は別の `artifact_hash` を持つ
    (それでも content_hash が一致すれば引ける)。"""
    from agentic_fx.store import candidate_archives
    conn, _, _, cmds = _commands(tmp_path)
    candidate_archives.insert(
        conn, mission_id=5, name="sma_cross_usdjpy",
        content_hash="stable-content", artifact_hash="artifact-at-backtest",
        archive_path="plugins/_archive/5/artifact-at-backtest",
        pair="USDJPY", metrics={"pf": 1.25}, now=NOW, commit=True)
    approval_id = approvals.create(
        conn, kind="plugin",
        payload={"name": "sma_cross_usdjpy", "mission_id": 5,
                "content_hash": "stable-content",
                "artifact_hash": "artifact-submitted-different"},
        now=NOW)

    out = cmds.dispatch(f"approval {approval_id}")

    assert "archive=plugins/_archive/5/artifact-at-backtest" in out


def test_approval_detail_shows_archive_unknown_when_no_archive_row(tmp_path):
    """GC 済み・失敗終端等で archive 行が無いとき「archive 不明」を明示。

    ローカル approval-quality 1 周目 #C1x (2026-09-12): assert を理由文込みに
    厳格化 (4 分岐すべてが「archive=不明」で始まるため、部分一致では分岐の
    取り違えを検出できず、文言すり替え変異が SURVIVED だった)。"""
    conn, _, _, cmds = _commands(tmp_path)
    approval_id = approvals.create(
        conn, kind="plugin",
        payload={"name": "myind", "mission_id": 99, "content_hash": "h1"},
        now=NOW)

    out = cmds.dispatch(f"approval {approval_id}")

    assert "archive=不明 (GC 済み・失敗終端等)" in out


def test_approval_detail_shows_archive_unknown_when_payload_lacks_identity(
        tmp_path):
    """旧 payload に `mission_id`/`content_hash` が欠けていても例外にせず
    「archive 不明」を出す。

    ローカル approval-quality 1 周目 #C1x (2026-09-12): assert を理由文込みに
    厳格化。"""
    conn, _, _, cmds = _commands(tmp_path)
    approval_id = approvals.create(
        conn, kind="plugin", payload={"name": "myind"}, now=NOW)

    out = cmds.dispatch(f"approval {approval_id}")

    assert "archive=不明 (mission_id/content_hash 欠落)" in out


def test_approval_detail_archive_unknown_when_mission_id_is_wrong_type(
        tmp_path):
    """codex 1周目 I3 是正の pin: `mission_id` が int でない (list) payload
    でも例外にせず「archive 不明」を出す。

    ローカル approval-quality 1 周目 #C1x (2026-09-12): assert を理由文込みに
    厳格化。"""
    conn, _, _, cmds = _commands(tmp_path)
    approval_id = approvals.create(
        conn, kind="plugin",
        payload={"name": "myind", "mission_id": [], "content_hash": "h1"},
        now=NOW)

    out = cmds.dispatch(f"approval {approval_id}")

    assert "archive=不明 (mission_id/content_hash 不正)" in out


def test_approval_detail_archive_unknown_when_content_hash_is_wrong_type(
        tmp_path):
    """codex 1周目 I3 是正の pin: `content_hash` が str でない (dict)
    payload でも例外にせず「archive 不明」を出す。

    ローカル approval-quality 1 周目 #C1x (2026-09-12): assert を理由文込みに
    厳格化。"""
    conn, _, _, cmds = _commands(tmp_path)
    approval_id = approvals.create(
        conn, kind="plugin",
        payload={"name": "myind", "mission_id": 5, "content_hash": {}},
        now=NOW)

    out = cmds.dispatch(f"approval {approval_id}")

    assert "archive=不明 (mission_id/content_hash 不正)" in out


def test_approval_detail_archive_unknown_when_only_row_has_null_path(tmp_path):
    """ローカル approval-quality 1 周目 #C2x (2026-09-12): 候補行は在るが
    `archive_path` が NULL (GC 済み等) のとき「archive=不明 (パス欠落…)」を
    出す。この分岐を踏むテストが 1 本も無く、分岐ごと削除して
    `archive=None` を出す変異が SURVIVED だった。I2 是正で非 NULL 行が
    優先されるため、NULL 行だけを 1 件入れて踏む。"""
    from agentic_fx.store import candidate_archives
    conn, _, _, cmds = _commands(tmp_path)
    candidate_archives.insert(
        conn, mission_id=7, name="rsi_v2", content_hash="c7",
        artifact_hash="a7", archive_path=None, pair="USDJPY",
        metrics={"pf": 1.1}, now=NOW, commit=True)
    approval_id = approvals.create(
        conn, kind="plugin",
        payload={"name": "rsi_v2", "mission_id": 7, "content_hash": "c7"},
        now=NOW)

    out = cmds.dispatch(f"approval {approval_id}")

    assert "archive=不明 (パス欠落、GC 済みの可能性)" in out
    assert "archive=None" not in out


def test_approval_detail_unknown_id_reports_not_found(tmp_path):
    _, _, _, cmds = _commands(tmp_path)
    out = cmds.dispatch("approval 999")
    assert "存在しません" in out


def test_policy_add_without_policy_path_reports_unwired(tmp_path):
    """確定-3: `policy add` は `_policy_path` 未配線時に例外でなく
    「未配線」文言を返す (SURVIVED 変異 c21_policy_drop_wiring_guard の
    killer)。"""
    conn, _, activity, cmds = _commands(tmp_path)
    assert cmds._policy_path is None

    out = cmds.dispatch("policy add テスト方針")

    assert "未配線" in out


def test_policy_add_appends_to_policy_path(tmp_path):
    """確定-3 の正常系対: `_policy_path` が配線されていれば追記される
    (未配線ガードだけが正常系を潰していないことの回帰 pin)。"""
    conn, _, activity, cmds = _commands(tmp_path)
    policy_path = tmp_path / "policy" / "directives.md"
    cmds._policy_path = policy_path

    out = cmds.dispatch("policy add テスト方針")

    assert "policy" in out
    assert "テスト方針" in policy_path.read_text(encoding="utf-8")


# --- [indicator-consumption-wiring] T4b Step 4-8: 依存 strategy 2 欄 (D1) ---

def test_indicator_approval_detail_lists_dependent_strategies_in_two_columns(
        tmp_path):
    """D1: (i) この候補の hash に pin 済み / (ii) 同名 indicator の別 hash に
    pin (承認すると外れる) の 2 欄。決定順 (id) で表示。"""
    shell, conn, plugins_root = _shell_env(tmp_path)
    from tests.fixtures import indicator_wiring as fx
    fx.write_indicator(plugins_root, "rsi")
    hashes = fx.deploy_approved(conn, plugins_root, ["rsi"], now=fx.NOW)
    _deploy_strategy(conn, plugins_root, "s_old", pins={"rsi": hashes["rsi"]})
    i2_id, i2_hash = _submit_indicator_v2(conn, plugins_root, "rsi")

    out = shell._approval_detail(i2_id)

    assert "dependent_pinned_here=" in out
    assert "dependent_pinned_elsewhere=s_old" in out
    assert "dependent_pinned_here=-" in out   # まだ誰も I2 に pin していない


def test_dependent_strategy_moves_to_the_first_column_after_relock(tmp_path):
    shell, conn, plugins_root = _shell_env(tmp_path)
    from tests.fixtures import indicator_wiring as fx
    fx.write_indicator(plugins_root, "rsi")
    hashes = fx.deploy_approved(conn, plugins_root, ["rsi"], now=fx.NOW)
    _deploy_strategy(conn, plugins_root, "s_old", pins={"rsi": hashes["rsi"]})
    i2_id, i2_hash = _submit_indicator_v2(conn, plugins_root, "rsi")
    _approve_indicator_v2(conn, plugins_root, "rsi", approval_id=i2_id)
    # s_old は pin 破れで inventory から外れる → (ii) 欄に残る
    assert "dependent_pinned_elsewhere=s_old" in shell._approval_detail(i2_id)
    # 再ロックした s_new を配備すると (i) 欄へ移る
    _deploy_strategy(conn, plugins_root, "s_new", pins={"rsi": i2_hash})
    out = shell._approval_detail(i2_id)
    assert "dependent_pinned_here=s_new" in out


def test_dependent_pinned_here_includes_not_live_strategies(tmp_path):
    """/code-review 2 周目 CR4 (2026-09-18、設計書 §2.7 v1.6): (i) 欄の
    母集団は `phase1_metas`。

    I1 承認済 → 候補 I2 (pending) → strategy `s_new` を **I2 の hash に
    pin して配備**すると、`approved_plugins` 第 2 相は現承認 hash (I1) と
    不一致なので `s_new` を落とす (= `inventory.metas` に居ない)。
    旧実装は (i) 欄を `inventory.metas` だけで作っていたため、
    「まさにこの候補を承認すれば復帰する strategy」が (i) にも (ii) にも
    出ず、人間の承認判断から完全に隠れていた。"""
    shell, conn, plugins_root = _shell_env(tmp_path)
    from tests.fixtures import indicator_wiring as fx
    fx.write_indicator(plugins_root, "rsi")
    hashes = fx.deploy_approved(conn, plugins_root, ["rsi"], now=fx.NOW)
    i2_id, i2_hash = _submit_indicator_v2(conn, plugins_root, "rsi")
    # I2 は pending のまま (現承認 hash は I1) — s_new は live にならない
    _deploy_strategy(conn, plugins_root, "s_new", pins={"rsi": i2_hash})

    here, elsewhere = shell._dependent_strategies(
        indicator_name="rsi", candidate_hash=i2_hash)

    assert here == ["s_new"]
    assert elsewhere == []          # 二重掲載しない
    out = shell._approval_detail(i2_id)
    assert "dependent_pinned_here=s_new" in out
    assert "dependent_pinned_elsewhere=-" in out


def test_dependent_strategies_are_listed_in_decision_id_order(tmp_path):
    """D1 (順序、codex plan r1 I9): 表示順は**決定順 (最新承認の approval id
    昇順)** であり、plugin 名の辞書順ではない。"""
    shell, conn, plugins_root = _shell_env(tmp_path)
    from tests.fixtures import indicator_wiring as fx
    fx.write_indicator(plugins_root, "rsi")
    hashes = fx.deploy_approved(conn, plugins_root, ["rsi"], now=fx.NOW)
    # 承認順 = z_first → a_second (`_deploy_strategy` は approval 行を作る)
    _deploy_strategy(conn, plugins_root, "z_first", pins={"rsi": hashes["rsi"]})
    _deploy_strategy(conn, plugins_root, "a_second", pins={"rsi": hashes["rsi"]})
    i2_id, _i2_hash = _submit_indicator_v2(conn, plugins_root, "rsi")

    here, elsewhere = shell._dependent_strategies(
        indicator_name="rsi", candidate_hash=hashes["rsi"])

    assert here == ["z_first", "a_second"]       # 決定順 (名前順なら逆)
    assert elsewhere == []
    out = shell._approval_detail(i2_id)
    assert "dependent_pinned_elsewhere=z_first, a_second" in out


# --- 段 0 r2 (裁定 4、2026-09-19): CR1 が加えた `_plugin_lock` の
#     `ValueError` が shell の 5 つ目の経路 (reject) から漏れないこと ---


# ============================================================
# [switch-ops-hardening] T5 / T7 — `approval list` と retry の結果報告
# ============================================================

def _pending_plugin_approval(conn, name="sma", chash="a" * 64):
    return approvals.create(
        conn, kind="plugin",
        payload={"name": name, "content_hash": chash, "artifact_hash": "b" * 64,
                 "candidate_origin": "staging",
                 "candidate_path": f"plugins/_staging/1/{name}"},
        now=NOW)


def test_approval_list_shows_pending_ids_and_no_metrics(tmp_path):
    """AC-12a / AC-13: pending を id 昇順で列挙し、holdout / in_sample の
    数値は出さない (詳細は `approval <id>`)。"""
    conn, _, _, cmds = _commands(tmp_path)
    a1 = _pending_plugin_approval(conn, "sma")
    a2 = _pending_plugin_approval(conn, "ema", chash="c" * 64)

    out = cmds.dispatch("approval list")

    assert out.index(f"#{a1}") < out.index(f"#{a2}")
    assert "name=sma" in out and "name=ema" in out
    assert "content_hash=aaaaaaaa" in out
    for banned in ("in_sample", "holdout", "pf=", "avg_r"):
        assert banned not in out


def test_approval_list_empty_message(tmp_path):
    """AC-12a: 0 件の文言。未終端 journal が無ければ節ごと出ない。"""
    _, _, _, cmds = _commands(tmp_path)
    out = cmds.dispatch("approval list")
    assert out == "承認待ちはありません"
    assert "未終端" not in out


def test_approval_list_includes_open_journal_section(tmp_path):
    """AC-12a: 未終端 journal があれば末尾の節に op_id / name / phase / approval_id。"""
    conn, _, _, cmds = _commands(tmp_path)
    aid = _pending_plugin_approval(conn, "sma")
    op_id = plugin_switch.begin_switch_journal(
        conn, kind="bless", approval_id=aid, name="sma", old_kind="absent",
        old_target=None, new_target=".versions/sma/" + "b" * 64,
        switch_required=True, actor="human_cli", now=NOW, commit=True)

    out = cmds.dispatch("approval list")

    assert "-- 未終端の切替ジャーナル --" in out
    assert f"op_id={op_id} name=sma phase=preparing approval_id={aid}" in out


def test_approval_list_open_journal_lines_fail_soft_on_list_non_terminal_error(
        tmp_path, monkeypatch):
    """1 周目トリアージ T-02 = S0-32: `_open_journal_lines` は
    `list_non_terminal` が例外を送出しても fail-soft (空 list) に落ちる
    ([[commands.py]] `except Exception: return []`、一覧表示は fail-soft)。
    既存テストは正常系しか通しておらず、この except 節を削除する変異
    (素通しにする) を検出できなかった。pending 行の表示は journal 節の
    失敗に引きずられない (dispatch の外側 `except Exception` に落ちて
    `approval list` 全体が `エラー: ...` になってはならない)。"""
    conn, _, _, cmds = _commands(tmp_path)
    aid = _pending_plugin_approval(conn, "sma")
    from agentic_fx.store import plugin_switch_journal as journal_store_mod

    def _boom(_conn):
        raise RuntimeError("boom")

    monkeypatch.setattr(journal_store_mod, "list_non_terminal", _boom)

    out = cmds.dispatch("approval list")

    assert f"#{aid}" in out, "journal 節の故障が pending 一覧まで巻き込んではならない"
    assert "未終端の切替ジャーナル" not in out
    assert not out.startswith("エラー: "), "例外が dispatch の外側まで伝播した"


def test_approval_list_line_is_verbatim_and_pending_only(tmp_path):
    """段 0 pin (S0-21/S0-26/S0-27): 一覧は **pending だけ** を、設計書 §3.5 の
    表示項目どおりの**逐語**形式で 1 行 1 件出す。部分一致
    (`"content_hash=aaaaaaaa" in out`) では `WHERE status='pending'` の削除も
    先頭 8 桁の切り詰めの削除も素通りした (実測 SURVIVED)。"""
    conn, _, _, cmds = _commands(tmp_path)
    a1 = _pending_plugin_approval(conn, "sma")
    a2 = _pending_plugin_approval(conn, "ema", chash="c" * 64)
    approvals.apply_decision(conn, a2, "approved", decided_by="t", now=NOW,
                             commit=True)
    created = conn.execute(
        "SELECT created_at FROM approval_requests WHERE id=?", (a1,)
    ).fetchone()["created_at"]

    lines = cmds.dispatch("approval list").splitlines()

    assert created == NOW.isoformat()
    assert lines == [f"#{a1} kind=plugin name=sma "
                     "created_at=2026-07-22 12:00:00 +00:00 content_hash=aaaaaaaa"]


def test_approval_list_journal_line_distinguishes_op_id_from_approval_id(tmp_path):
    """段 0 pin (S0-31): 既存テストは `op_id == approval_id == 1` の縮退
    fixture だったので、`approval_id` を `op_id` に取り違える変異が
    SURVIVED した ([[mutation-testing]] 6.11 ③)。2 つを必ず食い違わせる。"""
    conn, _, _, cmds = _commands(tmp_path)
    _pending_plugin_approval(conn, "old")          # id=1 を消費する捨て駒
    aid = _pending_plugin_approval(conn, "sma")    # id=2
    op_id = plugin_switch.begin_switch_journal(
        conn, kind="bless", approval_id=aid, name="sma", old_kind="absent",
        old_target=None, new_target=".versions/sma/" + "b" * 64,
        switch_required=True, actor="human_cli", now=NOW, commit=True)
    assert op_id != aid, "fixture が縮退している (op_id == approval_id)"

    out = cmds.dispatch("approval list")

    assert f"op_id={op_id} name=sma phase=preparing approval_id={aid}" in out


def test_approval_list_limit_and_cap(tmp_path):
    """AC-12b: `<n>` が効き、既定 20 / 上限 200 で打ち切る。"""
    conn, _, _, cmds = _commands(tmp_path)
    for i in range(25):
        _pending_plugin_approval(conn, "sma", chash=f"{i:064d}")
    assert len(cmds.dispatch("approval list 5").splitlines()) == 5
    assert len(cmds.dispatch("approval list").splitlines()) == 20
    out = cmds.dispatch("approval list 999")
    assert "(上限 200 件で打ち切り)" in out


@pytest.mark.parametrize("payload_json,expected", [
    ('{"name": "sma"}', ("name=sma", "content_hash=-")),                     # キー欠落
    ('{"name": "sma", "content_hash": null}', ("name=sma", "content_hash=-")),  # 値 None
    ('{"name": "sma", "content_hash": ""}', ("name=sma", "content_hash=-")),    # 空
    ("{oops", ("name=-", "content_hash=-")),                                 # 壊れた JSON
    ("", ("name=-", "content_hash=-")),                                      # 空文字列
    # (payload_json は NOT NULL なので NULL は DB 側が弾く — 空文字列が下限)
])
def test_approval_list_is_fail_soft_for_odd_payloads(tmp_path, payload_json,
                                                     expected):
    """段 0 pin (S0-23/S0-24/S0-25/S0-26): payload の 3 値 (キー欠落 / 値 None /
    空) と壊れた JSON / NULL を 1 本も渡していなかったので、`json.loads` の
    try/except・`or ""`・`get('name', '-')`・`[:8] or '-'` の**全部**が
    SURVIVED した ([[mutation-testing]] 6.6)。一覧は落ちずに `-` を出す。"""
    conn, _, _, cmds = _commands(tmp_path)
    aid = _pending_plugin_approval(conn, "sma")
    conn.execute("UPDATE approval_requests SET payload_json=? WHERE id=?",
                 (payload_json, aid))
    conn.commit()

    out = cmds.dispatch("approval list")

    assert out.startswith(f"#{aid} kind=plugin ")
    for part in expected:
        assert part in out, f"{part!r} が出ていない: {out!r}"


def test_approval_list_argument_boundaries(tmp_path):
    """段 0 pin (S0-19/S0-33/S0-93): 設計書 §3.5 の引数の表のうち
    「引数過多 → `_HELP`」と「ちょうど上限 (200) は丸めない」が未 pin で、
    `len(args) <= 3` への緩和も `>` → `>=` も SURVIVED した。
    丸めた件数そのもの (MAX の 2 倍にする変異) も測る。"""
    from agentic_fx.cli_surface import render_shell_help
    conn, _, _, cmds = _commands(tmp_path)
    for i in range(3):
        _pending_plugin_approval(conn, "sma", chash=f"{i:064d}")

    assert cmds.dispatch("approval list 5 6") == render_shell_help(), "引数過多は shell help"
    assert "打ち切り" not in cmds.dispatch("approval list 200"), \
        "ちょうど上限では丸めていないので打ち切り文言を出してはならない"
    assert "(上限 200 件で打ち切り)" in cmds.dispatch("approval list 201")
    # 丸めた先の件数が本当に上限ちょうどか (打ち切り文言だけでは測れない)
    for i in range(3, Commands._APPROVAL_LIST_MAX + 5):
        _pending_plugin_approval(conn, "sma", chash=f"{i:064d}")
    out = cmds.dispatch("approval list 999").splitlines()
    assert len(out) == Commands._APPROVAL_LIST_MAX + 1, \
        f"丸めた先の件数が上限 + 打ち切り 1 行と違う: {len(out)}"


def test_shell_help_includes_the_canonical_approval_list_operation():
    """1 周目トリアージ T-03 = S0-38: `_HELP` の `approval list [n]` 行
    (未終端の切替ジャーナルが一緒に出る旨のヒント) をリテラルで pin する。
    既存の `dispatch("approval list 5 6") == _HELP` は同じ定数同士の比較
    なので `_HELP` 自体からこの 1 行を削除しても両辺が揃って green になり、
    検出できない (段 0 pin 済 S0-38)。"""
    from agentic_fx.cli_surface import render_shell_help
    assert "approval list [n]  承認待ちを表示する" in render_shell_help()


def test_approval_list_rejects_bad_argument(tmp_path):
    """AC-12c: 0 / 負数 / 非数値は usage。既存の `approval <id>` を壊さない。"""
    conn, _, _, cmds = _commands(tmp_path)
    aid = _pending_plugin_approval(conn, "sma")
    for bad in ("approval list 0", "approval list -1", "approval list abc"):
        assert cmds.dispatch(bad) == "usage: approval list [n]"
    assert f"approval #{aid}" in cmds.dispatch(f"approval {aid}")
    assert "存在しません" in cmds.dispatch("approval 999")


# --- signal 採否の既存 reader ---

_ECON = {"slice_worker": "alive", "decisions": {"total": 3, "by_kind": {"accept": 3}},
         "abandoned": {"total": {r: 0 for r in (
             "freshness_expired", "requeued_expired", "retry_exhausted",
             "source_inactive", "normalization_failed", "deploy_op", "deploy_linked")}
             | {"retry_exhausted": 4},
             "latest_day": {r: 0 for r in (
                 "freshness_expired", "requeued_expired", "retry_exhausted",
                 "source_inactive", "normalization_failed", "deploy_op",
                 "deploy_linked")} | {"retry_exhausted": 1},
             "latest_day_start": "x", "cleanup": {"total": 2, "latest_day": 0},
             "legacy_unknown_total": 5},
         "missions_latest_day": {"system_filtered": 2, "failed": 0, "running": 0},
         "slice_capacity": {"rows": 80, "row_capacity": 100, "row_level": "warn",
                            "used_bytes": 1, "byte_capacity": 10, "byte_level": "ok",
                            "signal_daily": 96, "base_bytes": 5, "bytes_per_row": 6,
                            "db_bytes": 7, "wal_bytes": 8, "free_bytes": 9,
                            "level": "warn", "capacity_override_below_producer": False}}


def test_status_shows_system_filtered_as_a_known_terminal(tmp_path):
    conn, _, _, cmds = _commands(tmp_path)
    conn.execute("INSERT INTO missions (loop,runner,model,status,started_at) "
                 "VALUES ('trade','local','m','system_filtered',?)", (NOW.isoformat(),))
    conn.commit()
    out = cmds.dispatch("status")
    assert "trade:system_filtered (filtered, not failed)" in out


def test_status_adds_econ_signal_lines_from_the_shared_cache_not_the_ops_status(tmp_path):
    _, _, _, cmds = _commands(tmp_path)
    cmds.ops_service = MagicMock(record_only=False)
    cmds.use_econ_status_source(lambda: _ECON)
    out = cmds.dispatch("status")
    assert "econ signal: worker=alive" in out
    assert "retry_exhausted=1/4" in out
    assert "cleanup=0/2 legacy_unknown=5" in out
    assert "system_filtered=2 failed=0 running=0" in out
    assert "rows 80/100 (warn)" in out
    assert "warning: slice capacity warn" in out
    cmds.ops_service.status.assert_not_called()


def test_status_survives_an_econ_source_that_fails(tmp_path):
    _, _, _, cmds = _commands(tmp_path)

    def broken():
        raise RuntimeError("busy")

    cmds.use_econ_status_source(broken)
    assert "econ signal" not in cmds.dispatch("status")
