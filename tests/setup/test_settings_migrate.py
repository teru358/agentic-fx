from pathlib import Path

import pytest
import yaml

from agentic_fx.setup.settings_migrate import (
    CURRENT_SCHEMA_VERSION, _migrate_two_to_three, _migrate_zero_to_one,
    classify_schema_version, migrate)


ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "config" / "settings.yaml.example"
FIXTURES = ROOT / "tests" / "fixtures" / "settings_examples"
PLUGIN_LOCK_LINE = ("  plugin_lock_timeout_sec: 2      "
                    "# signal producer / OPEN の plugin name lock 待機上限 (秒)\n")
RECONCILE_LOCK_LINE = ("  reconcile_lock_timeout_sec: 30  "
                       "# 起動時 deploy reconcile 全体の plugin name lock 待機上限 (秒)\n")


def without_lock_lines(text: str) -> str:
    return text.replace(PLUGIN_LOCK_LINE, "", 1).replace(RECONCILE_LOCK_LINE, "", 1)


def without_retired_lines(text: str) -> str:
    import re
    patterns = (
        r"^  trade_interval_min:.*(?:\r?\n|$)", r"^  host:.*(?:\r?\n|$)",
        r"^  port:.*(?:\r?\n|$)", r"^  cleanup_hours:.*(?:\r?\n|$)",
        r"^  max_gap_pct:.*(?:\r?\n|$)",
        r"^  max_new_backlog_per_mission:.*(?:\r?\n|$)",
        r"^  shutdown_join_timeout_sec:.*(?:\r?\n|$)",
        r"^  baseline_gate:.*(?:\r?\n|$)",
        r"^  indicator_duplicate_mode:.*(?:\r?\n|$)",
        r"^  archive_max_missions:.*(?:\r?\n|$)",
        r"^  outage:\r?(?:\n|$)",
        r"^    (?:flat_stall_max_sec|ready_confirm_ticks|auto_resume_when_flat):.*(?:\r?\n|$)",
    )
    for pattern in patterns:
        text = re.sub(pattern, "", text, flags=re.M)
    text = re.sub(r"^news:\r?\n", "", text, flags=re.M)
    text = re.sub(r"^  (?:yfinance|twelvedata):.*bridge_url:.*\r?\n", "", text, flags=re.M)
    return text


def test_version_zero_migration_inserts_only_schema_version_line():
    old = (FIXTURES / "v0.yaml").read_text(encoding="utf-8")

    result = migrate(old)

    assert result.ok
    assert result.text is not None
    assert "schema_version: 11" in result.text
    assert yaml.safe_load(result.text)["schema_version"] == 11


def test_version_zero_migration_inserts_the_exact_line_before_display_timezone():
    old = (FIXTURES / "v0.yaml").read_text(encoding="utf-8")
    result = migrate(old)
    assert result.ok
    assert result.text is not None
    assert result.text.index("schema_version: 11  # settings の版。`afx init` が移行する\n") < \
        result.text.index("display_timezone: Asia/Tokyo")


def test_version_zero_to_one_migration_remains_available_for_the_chain():
    old = (FIXTURES / "v0.yaml").read_text(encoding="utf-8")

    result = _migrate_zero_to_one(old)

    assert result.ok
    assert result.text is not None
    assert result.text.replace(
        "schema_version: 1  # settings の版。`afx init` が移行する\n", "",
    ) == old


def test_newer_schema_is_left_unchanged_with_update_guidance():
    text = EXAMPLE.read_text(encoding="utf-8").replace("schema_version: 11", "schema_version: 12")

    result = migrate(text)

    assert not result.ok
    assert result.text is None
    assert "更新" in result.reason


@pytest.mark.parametrize(("text", "expected"), [
    ("schema_version: 11\n", "match"),
    ("schema_version: 9\n", "old"),
    ("schema_version: 8\n", "old"),
    ("schema_version: 7\n", "old"),
    ("schema_version: 5\n", "old"),
    ("schema_version: 99\n", "new"),
    ("schema_version: nope\n", "unreadable"),
    ("x: [\n", "unreadable"),
])
def test_schema_version_classification(text, expected):
    assert classify_schema_version(text)[0] == expected


@pytest.mark.parametrize(("section", "key"), [
    ("schedule", "trade_interval_min"), ("api", "host"), ("api", "port"),
    ("datafeed.yfinance", "bridge_url"), ("datafeed.twelvedata", "bridge_url"),
    ("news", "cleanup_hours"), ("analysis", "max_gap_pct"),
    ("improve", "max_new_backlog_per_mission"),
    ("worker", "shutdown_join_timeout_sec"),
    ("improve", "indicator_duplicate_mode"), ("improve", "baseline_gate"),
])
def test_v6_migration_removes_each_retired_path(section, key):
    original = (FIXTURES / "v6.yaml").read_text(encoding="utf-8")
    path = section.split(".")
    raw = yaml.safe_load(original)
    target = raw
    for part in path:
        target = target.setdefault(part, {})
    target[key] = 60 if key == "trade_interval_min" else (30 if key in {"port", "cleanup_hours", "max_gap_pct", "max_new_backlog_per_mission", "shutdown_join_timeout_sec"} else "x")
    original = yaml.safe_dump(raw, sort_keys=False)
    result = migrate(original)
    assert result.ok, result.reason
    parsed = yaml.safe_load(result.text)
    target = parsed
    if section == "news":
        assert "news" not in parsed
    else:
        for part in path:
            target = target[part]
        assert key not in target


