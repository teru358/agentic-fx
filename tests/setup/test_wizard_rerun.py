from __future__ import annotations

import sqlite3
from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agentic_fx.config import load_settings_text
from agentic_fx.core.scheduler import scheduled_period
from agentic_fx.setup.preflight import PreflightFailure
from agentic_fx.setup.settings_edit import edit_settings
from agentic_fx.setup.wizard import run_wizard
from agentic_fx.setup import wizard
from agentic_fx.store import orders
from agentic_fx.store.db import connect

from tests.setup.wizard_support import (
    NOW, ScriptedWizardIO, fresh_responder, make_deps, make_root, snapshot, LOCK_FILES,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "settings_examples"

CONSISTENT = {
    "datafeed.yfinance.enabled": False, "datafeed.mt5.enabled": True, "backtest.eval_source": "mt5",
    "backtest.base_interval": "5m", "api.enabled": True,
}


def installed_root(tmp_path, *, extra=None, mutate=None):
    """既に設定済みの root (コメントと独自の桁揃えを含む)。"""
    root = make_root(tmp_path)
    example = (root / "config" / "settings.yaml.example").read_text()
    result = edit_settings(example, {**CONSISTENT, **(extra or {})})
    assert result.ok, result.reason
    text = result.text.replace("account_currency: JPY         #", "account_currency: JPY               #")
    if mutate:
        text = mutate(text)
    (root / "config" / "settings.yaml").write_text(text)
    return root, text


def line_diff(old: str, new: str):
    old_lines, new_lines = old.splitlines(), new.splitlines()
    assert len(old_lines) == len(new_lines)
    return [(a, b) for a, b in zip(old_lines, new_lines) if a != b]


def test_answering_one_item_in_a_rerun_changes_exactly_that_line(tmp_path):
    root, before = installed_root(tmp_path)
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder(("表示タイムゾーン (例", "UTC")))
    assert run_wizard(root, io, deps) == 0, io.text
    after = (root / "config" / "settings.yaml").read_text()
    diff = line_diff(before, after)
    assert len(diff) == 1 and diff[0][1].startswith("display_timezone: UTC")
    assert diff[0][1].split("#", 1)[1] == diff[0][0].split("#", 1)[1]
    backups = sorted((root / "config").glob("settings.yaml.bak-*"))
    assert len(backups) == 1 and backups[0].read_text() == before
    assert "再実行です" in io.text and io.asked_with("読みました") == []


def test_a_rerun_with_no_changes_writes_the_same_settings_and_no_backup(tmp_path):
    root, before = installed_root(tmp_path)
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder(("afx を常駐サービス", "")))
    assert run_wizard(root, io, deps) == 0, io.text
    assert (root / "config" / "settings.yaml").read_text() == before
    assert list((root / "config").glob("settings.yaml.bak-*")) == []
    assert "[段 9 要約]" in io.text


def test_changing_an_attention_item_needs_a_typed_yes(tmp_path):
    root, before = installed_root(tmp_path)
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder(("口座通貨", "USD"), ("'yes' と打ち込", ("", "y", "yes"))))
    assert run_wizard(root, io, deps) == 0, io.text
    assert len(io.asked_with("'yes' と打ち込")) == 3
    assert "過去の損益と通貨が混ざります" in io.text
    assert "account_currency: USD" in (root / "config" / "settings.yaml").read_text()


def test_without_the_typed_yes_nothing_is_written(tmp_path):
    root, before = installed_root(tmp_path)
    snap = snapshot(root)
    seen = {"yes": 0}
    base = fresh_responder(("口座通貨", "USD"))

    def responder(prompt):
        if "'yes' と打ち込" in prompt:
            seen["yes"] += 1
            if seen["yes"] > 2:
                raise EOFError
            return ""
        return base(prompt)

    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=responder)
    assert run_wizard(root, io, deps) == 1
    after = snapshot(root)
    assert {k: v for k, v in after.items() if k in snap} == snap
    assert set(after) - set(snap) <= LOCK_FILES
    assert (root / "config" / "settings.yaml").read_text() == before


