"""Commands.dispatch の improve/backlog/policy コマンド (プラン10 Task9-7)。"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from agentic_fx.activity import ActivityLog
from agentic_fx import commands as commands_module
from agentic_fx.commands import Commands
from agentic_fx.core.improve_supervisor import ImproveIntakeClosed
from agentic_fx.core.paper_broker import PaperBroker
from agentic_fx.policy_projection import inspect_policy_file
from agentic_fx.store import backlog, db as db_mod
from agentic_fx.store.state import StateStore


class _FixedClock:
    def __init__(self, t):
        self._t = t
    def now(self):
        return self._t


def _fake_settings():
    """最小限のダミー設定。"""
    class Settings:
        class Risk:
            risk_per_trade_pct = 1.0
            drawdown_kill_pct = 10.0
            daily_loss_limit_pct = 5.0
        risk = Risk()
        pairs = ["EURUSD"]
    return Settings()


@pytest.fixture
def commands(tmp_path):
    conn = db_mod.connect(tmp_path / "agentic.db")
    db_mod.init_db(conn)
    state = StateStore(tmp_path / "state.json")
    # StateStore は自動的に初期化される
    broker = PaperBroker(conn, _fake_settings(), _FixedClock(datetime(2026, 8, 22)))
    (tmp_path / "logs").mkdir(exist_ok=True)
    activity = ActivityLog(tmp_path / "logs" / "activity.log")

    class _SupervisorStub:
        def submit_manual(self):
            return 42

    cmds = Commands(conn=conn, state_store=state, broker=broker,
                    trade_loop=None, activity=activity,
                    log_dir=tmp_path / "logs", clock=_FixedClock(datetime(2026, 8, 22)))
    cmds.improve_supervisor = _SupervisorStub()  # 新規属性 (下記 Step 3)
    cmds.conn_improve = conn                      # backlog/policy 用の接続
    return cmds, conn, tmp_path


def test_improve_command_submits_manual_wave(commands):
    cmds, conn, _ = commands
    out = cmds.dispatch("improve")
    assert "42" in out


def test_improve_add_creates_open_backlog_row(commands):
    cmds, conn, _ = commands
    out = cmds.dispatch("backlog add EURUSD の RSI 過熱判定を改善したい")
    assert "backlog" in out.lower() or "追加" in out
    rows = backlog.list_open(conn)
    assert any("EURUSD" in r["idea"] for r in rows)


@pytest.mark.parametrize("command", ["backlog add 同じ課題", "improve add 同じ課題"])
def test_backlog_add_and_legacy_alias_share_the_shell_dispatch(command, commands):
    cmds, conn, _ = commands

    result = cmds.dispatch(command)

    notice = "improve add は旧名です。backlog add を使ってください。"
    if command.startswith("improve"):
        assert result.startswith(notice + "\n")
        result = result.removeprefix(notice + "\n")
    else:
        assert notice not in result
    assert result.startswith("backlog #1 を追加しました:")
    assert len(backlog.list_open(conn)) == 1


def test_legacy_improve_add_prefixes_the_notice_on_the_usage_reply_too(commands):
    cmds, _, _ = commands

    assert cmds.dispatch("improve add") == (
        "improve add は旧名です。backlog add を使ってください。\n"
        "usage: backlog add <idea text>")
    assert cmds.dispatch("backlog add") == "usage: backlog add <idea text>"


def test_every_shell_help_operation_reaches_a_dispatch_branch(commands):
    from agentic_fx import cli_surface

    cmds, _, _ = commands
    help_text = cli_surface.render_shell_help()
    records = [r for r in cli_surface.COMMANDS if r.exposed and r.shell and r.shell_usage]
    assert records
    for record in records:
        words = []
        for word in record.shell_usage.split():
            if word.startswith(("[", "-")):
                break
            words.append("1" if word.startswith("<") else word)
        reply = cmds.dispatch(" ".join(words))
        assert reply != help_text, record.shell_usage
    assert "backlog list" not in help_text
    assert cmds.dispatch("backlog list") == help_text


def test_improve_add_without_text_returns_usage(commands):
    cmds, _, _ = commands
    out = cmds.dispatch("backlog add")
    assert "usage" in out.lower()


def test_improve_add_echoes_the_registered_idea_text(commands):
    """登録直後に正規化後の課題文を表示し、通常入力には警告しない。"""
    cmds, conn, _ = commands
    result = cmds.dispatch("backlog add USDJPY のスプレッドが広い時間帯の指値精度を上げたい")
    assert "backlog #" in result
    assert "「USDJPY のスプレッドが広い時間帯の指値精度を上げたい」" in result
    assert "⚠" not in result


def test_improve_add_warns_on_short_or_placeholder_idea(commands):
    """短文または完全に囲まれたプレースホルダには警告を返す。"""
    cmds, conn, _ = commands
    result_placeholder = cmds.dispatch("backlog add <案1>")
    assert "「<案1>」" in result_placeholder
    assert "⚠" in result_placeholder

    result_short = cmds.dispatch("backlog add ab")
    assert "⚠" in result_short

    result_bracket = cmds.dispatch("backlog add [TODO]")
    assert "⚠" in result_bracket


def test_improve_add_does_not_block_registration_when_warned(commands):
    """警告される入力も open のバックログとして登録する。"""
    cmds, conn, _ = commands
    result = cmds.dispatch("backlog add <案1>")
    bid = int(result.split("#")[1].split(" ")[0])
    row = conn.execute(
        "SELECT status, idea FROM improvement_backlog WHERE id=?",
        (bid,)).fetchone()
    assert row["status"] == "open"
    assert row["idea"] == "<案1>"


def test_improve_add_warning_text_does_not_leak_to_backlog_last_result(commands):
    """表示用の echo-back と警告は backlog の結果列へ保存しない。"""
    cmds, conn, _ = commands
    cmds.dispatch("backlog add <案1>")
    row = conn.execute(
        "SELECT last_result FROM improvement_backlog ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert row["last_result"] is None


def test_improve_add_warns_and_notes_removed_chars_for_zero_width_input(commands):
    """ゼロ幅文字だけの入力を短文として警告し、除去数を通知する。"""
    cmds, conn, _ = commands
    idea = "\u200b" * 4
    result = cmds.dispatch(f"backlog add {idea}")
    assert "⚠" in result
    assert "表示できない文字を 4 個含みます" in result


def test_improve_add_strips_terminal_control_sequences_from_reply(commands):
    """端末制御文字を含む入力を echo-back しても ESC を返さない。"""
    cmds, conn, _ = commands
    idea = "\x1b[2J値は秘密ではない長めの説明文です"
    result = cmds.dispatch(f"backlog add {idea}")
    assert "\x1b" not in result


def test_normalize_idea_display_converts_newline_to_space_before_removing_control_chars():
    """改行は制御文字として除く前に空白へ置換する。"""
    from agentic_fx.core.idea_check import normalize_idea_display

    display, removed = normalize_idea_display("1行目\n2行目")
    assert display == "1行目 2行目"
    assert removed == 0


def test_improve_add_stores_idea_without_display_normalization(commands):
    """表示用正規化は保存する課題文に適用しない。"""
    cmds, conn, _ = commands
    idea_with_zero_width = "課題\u200b内容"
    result = cmds.dispatch(f"backlog add {idea_with_zero_width}")
    bid = int(result.split("#")[1].split(" ")[0])
    row = conn.execute(
        "SELECT idea FROM improvement_backlog WHERE id=?", (bid,)).fetchone()
    assert row["idea"] == idea_with_zero_width
    assert "\u200b" in row["idea"]


def test_normalize_idea_display_strips_leading_and_trailing_whitespace():
    """前後の半角スペースと、間に挟んだゼロ幅文字 (C* カテゴリ) を同時に
    含む入力で、表示文字列に前後の空白が残らないことを見る (C* 除去とは
    独立した `.strip()` の効果)。"""
    from agentic_fx.core.idea_check import normalize_idea_display

    display, removed = normalize_idea_display("  \u200bhello world\u200b  ")
    assert display == "hello world"
    assert removed == 2


def test_improve_add_does_not_warn_on_unclosed_bracket_prefix(commands):
    """`<`/`[` で始まるが閉じ括弧が無く、かつ十分長い (4 文字以上) idea は
    プレースホルダ扱いにならない (短さ判定にも引っかからない) ことを見る。"""
    cmds, conn, _ = commands
    result_angle = cmds.dispatch("backlog add <案の詳細説明がここに続きます")
    assert "⚠" not in result_angle

    result_square = cmds.dispatch("backlog add [案の詳細説明がここに続きます")
    assert "⚠" not in result_square


def test_improve_add_closing_bracket_must_be_at_the_end(commands):
    """閉じ括弧が途中にあるだけ (`[a]b…` / `<a>b…`) では末尾判定を満たさない
    ので、プレースホルダ扱いにならないことを見る (十分長い idea)。"""
    cmds, conn, _ = commands
    result_square = cmds.dispatch("backlog add [案]の詳細説明がここに続きます")
    assert "⚠" not in result_square

    result_angle = cmds.dispatch("backlog add <案>の詳細説明がここに続きます")
    assert "⚠" not in result_angle


def test_improve_add_warns_exactly_at_length_boundary(commands):
    """ちょうど4文字 (プレースホルダでない) は警告なし、3文字は警告ありを
    同時に確認する。"""
    cmds, conn, _ = commands
    result_four = cmds.dispatch("backlog add 利確早い")
    assert "⚠" not in result_four

    result_three = cmds.dispatch("backlog add 利確早")
    assert "⚠" in result_three


def test_improve_add_placeholder_detection_uses_normalized_display_not_raw_text(commands):
    """プレースホルダ判定は**正規化後**の `display` に対して行う。ゼロ幅
    スペース (U+200B、Cf) を `<`/`>` の外側に隣接させた入力
    (`normalize_idea_display` で除去後 `<test>` になる) は、正規化後の
    文字列を基準にすれば警告あり、正規化前の生テキストを基準にすると
    先頭がゼロ幅文字のため警告なしに分かれることを利用して確認する。"""
    cmds, conn, _ = commands
    idea = "\u200b<test\u200b>"
    result = cmds.dispatch(f"backlog add {idea}")
    assert "⚠" in result


def test_improve_add_does_not_leak_warning_or_display_into_activity_log(commands):
    """`backlog add` の警告文・echo-back・正規化後文字列 (`display`) が
    activity ログに混入しないことを見る。警告が出る入力 (`<案1>`) で
    dispatch した後、activity.log の該当行が従来どおり `#<bid> via shell`
    だけ (タブ区切りの summary フィールドで完全一致) であり、`⚠`・
    `display` の内容 (`<案1>` 自体) がどちらも log ファイル全体に
    現れないことを確認する。"""
    cmds, conn, tmp_path = commands
    result = cmds.dispatch("backlog add <案1>")
    bid = int(result.split("#")[1].split(" ")[0])
    log_text = (tmp_path / "logs" / "activity.log").read_text(encoding="utf-8")
    lines = [ln.split("\t") for ln in log_text.splitlines() if ln]
    backlog_line = next(f for f in lines if f[2] == "backlog_added" and f[4] == str(bid))
    assert backlog_line[3] == f"#{bid} via shell"
    assert "⚠" not in log_text
    assert "<案1>" not in log_text


def test_improve_add_warning_includes_reject_command_with_actual_bid(commands):
    """警告文に実際の bid を含む `backlog reject {bid}` の案内が
    含まれることを見る。"""
    cmds, conn, _ = commands
    result = cmds.dispatch("backlog add ab")
    bid = int(result.split("#")[1].split(" ")[0])
    assert f"backlog reject {bid}" in result


def test_backlog_reject_closes_open_row(commands):
    cmds, conn, _ = commands
    bid = backlog.add(conn, idea="test idea", source="user",
                      now=datetime(2026, 8, 22))
    out = cmds.dispatch(f"backlog reject {bid}")
    row = dict(conn.execute(
        "SELECT status, last_result FROM improvement_backlog WHERE id=?", (bid,)
    ).fetchone())
    assert row["status"] == "rejected"
    assert row["last_result"] == "human_rejected"


def test_backlog_reopen_returns_done_to_open(commands):
    cmds, conn, _ = commands
    bid = backlog.add(conn, idea="test idea 2", source="user",
                      now=datetime(2026, 8, 22))
    backlog.set_status(conn, bid, "done", datetime(2026, 8, 22),
                       last_result="report:x", commit=True)
    out = cmds.dispatch(f"backlog reopen {bid}")
    row = dict(conn.execute(
        "SELECT status, last_result FROM improvement_backlog WHERE id=?", (bid,)
    ).fetchone())
    assert row["status"] == "open"
    assert row["last_result"] == "reopened"


def test_backlog_reopen_promotes_note_to_open(commands):
    cmds, conn, _ = commands
    now = datetime(2026, 8, 22)
    bid = backlog.add(conn, "fact becoming task", "agent", now)
    backlog.set_status(conn, bid, "note", now, last_result="human_noted")
    assert "open" in cmds.dispatch(f"backlog reopen {bid}")
    row = conn.execute("SELECT status,last_result FROM improvement_backlog WHERE id=?", (bid,)).fetchone()
    assert dict(row) == {"status": "open", "last_result": "human_reopened"}


def test_backlog_reopen_rejects_from_non_terminal_status(commands):
    """検収 B3 (2026-08-22): §4.3 の「done/rejected → open のみ」制約を
    commands.py 側の遷移ガードで強制する (反転 — 旧テストはガード不在を
    assert していた)。`selected` (Mission 実行中の行) から reopen を打つと
    `open` に落ち、別 Mission の `select_for_mission` CAS が成功しうる
    (§4 が挙げる二重承認申請への到達経路)。ガードは拒否メッセージを返し、
    status/last_result を不変に保つこと。"""
    cmds, conn, _ = commands
    bid = backlog.add(conn, idea="test idea 3", source="user",
                      now=datetime(2026, 8, 22))
    ok = backlog.select_for_mission(conn, bid, now=datetime(2026, 8, 22),
                                    commit=True)
    assert ok
    row_before = dict(conn.execute(
        "SELECT status, last_result FROM improvement_backlog WHERE id=?", (bid,)
    ).fetchone())
    assert row_before["status"] == "selected"

    out = cmds.dispatch(f"backlog reopen {bid}")

    assert "selected" in out
    row_after = dict(conn.execute(
        "SELECT status, last_result FROM improvement_backlog WHERE id=?", (bid,)
    ).fetchone())
    assert row_after["status"] == "selected"
    assert row_after["last_result"] == row_before["last_result"]


def test_backlog_reject_rejects_from_non_terminal_status(commands):
    """検収 B3: reject 側の同型テスト。`selected` からの reject を拒否し
    status/last_result を不変に保つ (§4.3: reject は open|observation
    からのみ)。"""
    cmds, conn, _ = commands
    bid = backlog.add(conn, idea="test idea 4", source="user",
                      now=datetime(2026, 8, 22))
    ok = backlog.select_for_mission(conn, bid, now=datetime(2026, 8, 22),
                                    commit=True)
    assert ok
    row_before = dict(conn.execute(
        "SELECT status, last_result FROM improvement_backlog WHERE id=?", (bid,)
    ).fetchone())
    assert row_before["status"] == "selected"

    out = cmds.dispatch(f"backlog reject {bid}")

    assert "selected" in out
    row_after = dict(conn.execute(
        "SELECT status, last_result FROM improvement_backlog WHERE id=?", (bid,)
    ).fetchone())
    assert row_after["status"] == "selected"
    assert row_after["last_result"] == row_before["last_result"]


def test_backlog_reject_unknown_id_returns_not_found(commands):
    """検収 M-e: 存在しない id への reject/reopen が成功メッセージを返す
    (rowcount を見ない fail-open) のを閉じる。"""
    cmds, _, _ = commands
    out = cmds.dispatch("backlog reject 99999")
    assert "存在しません" in out


def test_backlog_reopen_unknown_id_returns_not_found(commands):
    cmds, _, _ = commands
    out = cmds.dispatch("backlog reopen 99999")
    assert "存在しません" in out


def test_policy_add_appends_to_directives_file(commands):
    cmds, _, root = commands
    cmds._policy_path = root / "policy" / "directives.md"  # 実装時は
                                                             # コンストラクタ
                                                             # 引数化する
                                                             # (下記申し送り)
    out = cmds.dispatch("policy add 新規指針テキスト")
    assert "新規指針テキスト" in cmds._policy_path.read_text(encoding="utf-8")


def test_policy_add_fallback_records_a_managed_policy_and_activity(commands):
    cmds, conn, root = commands
    cmds._policy_path = root / "policy" / "directives.md"

    assert cmds.dispatch("policy add fallback の方針") == "policy に追記しました"

    assert [row["directive"] for row in conn.execute("SELECT directive FROM ops_policies")] == ["fallback の方針"]
    assert inspect_policy_file(conn, cmds._policy_path).status == "ok"
    log = (root / "logs" / "activity.log").read_text(encoding="utf-8")
    assert log.count("\tpolicy_added\t") == 1


def test_policy_add_fallback_reports_insert_failure(commands, monkeypatch):
    cmds, conn, root = commands
    cmds._policy_path = root / "policy" / "directives.md"

    def fail_insert(conn, text, *, request_id, now):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(commands_module, "insert_policy", fail_insert)

    assert cmds.dispatch("policy add fallback の方針") == "policy を書けませんでした (OperationalError: database is locked)"
    assert conn.execute("SELECT COUNT(*) FROM ops_policies").fetchone()[0] == 0
    assert not (root / "logs" / "activity.log").exists()


def test_policy_add_fallback_reports_projection_failure(commands, monkeypatch):
    cmds, conn, root = commands
    cmds._policy_path = root / "policy" / "directives.md"

    real_reconcile = commands_module.reconcile_policy_file
    calls = []

    def fail_second_reconcile(conn, path):
        calls.append(path)
        if len(calls) == 1:
            return real_reconcile(conn, path)
        raise OSError("read-only")

    monkeypatch.setattr(commands_module, "reconcile_policy_file", fail_second_reconcile)

    assert cmds.dispatch("policy add fallback の方針") == (
        "policy は記録しましたが policy/directives.md へ反映できませんでした "
        "(OSError: read-only)。afx の次回起動時に反映されます。")
    assert conn.execute("SELECT COUNT(*) FROM ops_policies").fetchone()[0] == 1
    assert not (root / "logs" / "activity.log").exists()


def test_append_policy_directive_is_not_exported():
    assert not hasattr(commands_module, "append_policy_directive")


def test_policy_add_fallback_stops_on_malformed_projection_before_insert(commands):
    cmds, conn, root = commands
    cmds._policy_path = root / "policy" / "directives.md"
    cmds._policy_path.parent.mkdir(parents=True, exist_ok=True)
    cmds._policy_path.write_text("<!-- afx:managed-policy id=1 -->\n- 孤立\n", encoding="utf-8")

    out = cmds.dispatch("policy add 新しい方針")

    assert out.startswith("policy を書けませんでした (")
    assert conn.execute("SELECT COUNT(*) FROM ops_policies").fetchone()[0] == 0


@pytest.mark.parametrize("text", ["x" * 4001, "   "])
def test_policy_add_fallback_rejects_oversized_body_without_row(commands, text):
    cmds, conn, root = commands
    cmds._policy_path = root / "policy" / "directives.md"

    out = cmds.dispatch(f"policy add {text}")

    if text.strip():
        assert out.startswith("policy を書けませんでした (ValueError: ")
        assert conn.execute("SELECT COUNT(*) FROM ops_policies").fetchone()[0] == 0
    else:
        assert out.startswith("usage: policy add")


def test_policy_add_fallback_activity_failure_is_first_sentence_with_row_and_file(commands, monkeypatch):
    cmds, conn, root = commands
    cmds._policy_path = root / "policy" / "directives.md"

    def fail_write(self, *args, **kwargs):
        raise OSError("log full")

    monkeypatch.setattr(ActivityLog, "write", fail_write)

    assert cmds.dispatch("policy add 活動ログが落ちる方針") == "policy を書けませんでした (OSError: log full)"
    assert conn.execute("SELECT COUNT(*) FROM ops_policies").fetchone()[0] == 1
    assert inspect_policy_file(conn, cmds._policy_path).status == "ok"


def test_policy_add_fallback_reason_is_one_line_and_at_most_120_chars(commands, monkeypatch):
    cmds, conn, root = commands
    cmds._policy_path = root / "policy" / "directives.md"

    def fail_insert(conn, text, *, request_id, now):
        raise sqlite3.OperationalError("line one\n\n  line two " + "y" * 300)

    monkeypatch.setattr(commands_module, "insert_policy", fail_insert)

    out = cmds.dispatch("policy add 方針")
    reason = out[len("policy を書けませんでした ("):-1]
    assert "\n" not in out and len(reason) == 120
    assert reason.startswith("OperationalError: line one line two ")


@pytest.mark.parametrize("text", ["x" * 4001, "   "])
def test_add_policy_directive_checks_the_body_before_any_reconcile(tmp_path, monkeypatch, text):
    calls = []
    monkeypatch.setattr(commands_module, "reconcile_policy_file", lambda *a, **k: calls.append(a))

    with pytest.raises(ValueError):
        commands_module.add_policy_directive(None, tmp_path / "policy" / "directives.md", None, text, None)

    assert calls == []
    assert not (tmp_path / "policy").exists()


def test_policy_text_limit_is_one_constant_shared_by_shell_and_api():
    from agentic_fx import policy_projection
    from agentic_fx.ops import service as ops_service_module

    assert commands_module.POLICY_TEXT_LIMIT is policy_projection.POLICY_TEXT_LIMIT
    assert ops_service_module.POLICY_TEXT_LIMIT is policy_projection.POLICY_TEXT_LIMIT


def test_improve_command_says_why_the_closed_intake_refused(commands):
    cmds, _conn, _root = commands

    class _Closed:
        def submit_manual(self):
            raise ImproveIntakeClosed()

    cmds.improve_supervisor = _Closed()

    assert cmds.dispatch("improve") == "設定の反映で再起動するため、improve を始められません"


@pytest.mark.parametrize("code, reply", [
    ("settings_restart", "設定の反映で再起動するため、improve を始められません"),
    ("improve_running", None),
])
def test_improve_through_the_service_says_why_it_was_refused(commands, code, reply):
    from agentic_fx.ops.contracts import ErrorCode, OpsError

    cmds, _conn, _root = commands

    class _Refusing:
        def improve(self, *_args):
            raise OpsError(ErrorCode(code))

    cmds.improve_supervisor, cmds.ops_service = object(), _Refusing()
    said = cmds.dispatch("improve")
    assert "受理しました" not in said
    assert reply is None or said == reply