def test_v6_flow_bridge_removal_and_api_retains_other_entries():
    from agentic_fx.setup.settings_migrate import _remove_retired_paths
    text = (FIXTURES / "v6.yaml").read_text(encoding="utf-8")
    text = text.replace("  yfinance:   {enabled: true}",
                        '  yfinance:   {enabled: true, bridge_url: "http://old"}')
    text = text.replace("api:\n", "api:\n  host: localhost\n  port: 8080\n", 1)
    result = _remove_retired_paths(text)
    assert result.ok, result.reason
    assert 'yfinance:   {enabled: true}' in result.text
    assert "  host:" not in result.text and "  port:" not in result.text
    assert "  max_connections: 4" in result.text


def test_v6_flow_api_removes_both_retired_entries_from_the_same_line():
    from agentic_fx.setup.settings_migrate import _remove_retired_paths
    original = (FIXTURES / "v6.yaml").read_text(encoding="utf-8")
    lines = original.splitlines(keepends=True)
    api_line = next(i for i, line in enumerate(lines) if line.startswith("api:"))
    api_end = next(i for i in range(api_line + 1, len(lines))
                   if lines[i].strip() and not lines[i].startswith((" ", "\t", "#")))
    api = yaml.safe_load(original)["api"]
    api.update(host="localhost", port=8812)
    flow = yaml.safe_dump(api, default_flow_style=True, sort_keys=False, width=10000).strip()
    lines[api_line:api_end] = [f"api: {flow}\n"]
    text = "".join(lines)

    result = _remove_retired_paths(text)

    assert result.ok, result.reason
    api_result = next(line for line in result.text.splitlines() if line.startswith("api:"))
    assert "host:" not in api_result and "port:" not in api_result
    assert "enabled: true" in api_result and "socket_path: data/run/api.sock" in api_result
    assert "max_connections: 4" in api_result


def test_v6_trade_interval_only_schedule_and_news_safety():
    from agentic_fx.setup.settings_migrate import _remove_retired_paths
    text = (FIXTURES / "v6.yaml").read_text(encoding="utf-8")
    text = text.replace("schedule:\n", "schedule:\n  trade_interval_min: 60\n", 1)
    result = _remove_retired_paths(text)
    assert result.ok, result.reason
    assert "schedule:\n  improve:" in result.text
    assert "trade_interval_min:" not in result.text
    with_news = text.replace("news:\n  cleanup_hours: 48",
                             "news:\n  cleanup_hours: 48\n  keep_days: 3")
    refused = _remove_retired_paths(with_news)
    assert not refused.ok and refused.text is None
    assert "手で編集" in refused.reason


@pytest.mark.parametrize("ending", ["\r\n", ""])
def test_v6_removal_preserves_crlf_and_missing_final_newline(ending):
    from agentic_fx.setup.settings_migrate import _remove_retired_paths
    text = (FIXTURES / "v6.yaml").read_text(encoding="utf-8").replace("\n", "\r\n")
    text = text.rstrip("\r\n") + ending
    result = _remove_retired_paths(text)
    assert result.ok, result.reason
    assert result.text.endswith(ending)


def test_v6_removal_refuses_anchors_aliases_and_multiline_flow_parents_without_editing():
    from agentic_fx.setup.settings_migrate import _remove_retired_paths
    base = (FIXTURES / "v6.yaml").read_text(encoding="utf-8")
    for edited in (base.replace("pairs: [USDJPY]", "pairs: &pairs [USDJPY]", 1),
                   base.replace("  yfinance:   {enabled: true}",
                                "  yfinance: {\n    enabled: true,\n    bridge_url: x\n  }", 1)):
        result = _remove_retired_paths(edited)
        assert not result.ok and result.text is None


def test_migration_rejects_unknown_top_level_shape_without_editing():
    old = (FIXTURES / "v0.yaml").read_text(encoding="utf-8").replace(
        "display_timezone: Asia/Tokyo", "display_timezone: >\n  Asia/Tokyo",
    )

    result = migrate(old)

    assert not result.ok
    assert result.text is None
    assert "手で編集してください" in result.reason


ADDED_BY_OLDER_STEPS = ("schema_version:", "plugin_lock_timeout_sec:", "reconcile_lock_timeout_sec:")


def assert_only_allowed_changes(original: str, result: str) -> None:
    """Result == original minus retired keys, marker set to 11, plus lines older steps add."""
    import difflib
    import re
    expected = re.sub(r"(?m)^(schema_version:[ \t]*)\d+", r"\g<1>11", without_retired_lines(original))
    expected = expected.replace(
        "# plugins/_archive の保持上限 (bytes、既定 200MB)",
        "# plugins/_archive の総量の警告の目安 (bytes、既定 200MB)。起動時に数え、超えたら警告するだけで写しは消さない")
    old, new = expected.splitlines(keepends=True), result.splitlines(keepends=True)
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        assert tag == "insert", (tag, old[i1:i2], new[j1:j2])
        assert all(line.strip().startswith(ADDED_BY_OLDER_STEPS) for line in new[j1:j2]), new[j1:j2]


def test_every_schema_fixture_exists_and_migrates_without_changing_existing_lines():
    expected = {f"v{version}.yaml" for version in range(CURRENT_SCHEMA_VERSION + 1)}
    assert {path.name for path in FIXTURES.glob("v*.yaml")} == expected

    for fixture in sorted(FIXTURES.glob("v*.yaml")):
        original = fixture.read_text(encoding="utf-8")
        result = migrate(original)
        assert result.ok, (fixture.name, result.reason)
        assert result.text is not None
        assert yaml.safe_load(result.text)["schema_version"] == 11
        assert "schedule.trade_interval_min" not in result.text
        assert "cleanup_hours:" not in result.text
        if fixture.name == "v11.yaml":
            assert result.text == original
        else:
            assert_only_allowed_changes(original, result.text)