def test_a_duplicate_key_stops_the_rerun_and_names_the_lines(tmp_path):
    root, before = installed_root(tmp_path, mutate=lambda text: text + "display_timezone: UTC\n")
    lines = before.splitlines()
    first_line = next(i for i, line in enumerate(lines, 1) if line.startswith("display_timezone:"))
    duplicate_line = len(lines)
    snap = snapshot(root)
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder(("afx を常駐サービス", ""),
                                                    ("この内容で書き込みます", ("d", "y"))))
    assert run_wizard(root, io, deps) == 1
    assert "display_timezone が 2 回書かれています" in io.text and f"行 {first_line} と {duplicate_line}" in io.text
    assert {k: v for k, v in snapshot(root).items() if k in snap} == snap


def test_a_settings_file_newer_than_this_afx_is_never_modified(tmp_path):
    root, before = installed_root(tmp_path, mutate=lambda t: t.replace("schema_version: 11", "schema_version: 99"))
    snap = snapshot(root)
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder(("この内容で書き込みます", ("d", "y"))))
    assert run_wizard(root, io, deps) == 1
    assert "新しい版" in io.text
    assert {k: v for k, v in snapshot(root).items() if k in snap} == snap


def test_a_shape_the_migration_cannot_place_is_reported_without_writing(tmp_path):
    def unplaceable(text):
        lines = [line for line in text.splitlines() if not line.startswith(("schema_version", "display_timezone"))]
        index = next(i for i, line in enumerate(lines) if line.startswith("account_currency"))
        lines.insert(index + 1, "display_timezone: Asia/Tokyo")
        return "\n".join(lines) + "\n"

    root, before = installed_root(tmp_path, mutate=unplaceable)
    snap = snapshot(root)
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder())
    assert run_wizard(root, io, deps) == 1
    assert "schema_version を入れる位置を決められません" in io.text
    assert {k: v for k, v in snapshot(root).items() if k in snap} == snap


def test_an_old_version_is_migrated_in_the_same_write_and_shown_in_the_summary(tmp_path):
    root = make_root(tmp_path)
    before = (FIXTURES / "v0.yaml").read_text()
    for old, new in (("yfinance:   {enabled: true}", "yfinance:   {enabled: false}"),
                     ("mt5:        {enabled: false,", "mt5:        {enabled: true,"),
                     ('eval_source: "none"', 'eval_source: "mt5"'),
                     ('base_interval: "1m"', 'base_interval: "5m"'),
                     ("  enabled: false              # 改善 worker", "  enabled: true               # 改善 worker")):
        assert old in before, old
        before = before.replace(old, new, 1)
    assert "schema_version" not in before
    (root / "config" / "settings.yaml").write_text(before)
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder(("設定の移行だけ", "n"),
                                                    ("afx を常駐サービス", ""),
                                                    ("この内容で書き込みます", ("d", "y"))))
    assert run_wizard(root, io, deps) == 0, io.text
    after = (root / "config" / "settings.yaml").read_text()
    assert "\nschema_version: 11" in after or after.startswith("schema_version: 11")
    assert "設定の移行で追加・変更・削除する行:" in io.text and "+schema_version: 11" in io.text
    backups = list((root / "config").glob("settings.yaml.bak-*"))
    assert len(backups) == 1 and backups[0].read_text() == before


def test_a_multiline_value_that_cannot_be_edited_stops_without_writing(tmp_path):
    def folded(text):
        return text.replace("pairs: [USDJPY]", "pairs:\n  - USDJPY", 1)

    root, before = installed_root(tmp_path, mutate=folded)
    snap = snapshot(root)
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder(("対象ペア", "EURUSD")))
    assert run_wizard(root, io, deps) == 1
    assert "手で編集してください" in io.text
    assert {k: v for k, v in snapshot(root).items() if k in snap} == snap