def test_every_older_fixture_keeps_the_remaining_bytes_under_crlf():
    for fixture in sorted(FIXTURES.glob("v[0-6].yaml")):
        original = fixture.read_text(encoding="utf-8").replace("\n", "\r\n")
        result = migrate(original)
        assert result.ok, (fixture.name, result.reason)
        retained = [line for line in result.text.splitlines(keepends=True)
                    if not line.strip().startswith(ADDED_BY_OLDER_STEPS)]
        assert all(line.endswith("\r\n") for line in retained), fixture.name
        assert_only_allowed_changes(original, result.text)


def _replace_section(text: str, name: str, block: str) -> str:
    lines = text.splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines) if line.startswith(name + ":"))
    end = next((i for i in range(start + 1, len(lines))
                if lines[i].strip() and not lines[i].startswith((" ", "#"))), len(lines))
    return "".join(lines[:start]) + block + "".join(lines[end:])


def _v6_with(api_block: str, extra_top: str = "") -> str:
    text = (FIXTURES / "v6.yaml").read_text(encoding="utf-8")
    return _replace_section(text, "api", extra_top + api_block)


def test_multiline_retired_value_is_removed_with_its_continuation_lines():
    old = _v6_with("api:\n  socket_path: data/run/api.sock\n  host: >\n    localhost\n  port: 8812\n")

    result = migrate(old)

    assert result.ok, result.reason
    loaded = yaml.safe_load(result.text)
    assert loaded["api"] == {"socket_path": "data/run/api.sock"}
    assert "    localhost\n" not in result.text


def test_multiline_plain_and_quoted_retired_values_leave_other_values_unchanged():
    for value in ("host: a\n    b\n", 'host: "a\n    b"\n', "host: |\n    a\n    b\n"):
        old = _v6_with("api:\n  socket_path: data/run/api.sock\n  " + value + "  max_connections: 4\n")
        result = migrate(old)
        assert result.ok, (value, result.reason)
        api = yaml.safe_load(result.text)["api"]
        assert api == {"socket_path": "data/run/api.sock", "max_connections": 4}


def test_flow_news_with_only_cleanup_hours_is_removed_whole():
    for news in ("news: {cleanup_hours: 48}\n", "news:\n  cleanup_hours: 48\n"):
        old = _replace_section((FIXTURES / "v6.yaml").read_text(encoding="utf-8"), "news", news)
        result = migrate(old)
        assert result.ok, (news, result.reason)
        assert "news" not in yaml.safe_load(result.text)


def test_flow_news_with_another_key_is_refused_without_editing():
    old = _replace_section((FIXTURES / "v6.yaml").read_text(encoding="utf-8"), "news",
                           "news: {cleanup_hours: 48, other: 1}\n")

    result = migrate(old)

    assert not result.ok and result.text is None


def test_sections_left_without_entries_stay_empty_mappings_not_null():
    old = _v6_with("api:\n  host: localhost  # old\n  port: 8812\n")
    result = migrate(old)
    assert result.ok, result.reason
    loaded = yaml.safe_load(result.text)
    assert loaded["api"] == {}
    assert "api: {}" in result.text
    assert yaml.safe_load(result.text)["schema_version"] == 11


def test_worker_with_only_a_retired_key_becomes_an_empty_mapping():
    old = _replace_section((FIXTURES / "v6.yaml").read_text(encoding="utf-8"), "worker",
                           "worker:\n  shutdown_join_timeout_sec: 30\n")

    result = migrate(old)

    assert result.ok, result.reason
    assert yaml.safe_load(result.text)["worker"] == {}


def test_removal_that_would_change_another_value_is_refused_by_the_meaning_check(monkeypatch):
    from agentic_fx.setup import settings_migrate
    original = settings_migrate._entry_edit

    def too_wide(text, parent, key, value):
        span = original(text, parent, key, value)
        return None if span is None else (span[0], span[1] + 12)

    monkeypatch.setattr(settings_migrate, "_entry_edit", too_wide)

    result = migrate((FIXTURES / "v6.yaml").read_text(encoding="utf-8"))

    assert not result.ok and result.text is None


def test_fixtures_are_tied_to_current_example_bytes_and_schema_version():
    example = EXAMPLE.read_text(encoding="utf-8")
    current = yaml.safe_load(example)["schema_version"]
    assert CURRENT_SCHEMA_VERSION == current
    assert (FIXTURES / f"v{current}.yaml").read_bytes() == EXAMPLE.read_bytes()


def test_v4_watch_symbol_overlap_is_a_migration_error_without_editing():
    old = (FIXTURES / "v4.yaml").read_text(encoding="utf-8").replace(
        "watch_symbols: []", "watch_symbols: [USDJPY]", 1)

    result = migrate(old)

    assert not result.ok
    assert result.text is None
    assert result.reason == "watch_symbols_overlap"


def test_v4_duplicate_watch_symbol_is_a_migration_error_without_editing():
    old = (FIXTURES / "v4.yaml").read_text(encoding="utf-8").replace(
        "watch_symbols: []", "watch_symbols: [JP225, JP225]", 1)

    result = migrate(old)

    assert not result.ok
    assert result.text is None
    assert result.reason == "watch_symbols_duplicate"


def test_v4_non_mt5_watch_symbols_have_a_fixed_migration_error_and_guidance():
    old = (FIXTURES / "v4.yaml").read_text(encoding="utf-8").replace(
        "watch_symbols: []", "watch_symbols: [JP225]", 1)

    result = migrate(old)

    assert not result.ok
    assert result.text is None
    assert result.reason == (
        "watch_symbols_require_mt5_primary: datafeed.primary を mt5 にしてから "
        "afx init を再実行してください。")