def test_a_decision_timeframe_that_cannot_hold_one_judgement_is_explained_and_asked_again(tmp_path):
    root = make_root(tmp_path)
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder(("判断足", ("1m", "4h", "1"))))
    assert run_wizard(root, io, deps) == 0, io.text
    assert "1m: 判断の上限時間より短いため選べません" in io.text
    assert "4h: 保存が 1h に正規化される派生専用の足で判断足にできない" in io.text
    assert "1〜3 の番号で選んでください。" in io.text
    settings = load_settings_text((root / "config" / "settings.yaml").read_text())
    assert settings.datafeed.decision_timeframes == ["15m"]


def test_timeframe_menu_selects_thirty_minutes_by_number_and_lists_every_interval(tmp_path):
    root = make_root(tmp_path)
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder(("判断足", "2")))
    assert run_wizard(root, io, deps) == 0, io.text
    settings = load_settings_text((root / "config" / "settings.yaml").read_text())
    assert settings.datafeed.decision_timeframes == ["30m"]
    for label in ("1m:", "5m:", "1. 15m", "2. 30m", "3. 1h (推奨)", "4h:", "1d:"):
        assert label in io.text


def test_no_selectable_timeframe_returns_to_the_first_question(tmp_path, monkeypatch):
    root = make_root(tmp_path)
    monkeypatch.setattr(wizard, "worker_ceiling", lambda settings: SimpleNamespace(total=3601))
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder(("段 2 からやり直す", "a")))
    assert run_wizard(root, io, deps) == 1, io.text
    assert "判断の上限時間 (3601 秒) が長すぎて選べる足がありません" in io.text


def test_excluded_current_timeframe_uses_the_first_selectable_default(tmp_path, monkeypatch):
    root = make_root(tmp_path)
    monkeypatch.setattr(wizard, "worker_ceiling", lambda settings: SimpleNamespace(total=1800))
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO([""])
    settings = load_settings_text((root / "config" / "settings.yaml.example").read_text())
    start = wizard._Start("fresh", "", settings, None, False, None, True, True, {})
    answers = wizard.Answers("Asia/Tokyo", "JPY", ["USDJPY"], 1_000_000, timeframe="15m")
    wizard._stage5(wizard._Session(root, io, deps), start, answers)
    assert answers.timeframe == "1h"


def _waves(root):
    conn = sqlite3.connect(root / "data" / "agentic.db")
    try:
        return conn.execute("SELECT period_key, expected FROM improve_waves").fetchall()
    finally:
        conn.close()


@pytest.mark.parametrize("now,period,next_text", [
    (datetime(2026, 10, 2, 6, 0, tzinfo=timezone.utc), "2026-W39", "2026-10-03 (土) 03:00 +09:00"),
    (datetime(2026, 10, 2, 18, 0, tzinfo=timezone.utc), "2026-W40", "2026-10-10 (土) 03:00 +09:00"),
    (datetime(2026, 10, 3, 1, 0, tzinfo=timezone.utc), "2026-W40", "2026-10-10 (土) 03:00 +09:00"),
])
def test_waiting_for_the_first_run_marks_exactly_the_period_the_scheduler_would_start(
        tmp_path, now, period, next_text):
    root = make_root(tmp_path)
    deps, *_ = make_deps(tmp_path, now=lambda: now)
    io = ScriptedWizardIO(responder=fresh_responder())
    assert run_wizard(root, io, deps) == 0, io.text
    assert f"次回は {next_text}" in io.text
    assert _waves(root) == [(period, 0)]
    settings = load_settings_text((root / "config" / "settings.yaml").read_text())
    assert scheduled_period(settings, now).period_key == period


def test_starting_right_away_leaves_the_current_period_free_for_the_scheduler(tmp_path):
    root = make_root(tmp_path)
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder(("最初の 1 本", "2")))
    assert run_wizard(root, io, deps) == 0, io.text
    assert _waves(root) == []


def test_the_schedule_is_interpreted_in_the_chosen_display_timezone_across_a_dst_overlap(tmp_path):
    now = datetime(2026, 11, 1, 5, 45, tzinfo=timezone.utc)  # 01:45 EDT on the day 01:30 happens twice
    root = make_root(tmp_path)
    deps, *_ = make_deps(tmp_path, now=lambda: now)
    io = ScriptedWizardIO(responder=fresh_responder(
        ("表示タイムゾーン (例", "America/New_York"), ("改善の時刻", "Sun 01:30")))
    assert run_wizard(root, io, deps) == 0, io.text
    settings = load_settings_text((root / "config" / "settings.yaml").read_text())
    assert settings.display_timezone == "America/New_York" and settings.schedule.improve_at == "Sun 01:30"
    assert _waves(root) == [(scheduled_period(settings, now).period_key, 0)]