def test_watch_symbols_require_mt5_are_disjoint_and_have_a_32_utf8_byte_limit():
    from agentic_fx.config import Settings
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["datafeed"]["watch_symbols"] = ["JP225"]
    with pytest.raises(ValueError, match="watch_symbols_require_mt5_primary"):
        Settings.model_validate(raw)

    raw["datafeed"]["primary"] = "mt5"
    raw["datafeed"]["yfinance"]["enabled"] = False
    raw["datafeed"]["mt5"]["enabled"] = True
    raw["datafeed"]["watch_symbols"] = ["あ" * 10, "a" * 32]
    assert Settings.model_validate(raw).datafeed.watch_symbols == ["あ" * 10, "a" * 32]
    raw["datafeed"]["watch_symbols"] = ["あ" * 11]
    with pytest.raises(ValueError, match="watch_symbol_too_long"):
        Settings.model_validate(raw)


def test_version_one_migration_changes_only_the_schema_version_line():
    old = (FIXTURES / "v1.yaml").read_text(encoding="utf-8")

    result = migrate(old)

    assert result.ok
    assert result.text is not None
    assert yaml.safe_load(result.text)["schema_version"] == 11
    assert "enabled: false              # 改善 worker" in result.text


def test_version_zero_migrates_through_version_one_to_version_two():
    old = (FIXTURES / "v0.yaml").read_text(encoding="utf-8")

    result = migrate(old)

    assert result.ok
    assert yaml.safe_load(result.text)["schema_version"] == 11
    assert PLUGIN_LOCK_LINE in result.text


def test_version_two_migrates_to_the_current_example_by_adding_the_lock_timeout():
    old = (FIXTURES / "v2.yaml").read_text(encoding="utf-8")

    result = migrate(old)

    assert result.ok
    assert yaml.safe_load(result.text)["schema_version"] == 11


def test_version_two_migration_keeps_an_existing_lock_timeout_value():
    old = (FIXTURES / "v2.yaml").read_text(encoding="utf-8").replace(
        "  snapshot_max_age_sec: 10 ", "  plugin_lock_timeout_sec: 7\n  snapshot_max_age_sec: 10 ", 1)

    result = migrate(old)

    assert result.ok
    assert yaml.safe_load(result.text)["schema_version"] == 11
    assert "plugin_lock_timeout_sec: 7" in result.text
    assert RECONCILE_LOCK_LINE in result.text


def test_version_two_migration_without_a_worker_section_changes_only_the_marker():
    lines = (FIXTURES / "v2.yaml").read_text(encoding="utf-8").splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines) if line.startswith("worker:"))
    end = next(i for i in range(start + 1, len(lines)) if lines[i][:1] not in (" ", "\t", "\n", "#"))
    old = "".join(lines[:start] + lines[end:])

    result = migrate(old)

    assert result.ok, result.reason
    assert yaml.safe_load(result.text)["schema_version"] == 11


def test_version_two_migration_without_trailing_newline_keeps_lines_separate():
    lines = (FIXTURES / "v2.yaml").read_text(encoding="utf-8").splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines) if line.startswith("worker:"))
    end = next(i for i in range(start + 1, len(lines)) if lines[i][:1] not in (" ", "\t", "\n", "#"))
    block = lines[start:end]
    while block[-1].strip() == "" or block[-1].lstrip().startswith("#"):
        block.pop()
    old = ("".join(lines[:start] + lines[end:]) + "".join(block)).rstrip("\n")
    assert not old.endswith("\n")

    result = migrate(old)

    assert result.ok, result.reason
    assert result.text.endswith("\n" + PLUGIN_LOCK_LINE + RECONCILE_LOCK_LINE)
    assert yaml.safe_load(result.text)["worker"]["plugin_lock_timeout_sec"] == 2
    assert yaml.safe_load(result.text)["worker"]["reconcile_lock_timeout_sec"] == 30


def test_version_two_marker_does_not_match_a_longer_number():
    result = _migrate_two_to_three("schema_version: 20\nworker:\n  x: 1\n")

    assert not result.ok


def test_version_ten_is_a_noop():
    current = (FIXTURES / "v11.yaml").read_text(encoding="utf-8")

    result = migrate(current)

    assert result.ok
    assert result.text == current


def test_version_three_migration_reaches_current_schema():
    old = (FIXTURES / "v3.yaml").read_text(encoding="utf-8")

    result = migrate(old)

    assert result.ok, result.reason
    assert yaml.safe_load(result.text)["schema_version"] == 11
    # 節が無くても既定 true で読める
    from agentic_fx.config import Settings
    assert Settings.model_validate(yaml.safe_load(result.text)).notify.trade_events is True


def test_ac26_old_yaml_without_notify_section_reads_with_default_true():
    from agentic_fx.config import Settings
    for name in ("v0", "v1", "v2", "v3"):
        raw = yaml.safe_load((FIXTURES / f"{name}.yaml").read_text(encoding="utf-8"))
        assert "notify" not in raw
        migrated = migrate((FIXTURES / f"{name}.yaml").read_text(encoding="utf-8"))
        assert migrated.ok
        assert Settings.model_validate(yaml.safe_load(migrated.text)).notify.trade_events is True


def test_example_is_current_and_validates_with_notify_section():
    from agentic_fx.config import Settings
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    assert raw["schema_version"] == 11 and raw["notify"] == {"trade_events": True, "improve_events": True}
    assert Settings.model_validate(raw).notify.trade_events is True


def test_ac26_notify_trade_events_must_be_a_real_boolean():
    import pytest
    from pydantic import ValidationError
    from agentic_fx.config import Settings
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    for bad in ("yes", "false", 1, 0, None):
        raw["notify"] = {"trade_events": bad}
        with pytest.raises(ValidationError):
            Settings.model_validate(raw)
    raw["notify"] = {"trade_events": False, "extra": 1}
    with pytest.raises(ValidationError):
        Settings.model_validate(raw)


def test_version_three_migration_keeps_crlf_line_endings_byte_for_byte():
    old = (FIXTURES / "v3.yaml").read_text(encoding="utf-8").replace("\n", "\r\n")

    result = migrate(old)

    assert result.ok, result.reason
    assert yaml.safe_load(result.text)["schema_version"] == 11
    assert "\r\n" in result.text


def test_version_three_migration_rejects_an_invalid_notify_value():
    old = (FIXTURES / "v3.yaml").read_text(encoding="utf-8")
    assert old.endswith("\n")

    result = migrate(old + 'notify:\n  trade_events: "yes"\n')

    assert not result.ok


def test_version_three_marker_without_a_comment_migrates_under_crlf():
    import re
    old = re.sub(r"schema_version: 3[^\n]*\n", "schema_version: 3\n",
                 (FIXTURES / "v3.yaml").read_text(encoding="utf-8"), count=1)
    old = old.replace("\n", "\r\n")
    assert "schema_version: 3\r\n" in old

    result = migrate(old)

    assert result.ok, result.reason
    assert yaml.safe_load(result.text)["schema_version"] == 11
    assert "\r\n" in result.text


def _variants(version: int):
    return ("schema_version:  %d\n" % version, "schema_version:   %d  # 版の注記\n" % version)


def test_version_three_marker_with_odd_spacing_is_really_rewritten():
    base = (FIXTURES / "v3.yaml").read_text(encoding="utf-8")
    import re
    for line in _variants(3):
        old = re.sub(r"schema_version: 3[^\n]*\n", lambda m: line, base, count=1)
        assert line in old

        result = migrate(old)

        assert result.ok, result.reason
        assert yaml.safe_load(result.text)["schema_version"] == 11
        assert line.replace("3", "11", 1) in result.text


def test_version_two_marker_with_odd_spacing_is_really_rewritten():
    base = (FIXTURES / "v2.yaml").read_text(encoding="utf-8")
    import re
    for line in _variants(2):
        old = re.sub(r"schema_version: 2[^\n]*\n", lambda m: line, base, count=1)
        assert line in old

        result = _migrate_two_to_three(old)

        assert result.ok, result.reason
        assert yaml.safe_load(result.text)["schema_version"] == 3
        assert line.replace("2", "3", 1) in result.text


def test_version_five_to_six_changes_only_the_marker_line_and_inserts_no_key():
    from agentic_fx.setup.settings_migrate import _migrate_five_to_six

    old = (FIXTURES / "v5.yaml").read_text(encoding="utf-8")

    result = _migrate_five_to_six(old)

    assert result.ok and result.text is not None
    assert result.text == old.replace("schema_version: 5", "schema_version: 6", 1)
    assert "history_sync" not in result.text
    assert yaml.safe_load(result.text)["schema_version"] == 6


def test_version_six_to_seven_migration_is_idempotent():
    old = (FIXTURES / "v6.yaml").read_text(encoding="utf-8")

    once = migrate(old)
    twice = migrate(once.text)

    assert once.ok and twice.ok
    assert twice.text == once.text
    assert "cleanup_hours:" not in once.text
    assert "trade_interval_min:" not in once.text


def test_every_older_fixture_reaches_the_current_version_without_gaining_history_sync_keys():
    for name in ("v0", "v1", "v2", "v3", "v4", "v5"):
        result = migrate((FIXTURES / f"{name}.yaml").read_text(encoding="utf-8"))
        assert result.ok, (name, result.reason)
        assert yaml.safe_load(result.text)["schema_version"] == 11
        assert "history_sync" not in result.text


def test_marker_with_a_trailing_comment_is_the_only_line_rewritten():
    from agentic_fx.setup.settings_migrate import _migrate_five_to_six

    old = (FIXTURES / "v5.yaml").read_text(encoding="utf-8")
    assert "schema_version: 5  # " in old

    result = _migrate_five_to_six(old)

    assert result.text.splitlines(keepends=True)[1] == \
        "schema_version: 6  # [init] settings の版。`afx init` が移行する\n"


def test_missing_marker_is_a_failure_without_editing():
    from agentic_fx.setup.settings_migrate import _migrate_five_to_six

    result = _migrate_five_to_six("pairs: [USDJPY]\n")

    assert not result.ok and result.text is None


def test_history_sync_defaults_apply_when_the_keys_are_absent_and_bounds_are_enforced():
    from pydantic import ValidationError

    from agentic_fx.config import HistorySyncSettings, Settings

    raw = yaml.safe_load(migrate((FIXTURES / "v5.yaml").read_text(encoding="utf-8")).text)
    assert "history_sync" not in raw["backtest"]
    settings = Settings.model_validate(raw)
    assert settings.backtest.history_sync.auto_enabled is True
    assert settings.backtest.history_sync.lookback_days == 7
    for days in (1, 32, 0, -3):
        with pytest.raises(ValidationError):
            HistorySyncSettings(lookback_days=days)
    for days in (2, 31):
        assert HistorySyncSettings(lookback_days=days).lookback_days == days
    with pytest.raises(ValidationError):
        HistorySyncSettings(unknown_key=1)


def test_example_states_the_history_sync_defaults():
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    assert raw["backtest"]["history_sync"] == {"auto_enabled": True, "lookback_days": 7}