def _first_run(tmp_path, **kwargs):
    root = make_root(tmp_path)
    deps, *_ = make_deps(tmp_path, **kwargs)
    assert run_wizard(root, ScriptedWizardIO(responder=fresh_responder()), deps) == 0
    return root


def test_changing_the_decision_timeframe_lists_strategies_whose_timeframe_no_longer_matches(tmp_path):
    meta = SimpleNamespace(name="breakout", kind="strategy", timeframe="1h")
    root = _first_run(tmp_path, deployed_plugins=lambda *_: (meta,))
    deps, *_ = make_deps(tmp_path, deployed_plugins=lambda *_: (meta,))
    io = ScriptedWizardIO(responder=fresh_responder(("判断足", "1"), ("'yes' と打ち込", "yes")))
    assert run_wizard(root, io, deps) == 0, io.text
    assert "食い違い: breakout (足 1h)" in io.text
    assert "signal が静かに効かなくなります" in io.text


def test_open_orders_are_called_out_before_an_attention_item_is_changed(tmp_path):
    root = _first_run(tmp_path)
    conn = connect(root / "data" / "agentic.db")
    orders.insert(conn, pair="USDJPY", direction="buy", entry_type="market", horizon="swing",
                  status="open", now=NOW)
    conn.commit()
    conn.close()
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder(("口座通貨", "USD"), ("'yes' と打ち込", "yes")))
    assert run_wizard(root, io, deps) == 0, io.text
    assert "建玉・未約定が 1 件あります" in io.text


def test_a_question_mark_shows_the_help_for_that_item_and_asks_again(tmp_path):
    root = make_root(tmp_path)
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder(("口座通貨", ("?", ""))))
    assert run_wizard(root, io, deps) == 0, io.text
    assert "後から変えると過去の損益と混ざります" in io.text
    assert len(io.asked_with("口座通貨")) == 2


def test_a_discord_webhook_is_reported_by_name_when_the_old_notification_is_enabled(tmp_path):
    root, _ = installed_root(tmp_path, extra={"discord.enabled": True})
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder())
    assert run_wizard(root, io, deps) == 0, io.text
    assert "DISCORD_WEBHOOK_URL (なし)" in io.text
    assert "discord:" in (root / "config" / "settings.yaml").read_text()
    assert "enabled: true" in (root / "config" / "settings.yaml").read_text()


def test_a_failed_whole_settings_check_sends_the_wizard_back_to_the_timeframe_question(tmp_path, monkeypatch):
    import agentic_fx.setup.wizard as wizard

    calls = {"n": 0}
    real = wizard.service._check_mission_ceilings

    def fail_once(settings, activity):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PreflightFailure("mission_ceiling_violation", "判断足 1h (3600 秒) に対し worker 1 回の上限が足幅以上です")
        return real(settings, activity)

    monkeypatch.setattr(wizard.service, "_check_mission_ceilings", fail_once)
    root = make_root(tmp_path)
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder())
    assert run_wizard(root, io, deps) == 0, io.text
    assert "判断足の段へ戻ります" in io.text
    assert len(io.asked_with("判断足")) == 2 and len(io.asked_with("表示タイムゾーン (例")) == 1
    assert calls["n"] == 2


def test_a_cache_retention_problem_stops_before_anything_is_written(tmp_path, monkeypatch):
    import agentic_fx.setup.wizard as wizard

    def broken(settings):
        raise RuntimeError("cache retention too short")

    monkeypatch.setattr(wizard.service, "_validate_cache_retention", broken)
    root = make_root(tmp_path)
    before = snapshot(root)
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder())
    assert run_wizard(root, io, deps) == 1
    assert "cache retention too short" in io.text and "何も書いていません" in io.text
    after = snapshot(root)
    assert set(after) - set(before) <= LOCK_FILES