@pytest.mark.parametrize('version', [0, 2, 3, 4, 5])
def test_migration_validation_never_exposes_secret_input(version):
    canary = 'secret' + '87'
    marker = '' if version == 0 else f'schema_version: {version}\n'
    text = ('display_timezone: Asia/Tokyo\n' + marker +
            'datafeed:\n  mt5:\n    history_executor_url: https://user:' + canary + '@host/x\n')
    result = migrate(text)
    assert not result.ok
    assert 'primary_source_required' in result.reason
    assert canary not in result.reason
    assert canary[:8] not in result.reason


def test_migrate_uses_the_given_validator_and_not_the_environment(monkeypatch):
    monkeypatch.delenv("TWELVEDATA_API_KEY", raising=False)
    text = (FIXTURES / "v11.yaml").read_text(encoding="utf-8").replace(
        "twelvedata: {enabled: false}", "twelvedata: {enabled: true}", 1).replace(
        "  # primary: yfinance", "  primary: twelvedata", 1).replace(
        "yfinance:   {enabled: true}", "yfinance:   {enabled: false}", 1)
    assert not migrate(text).ok
    calls = []
    result = migrate(text, validate=calls.append)
    assert result.ok and result.text == text and calls == [text]


@pytest.mark.parametrize("text", ["", "\n", "# comment only\n", "---\n"])
def test_empty_or_comment_only_settings_is_unreadable_not_old(text):
    state, reason = classify_schema_version(text)

    assert state == "unreadable" and reason
    assert not migrate(text).ok


def _without_outage_block(text: str) -> str:
    """版 8→9 が外す 4 行を除いた文書。"""
    lines = text.splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines) if line.rstrip("\r\n") == "  outage:")
    del lines[start:start + 4]
    return "".join(lines)


def _v6_plus(extra: str) -> str:
    return (FIXTURES / "v6.yaml").read_text(encoding="utf-8") + extra


def test_v6_migration_accepts_an_ampersand_inside_a_quoted_value():
    text = _v6_plus('m: "x &y"\nn: \'a, &b\'\n')
    assert "baseline_gate: shadow" in text

    from agentic_fx.setup.settings_migrate import _remove_retired_paths
    result = _remove_retired_paths(text)

    assert result.ok, result.reason
    assert 'm: "x &y"' in result.text and "baseline_gate" not in result.text


def test_v6_migration_accepts_a_multiline_flow_outside_the_retired_keys():
    text = _v6_plus("w:\n  - {a: 1,\n     b: 2}\n")

    from agentic_fx.setup.settings_migrate import _remove_retired_paths
    result = _remove_retired_paths(text)

    assert result.ok, result.reason
    assert "- {a: 1,\n     b: 2}" in result.text and "baseline_gate" not in result.text


def test_v6_migration_refuses_a_real_anchor_with_the_anchor_message():
    result = migrate(_v6_plus("base: &b {a: 1}\n"))

    assert not result.ok and "anchor/alias/merge" in result.reason


def test_v6_migration_refuses_a_multiline_flow_parent_of_a_retired_key_with_its_own_message():
    lines = _v6_plus("").splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines) if line.startswith("api:"))
    end = next(i for i in range(start + 1, len(lines))
               if lines[i].strip() and not lines[i].startswith((" ", "\t", "#")))
    lines[start:end] = ["api: {socket_path: data/run/api.sock,\n  host: localhost}\n"]

    result = migrate("".join(lines))

    assert not result.ok
    assert "複数行の flow 形" in result.reason and "anchor" not in result.reason


def _v7_text() -> str:
    return (FIXTURES / "v7.yaml").read_text(encoding="utf-8")


def test_version_seven_to_eight_removes_only_the_count_cap_line_and_bumps_the_marker():
    old = _v7_text()
    assert "  archive_max_missions: 50       # plugins/_archive の保持上限 (mission 数)\n" in old

    result = migrate(old)

    assert result.ok and result.text is not None
    expected = old.replace(
        "  archive_max_missions: 50       # plugins/_archive の保持上限 (mission 数)\n", "", 1
    ).replace("schema_version: 7", "schema_version: 11", 1).replace(
        "# plugins/_archive の保持上限 (bytes、既定 200MB)",
        "# plugins/_archive の総量の警告の目安 (bytes、既定 200MB)。起動時に数え、超えたら警告するだけで写しは消さない", 1)
    assert result.text == _without_outage_block(expected)
    raw = yaml.safe_load(result.text)
    assert raw["improve"]["archive_max_bytes"] == 209715200
    assert "archive_max_missions" not in raw["improve"]


def test_version_seven_to_eight_keeps_a_customised_byte_limit_and_other_comments():
    old = _v7_text().replace(
        "archive_max_bytes: 209715200   # plugins/_archive の保持上限 (bytes、既定 200MB)",
        "archive_max_bytes: 5000   # 自分の目安", 1).replace(
        "archive_max_missions: 50       # plugins/_archive の保持上限 (mission 数)",
        "archive_max_missions: 7  # 自分で変えた", 1)

    result = migrate(old)

    assert result.ok, result.reason
    assert "archive_max_bytes: 5000   # 自分の目安\n" in result.text
    assert "archive_max_missions" not in result.text and "自分で変えた" not in result.text
    assert "  baseline_replay_wall_clock_max_sec: 300  # 配備中の版の再生" in result.text


def test_version_seven_to_eight_replaces_only_the_exact_default_byte_comment():
    default = ("archive_max_bytes: 209715200   # plugins/_archive の保持上限 (bytes、既定 200MB)")
    new_comment = "# plugins/_archive の総量の警告の目安 (bytes、既定 200MB)。起動時に数え、超えたら警告するだけで写しは消さない"
    replaced = migrate(_v7_text())
    assert replaced.ok and f"archive_max_bytes: 209715200   {new_comment}\n" in replaced.text
    assert "保持上限 (bytes" not in replaced.text

    for custom in ("# plugins/_archive の保持上限 (bytes、既定 200MB) 自分で追記",
                   "# 自分の目安", "# plugins/_archive の保持上限 (bytes)"):
        kept = migrate(_v7_text().replace(default, f"archive_max_bytes: 209715200   {custom}", 1))
        assert kept.ok, kept.reason
        assert f"archive_max_bytes: 209715200   {custom}\n" in kept.text

    value_changed = migrate(_v7_text().replace(
        default, "archive_max_bytes: 5000   # plugins/_archive の保持上限 (bytes、既定 200MB)", 1))
    assert value_changed.ok
    assert f"archive_max_bytes: 5000   {new_comment}\n" in value_changed.text
    assert yaml.safe_load(value_changed.text)["improve"]["archive_max_bytes"] == 5000

    again = migrate(replaced.text)
    assert again.ok and again.text == replaced.text


def test_version_seven_to_eight_leaves_a_same_shaped_line_inside_a_string_value_alone():
    default = "  archive_max_bytes: 209715200   # plugins/_archive の保持上限 (bytes、既定 200MB)"
    lookalike = "      archive_max_bytes: 123   # plugins/_archive の保持上限 (bytes、既定 200MB)"
    old = _v7_text().replace(
        '    user_agent: "agentic-fx/0.2.0 (+https://github.com/teru358/agentic-fx)"\n',
        "    user_agent: |\n" + lookalike + "\n", 1)

    result = migrate(old)

    assert result.ok and result.text is not None
    assert lookalike + "\n" in result.text
    assert default not in result.text
    assert (yaml.safe_load(result.text)["improve"]["research"]["user_agent"]
            == yaml.safe_load(old)["improve"]["research"]["user_agent"])


def test_version_seven_without_the_key_changes_only_the_marker():
    old = _v7_text().replace(
        "  archive_max_missions: 50       # plugins/_archive の保持上限 (mission 数)\n", "", 1
    ).replace("archive_max_bytes: 209715200   # plugins/_archive の保持上限 (bytes、既定 200MB)",
              "archive_max_bytes: 209715200   # 自分の目安", 1)

    result = migrate(old)

    assert result.ok
    assert result.text == _without_outage_block(old.replace("schema_version: 7", "schema_version: 11", 1))


def test_version_seven_to_eight_is_idempotent_and_the_result_is_current():
    once = migrate(_v7_text())
    twice = migrate(once.text)

    assert once.ok and twice.ok and twice.text == once.text
    assert classify_schema_version(once.text)[0] == "match"


def test_version_seven_to_eight_preserves_crlf_and_a_missing_final_newline():
    old = _v7_text().replace("\n", "\r\n").rstrip("\r\n")

    result = migrate(old)

    assert result.ok, result.reason
    assert "\r\n" in result.text and "\n" not in result.text.replace("\r\n", "")
    assert not result.text.endswith("\n")
    assert "archive_max_missions" not in result.text


def test_version_seven_to_eight_removes_the_key_from_a_single_line_flow_mapping():
    from agentic_fx.setup.settings_migrate import _migrate_seven_to_eight
    flow = "schema_version: 7\nimprove: {parallel: 1, archive_max_missions: 50}\n"

    result = _migrate_seven_to_eight(flow, validate=lambda _text: None)

    assert result.ok, result.reason
    assert result.text == "schema_version: 8\nimprove: {parallel: 1}\n"


def test_version_seven_to_eight_refuses_anchors_aliases_and_multiline_flow_without_editing():
    from agentic_fx.setup.settings_migrate import _migrate_seven_to_eight
    anchor = "schema_version: 7\nimprove: &i\n  archive_max_missions: 50\n"
    multiline = "schema_version: 7\nimprove: {parallel: 1,\n  archive_max_missions: 50}\n"
    for text in (anchor, multiline):
        result = _migrate_seven_to_eight(text, validate=lambda _text: None)
        assert not result.ok and result.text is None, text


def test_a_section_left_without_entries_stays_an_empty_mapping_in_the_seven_to_eight_step():
    from agentic_fx.setup.settings_migrate import _migrate_seven_to_eight
    result = _migrate_seven_to_eight(
        "schema_version: 7\nimprove:\n  archive_max_missions: 50\n", validate=lambda _text: None)

    assert result.ok, result.reason
    assert yaml.safe_load(result.text) == {"schema_version": 8, "improve": {}}


def test_the_six_to_seven_step_keeps_the_count_cap_that_version_seven_still_allowed():
    from agentic_fx.setup.settings_migrate import _migrate_six_to_seven
    old = (FIXTURES / "v6.yaml").read_text(encoding="utf-8")

    result = _migrate_six_to_seven(old)

    assert result.ok, result.reason
    assert yaml.safe_load(result.text)["improve"]["archive_max_missions"] == 50
    assert yaml.safe_load(result.text)["schema_version"] == 7


def test_every_older_fixture_reaches_the_current_version_without_the_count_cap_and_keeps_the_byte_limit():
    for version in range(0, 8):
        original = (FIXTURES / f"v{version}.yaml").read_text(encoding="utf-8")
        result = migrate(original)
        assert result.ok, (version, result.reason)
        raw = yaml.safe_load(result.text)
        assert raw["schema_version"] == 11
        assert "archive_max_missions" not in result.text
        assert raw["improve"]["archive_max_bytes"] == 209715200