@pytest.mark.parametrize("when,zone,expected", [
    (datetime(2026, 11, 6, 18, 0, tzinfo=timezone.utc), "Asia/Tokyo", "2026-11-07 (土) 03:00 +09:00"),
    (datetime(2026, 7, 11, 7, 0, tzinfo=timezone.utc), "America/New_York", "2026-07-11 (土) 03:00 -04:00"),
    (datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc), "America/New_York", "2026-12-12 (土) 03:00 -05:00"),
])
def test_the_scheduled_time_is_shown_with_an_offset_not_an_abbreviation(when, zone, expected):
    from agentic_fx.setup.wizard import _format_occurrence
    assert _format_occurrence(when, zone) == expected


def _migration_only_run(tmp_path, fixture="v3.yaml", *, patch=None):
    root = make_root(tmp_path)
    original = (FIXTURES / fixture).read_text()
    (root / "config" / "settings.yaml").write_text(original)
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=lambda prompt: "")
    if patch:
        patch()
    return root, io, deps, original


def test_migration_only_records_the_real_starting_version_in_the_activity_log(tmp_path):
    from agentic_fx.setup.settings_migrate import CURRENT_SCHEMA_VERSION
    root, io, deps, _ = _migration_only_run(tmp_path, "v3.yaml")

    assert run_wizard(root, io, deps) == 0, io.text

    log = (root / "logs" / "activity.log").read_text()
    assert f"schema_version 3 to {CURRENT_SCHEMA_VERSION}" in log
    assert "schema_version 9 to" not in log


def test_an_interrupt_after_the_settings_replacement_reports_the_migrated_state(tmp_path, monkeypatch):
    class Boom:
        def __init__(self, *args, **kwargs):
            pass

        def write(self, *args, **kwargs):
            raise KeyboardInterrupt

    root, io, deps, original = _migration_only_run(
        tmp_path, "v3.yaml", patch=lambda: monkeypatch.setattr(wizard, "ActivityLog", Boom))

    rc = run_wizard(root, io, deps)

    assert rc != 0
    assert "確定していないので何も変えていません" not in io.text
    assert "設定は移行済みです" in io.text and "backup:" in io.text
    assert (root / "config" / "settings.yaml").read_text() != original
    assert len(list((root / "config").glob("settings.yaml.bak-*"))) == 1


def test_an_interrupt_while_replacing_the_settings_reports_the_write_in_progress(tmp_path, monkeypatch):
    real = wizard.atomic_write_settings
    calls = []

    def second_write_interrupts(path, text):
        calls.append(path)
        if len(calls) == 2:
            raise KeyboardInterrupt
        real(path, text)

    root, io, deps, original = _migration_only_run(
        tmp_path, "v3.yaml",
        patch=lambda: monkeypatch.setattr(wizard, "atomic_write_settings", second_write_interrupts))

    rc = run_wizard(root, io, deps)

    assert rc != 0
    assert "何も変えていません" not in io.text
    assert "設定の移行の書込み中に止まりました" in io.text and "backup:" in io.text
    assert (root / "config" / "settings.yaml").read_text() == original


def test_an_interrupt_before_the_replacement_keeps_the_nothing_changed_message(tmp_path):
    root, io, deps, original = _migration_only_run(tmp_path, "v3.yaml")
    io.responder = lambda prompt: (_ for _ in ()).throw(KeyboardInterrupt) if "この移行を書き込みますか" in prompt else ""

    rc = run_wizard(root, io, deps)

    assert rc != 0
    assert "何も変えていません" in io.text
    assert (root / "config" / "settings.yaml").read_text() == original


def _twelvedata_primary(text):
    return text.replace("twelvedata: {enabled: false}", "twelvedata: {enabled: true}", 1).replace(
        "  # primary: yfinance", "  primary: twelvedata", 1).replace(
        "yfinance:   {enabled: true}", "yfinance:   {enabled: false}", 1)