def test_the_retired_count_cap_is_refused_by_the_current_model():
    from agentic_fx.config import load_settings_text
    text = EXAMPLE.read_text(encoding="utf-8").replace(
        "  archive_max_bytes:", "  archive_max_missions: 50\n  archive_max_bytes:", 1)

    with pytest.raises(Exception):
        load_settings_text(text)


def _v8_text() -> str:
    return (FIXTURES / "v8.yaml").read_text(encoding="utf-8")


def _v9_with_current_marker() -> str:
    text = (FIXTURES / "v9.yaml").read_text(encoding="utf-8")
    return text.replace("schema_version: 9", "schema_version: 11", 1)


_V8_HEAD = "schema_version: 8\n"
_OUTAGE_KEYS = ("flat_stall_max_sec", "ready_confirm_ticks", "auto_resume_when_flat")


def _eight_to_nine(text: str):
    from agentic_fx.setup.settings_migrate import _migrate_eight_to_nine
    return _migrate_eight_to_nine(text, validate=lambda _text: None)


def test_version_eight_fixture_migrates_to_the_version_nine_bytes_with_the_current_marker():
    old = _v8_text()
    assert all(f"    {key}:" in old for key in _OUTAGE_KEYS)

    result = migrate(old)

    assert result.ok, result.reason
    assert result.text == _v9_with_current_marker()
    again = migrate(result.text)
    assert again.ok and again.text == result.text


def test_version_eight_to_nine_keeps_user_comments_and_other_lines():
    old = _v8_text().replace("  outage:\n", "  # 見出しの前の控え\n  outage:  # 見出しの注記\n"
                             "    # 中の控え\n", 1)

    result = migrate(old)

    assert result.ok, result.reason
    expected = _without_outage_block(_v8_text()).replace("schema_version: 8", "schema_version: 11", 1)
    anchor = "  conversion_skew_max_min:"
    expected = expected.replace(anchor, "  # 見出しの前の控え\n  # 見出しの注記\n    # 中の控え\n" + anchor, 1)
    assert result.text == expected


def test_version_eight_to_nine_preserves_crlf_and_a_missing_final_newline():
    old = _v8_text().replace("\n", "\r\n").rstrip("\r\n")

    result = migrate(old)

    assert result.ok, result.reason
    assert "\n" not in result.text.replace("\r\n", "")
    assert not result.text.endswith("\n")
    assert "outage" not in result.text


@pytest.mark.parametrize("block,expected", [
    ("datafeed:\n  outage:\n    ready_confirm_ticks: 5\n  x: 1\n", "datafeed:\n  x: 1\n"),
    ("datafeed:\n  outage: {}\n  x: 1\n", "datafeed:\n  x: 1\n"),
    ("datafeed:\n  outage: {flat_stall_max_sec: 1, ready_confirm_ticks: 2}\n  x: 1\n",
     "datafeed:\n  x: 1\n"),
    ("datafeed: {outage: {ready_confirm_ticks: 2}, x: 1}\n", "datafeed: {x: 1}\n"),
    ("datafeed:\n  outage:\n    auto_resume_when_flat: false\n", "datafeed: {}\n"),
    ("datafeed:\n  x: 1\n  outage:\n    flat_stall_max_sec: 0", "datafeed:\n  x: 1\n"),
    ("datafeed:\n  x: 1\n", "datafeed:\n  x: 1\n"),
])
def test_version_eight_to_nine_removes_the_emptied_outage_heading(block, expected):
    result = _eight_to_nine(_V8_HEAD + block)

    assert result.ok, result.reason
    assert result.text == "schema_version: 9\n" + expected


def test_version_eight_to_nine_does_not_drop_an_unknown_key_under_outage():
    old = _v8_text().replace("  outage:\n", "  outage:\n    mine: 1\n", 1)

    step = _eight_to_nine(old)
    whole = migrate(old)

    assert step.ok and "  outage:\n    mine: 1\n" in step.text
    assert not whole.ok and whole.text is None


def test_version_eight_to_nine_refuses_a_multiline_flow_outage_without_editing():
    result = _eight_to_nine(
        _V8_HEAD + "datafeed:\n  outage: {flat_stall_max_sec: 1,\n    ready_confirm_ticks: 2}\n")

    assert not result.ok and result.text is None


def test_the_seven_to_eight_step_keeps_the_outage_settings_version_eight_allowed():
    from agentic_fx.setup.settings_migrate import _migrate_seven_to_eight

    result = _migrate_seven_to_eight(_v7_text())

    assert result.ok, result.reason
    raw = yaml.safe_load(result.text)
    assert raw["schema_version"] == 8 and set(raw["datafeed"]["outage"]) == set(_OUTAGE_KEYS)


@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_version_nine_to_ten_changes_only_the_marker_and_writes_no_new_item(ending):
    old = (FIXTURES / "v9.yaml").read_text(encoding="utf-8").replace("\n", ending)

    result = migrate(old)

    assert result.ok, result.reason
    assert result.text == old.replace("schema_version: 9", "schema_version: 11", 1)
    assert "day_close_before_min" not in result.text
    from agentic_fx.config import Settings, day_close_before
    rules = Settings.model_validate(yaml.safe_load(result.text)).risk.pair_rules
    assert day_close_before(rules["USDJPY"]).total_seconds() == 15 * 60


@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_version_ten_to_eleven_changes_only_the_marker_and_leaves_the_market_map_empty(ending):
    old = (FIXTURES / "v10.yaml").read_text(encoding="utf-8").replace("\n", ending)

    result = migrate(old)

    assert result.ok, result.reason
    assert result.text == old.replace("schema_version: 10", "schema_version: 11", 1)
    assert "market_map" not in result.text
    from agentic_fx.config import Settings
    assert Settings.model_validate(yaml.safe_load(result.text)).market_map.symbols == {}