def test_migration_only_does_not_need_the_twelvedata_key_in_the_shell(tmp_path, monkeypatch):
    monkeypatch.delenv("TWELVEDATA_API_KEY", raising=False)
    root = make_root(tmp_path)
    original = _twelvedata_primary((FIXTURES / "v6.yaml").read_text())
    assert "primary: twelvedata" in original and "twelvedata: {enabled: true}" in original
    (root / "config" / "settings.yaml").write_text(original)
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=lambda prompt: "")

    assert run_wizard(root, io, deps) == 0, io.text

    assert "primary_source_unusable" not in io.text
    assert "\nschema_version: 11" in (root / "config" / "settings.yaml").read_text()


def test_migration_only_backup_keeps_the_original_mode(tmp_path):
    root, io, deps, original = _migration_only_run(tmp_path, "v3.yaml")
    (root / "config" / "settings.yaml").chmod(0o600)

    assert run_wizard(root, io, deps) == 0, io.text

    backups = list((root / "config").glob("settings.yaml.bak-*"))
    assert len(backups) == 1
    assert backups[0].stat().st_mode & 0o777 == 0o600


def test_migration_only_refuses_a_symlinked_settings_without_leaving_a_backup(tmp_path):
    root, io, deps, original = _migration_only_run(tmp_path, "v3.yaml")
    settings = root / "config" / "settings.yaml"
    real = tmp_path / "real-settings.yaml"
    real.write_text(original)
    real.chmod(0o600)
    settings.unlink()
    settings.symlink_to(real)

    run_wizard(root, io, deps)

    assert list((root / "config").glob("settings.yaml.bak-*")) == []
    assert settings.is_symlink() and real.read_text() == original


def test_migration_only_prompt_shows_the_default_marker_once(tmp_path):
    root, io, deps, _ = _migration_only_run(tmp_path, "v3.yaml")

    assert run_wizard(root, io, deps) == 0, io.text

    prompts = io.asked_with("設定の移行だけ行う")
    assert len(prompts) == 1 and prompts[0].count("[Y/n]") == 1


def test_an_activity_log_failure_after_the_replacement_is_reported_as_a_record_failure(tmp_path, monkeypatch):
    class Broken:
        def __init__(self, *args, **kwargs):
            pass

        def write(self, *args, **kwargs):
            raise OSError("disk full")

    root, io, deps, original = _migration_only_run(
        tmp_path, "v3.yaml", patch=lambda: monkeypatch.setattr(wizard, "ActivityLog", Broken))

    rc = run_wizard(root, io, deps)

    assert "設定の移行中に失敗しました" not in io.text
    assert "移行は完了しました" in io.text and "記録に失敗" in io.text
    assert (root / "config" / "settings.yaml").read_text() != original
    assert rc == 0


def test_a_rerun_backup_keeps_the_original_mode(tmp_path):
    root, before = installed_root(tmp_path)
    (root / "config" / "settings.yaml").chmod(0o600)
    deps, *_ = make_deps(tmp_path)
    io = ScriptedWizardIO(responder=fresh_responder(("表示タイムゾーン (例", "UTC")))

    assert run_wizard(root, io, deps) == 0, io.text

    backups = list((root / "config").glob("settings.yaml.bak-*"))
    assert len(backups) == 1 and backups[0].stat().st_mode & 0o777 == 0o600
    assert (root / "config" / "settings.yaml").stat().st_mode & 0o777 == 0o600


def test_migration_does_not_write_a_day_close_value_the_replay_bar_cannot_split(tmp_path):
    root, io, deps, original = _migration_only_run(tmp_path, "v9.yaml")
    changed = original.replace('base_interval: "1m"', 'base_interval: "15m"', 1).replace(
        "assumed_spread_pips: 1.0}", "assumed_spread_pips: 1.0, day_close_before_min: 20}", 1)
    assert 'base_interval: "15m"' in changed and "day_close_before_min: 20" in changed
    path = root / "config" / "settings.yaml"
    path.write_text(changed)

    assert run_wizard(root, io, deps) != 0, io.text

    assert path.read_text() == changed
    assert "day_close_before_min" in io.text
