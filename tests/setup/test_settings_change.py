import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import BaseModel

from agentic_fx.config import Settings, load_settings_text
from agentic_fx.setup.settings_change import (
    _is_secret,
    HIDDEN, HIDDEN_FIELDS, MCP_FIELDS, MISSING, PATH_FIELDS, URL_FIELDS,
    candidate_text, diff_settings, refusal,
)

REPO = Path(__file__).resolve().parents[2]
# 知られた接頭辞の無い token
BARE = "f3a91c07" * 2 + "Bd42e6" * 3
TEXT = (REPO / "tests/fixtures/settings_examples/v11.yaml").read_text()


def settings():
    return load_settings_text(TEXT)


def changed(base, path, value):
    """検証を通さずに 1 項目だけを差し替える。"""
    head, _, rest = path.partition(".")
    if rest:
        value = changed(getattr(base, head), rest, value)
    return base.model_copy(update={head: value})


def reason(old, new):
    return refusal(diff_settings(old, new), current=old, candidate=new, open_pairs=())


def field_of(path):
    model = Settings
    for part in path.split("."):
        field = model.model_fields[part]
        model = field.annotation
    return field


@pytest.mark.parametrize("path", sorted(MCP_FIELDS | PATH_FIELDS | URL_FIELDS))
def test_listed_fields_are_schema_leaves(path):
    annotation = field_of(path).annotation
    assert not (isinstance(annotation, type) and issubclass(annotation, BaseModel))


def test_every_alert_and_notify_leaf_is_allowed():
    for section in ("alert", "notify"):
        model = Settings.model_fields[section].annotation
        assert {f"{section}.{name}" for name in model.model_fields} <= MCP_FIELDS


def test_fields_left_out_of_the_dump_are_all_handled():
    found = set()

    def walk(model, prefix):
        for name, field in model.model_fields.items():
            if field.exclude:
                found.add(prefix + name)
            if isinstance(field.annotation, type) and issubclass(field.annotation, BaseModel):
                walk(field.annotation, f"{prefix}{name}.")

    walk(Settings, "")
    assert found == HIDDEN_FIELDS


def test_candidate_text():
    assert candidate_text(TEXT).text == TEXT
    edited = candidate_text(TEXT, {"runner.trade.model": "another-model"})
    assert load_settings_text(edited.text).runner.trade.model == "another-model"
    refused = candidate_text(TEXT, {"risk.risk_per_trade_pct": 1})
    assert not refused.ok and refused.reason == "not_allowed"


def test_scalar_list_is_shown_as_one_value():
    old = changed(settings(), "pairs", ["EURUSD", "USDJPY"])
    new = changed(old, "pairs", ["USDJPY"])
    [change] = diff_settings(old, new)
    assert (change.path, change.old, change.new, change.financial) == (
        "pairs", ["EURUSD", "USDJPY"], ["USDJPY"], True)


def test_type_only_difference_is_kept():
    old = changed(settings(), "risk.max_positions", 2)
    new = changed(old, "risk.max_positions", 2.0)
    assert [c.path for c in diff_settings(old, new)] == ["risk.max_positions"]
    assert [c.path for c in diff_settings(
        changed(old, "pairs", [1]), changed(old, "pairs", [1.0]))] == ["pairs"]


def test_added_and_removed_entries_are_not_dropped():
    old = settings()
    rules = dict(old.risk.pair_rules)
    rules["NEW"] = next(iter(rules.values()))
    new = changed(old, "risk.pair_rules", rules)
    added = diff_settings(old, new)
    assert added and all(c.path.startswith("risk.pair_rules.NEW.") and c.old is MISSING
                         and c.financial for c in added)
    assert all(c.new is MISSING for c in diff_settings(new, old))
    empty = changed(old, "datafeed.retention", {})
    assert [(c.path, c.new) for c in diff_settings(empty, changed(empty, "datafeed.retention", None))] == [
        ("datafeed.retention", None)]
    assert [(c.path, c.old, c.new) for c in diff_settings(
        changed(old, "datafeed.retention", {"mt5": {}}), empty)] == [
        ("datafeed.retention.mt5", {}, MISSING)]


def test_non_financial_change_is_marked():
    old = settings()
    [change] = diff_settings(old, changed(old, "alert.consecutive_gate_reject", 3))
    assert not change.financial and not change.secret


@pytest.mark.parametrize("path,value,expected", [
    ("account_currency", "USD", "account_currency"),
    ("paper.starting_balance", 1.0, "starting_balance"),
])
def test_fixed_fields_are_refused(path, value, expected):
    old = settings()
    assert reason(old, changed(old, path, value)) == expected


def test_open_pairs_and_no_changes():
    old = settings()
    assert reason(old, old) == "no_changes"
    dropped, kept = old.pairs[0], old.pairs[1:]
    new = old.model_copy(update={"pairs": kept})
    assert refusal(diff_settings(old, new), current=old, candidate=new,
                   open_pairs=(dropped,)) == "open_pair_missing"


def test_close_only_pair_does_not_block_other_changes():
    old = settings()
    new = changed(old, "alert.consecutive_gate_reject", 7)
    assert refusal(diff_settings(old, new), current=old, candidate=new,
                   open_pairs=("MISSING",)) is None


TOKEN = "sk-abcdefghijklmnopqrstuvwxyz0123456789"


def string_leaves():
    text = (REPO / "config/settings.yaml.example").read_text()
    found = []

    def walk(value, path):
        if isinstance(value, dict):
            for key, item in value.items():
                walk(item, path + (str(key),))
        elif isinstance(value, list):
            for item in value:
                walk(item, path)
        elif isinstance(value, str):
            found.append((".".join(path), value))

    walk(load_settings_text(text).model_dump(mode="python"), ())
    return found


def test_no_example_string_is_refused_when_changed_to_or_from():
    old = load_settings_text((REPO / "config/settings.yaml.example").read_text())
    leaves = string_leaves()
    assert {"runner.codex.bin", "llama_swap.base_url", "improve.research.user_agent"} <= {
        path for path, _ in leaves}
    for path, value in leaves:
        current = getattr_path(old, path)
        other = changed(old, path, ["x"] if isinstance(current, list) else "x")
        assert reason(old, other) != "secret", path
        assert reason(other, old) != "secret", path


def getattr_path(value, path):
    for part in path.split("."):
        value = value[part] if isinstance(value, dict) else getattr(value, part)
    return value


@pytest.mark.parametrize("path,value", [
    ("runner.trade.model", TOKEN),
    ("llama_swap.base_url", "http://user:hunter2@localhost:8080/v1"),
    ("llama_swap.base_url", "http://user:pa/ss@localhost/v1"),
    ("llama_swap.base_url", "http://localhost:8080/v1?key=abc"),
    ("datafeed.mt5.bridge_url", "http://localhost:8812/#abc"),
    ("datafeed.mt5.bridge_url", TOKEN),
    ("datafeed.mt5.bridge_url", f"http://localhost:8812/{BARE}"),
    ("datafeed.mt5.bridge_url", f"http://localhost:8812/v1/{BARE}/symbols"),
    ("llama_swap.base_url", f"http://localhost:8080/{BARE[:8]}%{ord(BARE[8]):x}{BARE[9:]}/v1"),
    ("llama_swap.base_url", f"http://localhost:8080/a%2F{BARE}"),
    ("improve.research.user_agent", f"agent (+https://example.com/{BARE})"),
    ("improve.research.user_agent", "agent (+https://u:p@example.com/a)"),
    ("improve.research.user_agent", f"agent {TOKEN} (+https://example.com/a)"),
    ("runner.codex.bin", TOKEN),
    ("runner.codex.bin", "http://user:hunter2@example.com/codex"),
])
def test_secret_values_are_refused(path, value):
    old = settings()
    assert reason(old, changed(old, path, value)) == "secret"


@pytest.mark.parametrize("url", [
    "http://localhost:8812", "http://localhost:8812/", "http://localhost:8080/v1",
    "http://bridge.local:8812/api/v1/history-executor/", "https://github.com/someone/agentic-fx",
])
def test_usual_urls_pass(url):
    for path in URL_FIELDS - HIDDEN_FIELDS:
        # port の直後の ")" は port の一部に見えて断られるので、path のある URL だけを囲む
        agent = f"agent (+{url})" if url.count("/") > 2 else f"agent {url}"
        value = agent if path.endswith("user_agent") else url
        assert _is_secret(path, value) is False, (path, value)
    [change] = diff_settings(with_history_url("http://other.example"), with_history_url(url))
    assert (change.new, change.secret) == (url, False)


@pytest.mark.parametrize("path,value", [
    ("pairs", ["USDJPY", TOKEN]),
    ("service.secret_env_allowlist", [TOKEN]),
    ("datafeed.retention", {"mt5": {"1m": TOKEN}}),
    ("datafeed.retention", {TOKEN: {}}),
    ("datafeed.retention", {TOKEN: {"1m": "2d"}}),
])
def test_secrets_inside_lists_and_dicts_are_refused(path, value):
    old = settings()
    assert reason(old, changed(old, path, value)) == "secret"


def test_a_secret_as_the_name_of_an_entry_whose_value_changes_is_refused():
    old = settings()
    rules = dict(old.risk.pair_rules)
    rule = rules[TOKEN] = next(iter(rules.values()))
    old = changed(old, "risk.pair_rules", rules)
    moved = rule.model_copy(update={"assumed_spread_pips": rule.assumed_spread_pips + 1})
    assert reason(old, changed(old, "risk.pair_rules", {**rules, TOKEN: moved})) == "secret"
    # 変わらない項目の名前は画面に出ない
    assert reason(old, changed(old, "alert.consecutive_gate_reject", 3)) is None


def test_no_name_of_the_schema_looks_like_a_secret():
    from agentic_fx.setup.settings_change import _has_secret

    def names(value):
        if isinstance(value, dict):
            for key, item in value.items():
                yield str(key)
                yield from names(item)
    assert [name for name in names(settings().model_dump()) if _has_secret(name)] == []


def test_a_secret_as_the_name_of_an_added_entry_is_refused():
    old = settings()
    rules = dict(old.risk.pair_rules)
    rules[TOKEN] = next(iter(rules.values()))
    new = changed(old, "risk.pair_rules", rules)
    assert reason(old, new) == "secret"
    assert reason(new, old) == "secret"


def with_history_url(url):
    text = TEXT.replace("  mt5:        {enabled: false",
                        f'  mt5:        {{history_executor_url: "{url}", enabled: false', 1)
    assert text != TEXT
    return load_settings_text(text)


def test_a_url_that_may_carry_a_key_is_reported_without_its_value():
    old = settings()
    new = with_history_url("http://history.example:9000")
    [change] = diff_settings(old, new)
    assert (change.path, change.old, change.new, change.financial, change.secret) == (
        "datafeed.mt5.history_executor_url", MISSING, "http://history.example:9000", True, False)
    [moved] = diff_settings(new, with_history_url("https://[::1]/a/b"))
    assert (moved.old, moved.new) == ("http://history.example:9000", "https://[::1]/a/b")
    for url in ("http://u:hunter2@history.example", "http://history.example/?k=v",
                "http://history.example/#v", f"http://history.example/{BARE}",
                f"http://history.example/v1/{BARE}/x", "http://history.example/sk-ant-" + "a" * 40,
                "http:///path", "http://history.example:bad"):
        closed = with_history_url(url)
        [change] = diff_settings(closed, new)
        assert (change.old, change.new) == (HIDDEN, "http://history.example:9000"), url
        [change] = diff_settings(closed, old)
        assert (change.old, change.new) == (HIDDEN, MISSING), url
    assert reason(old, with_history_url("http://u:hunter2@history.example")) == "secret"


@pytest.mark.parametrize("model,refused", [
    ("claude-opus-4-5-20261101", False),
    ("unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF:Q4_K_M", False),
    ("sk-ant-api03-AbCdEf0123456789abcdefghijklmnop", True),
    ("ghp_abcdefghijklmnopqrstuvwxyz0123456789", True),
    ("https://user:pass@host/model", True),
])
@pytest.mark.parametrize("path", ["runner.trade.model", "runner.improve.model"])
def test_long_model_names_pass_and_keys_do_not(path, model, refused):
    assert _is_secret(path, model) is refused


@pytest.mark.parametrize("path,value", [
    ("llama_swap.base_url", f"http://host/{TOKEN}"),
    ("datafeed.mt5.bridge_url", f"https://host/a_{TOKEN}"),
    ("improve.research.user_agent", f"agent (+https://example.com/{TOKEN})"),
    ("runner.codex.bin", f"/opt/{TOKEN}/codex"),
    ("runner.claude.credentials_file", "~/.claude/ghu_abcdefghijklmnop0123"),
    ("api.socket_path", "data/hf_abcdefghijklmnop0123/api.sock"),
    ("runner.trade.model", "ghr_abcdefghijklmnop0123"),
    ("runner.improve.model", "org/hf_abcdefghijklmnop0123"),
])
def test_known_key_shapes_are_refused_in_paths_urls_and_models(path, value):
    old = settings()
    assert reason(old, changed(old, path, value)) == "secret"


def test_import_does_not_load_change_requests():
    code = ("import sys, agentic_fx.setup.settings_change\n"
            "assert 'agentic_fx.ops.change_requests' not in sys.modules\n")
    subprocess.run([sys.executable, "-c", code], check=True, cwd=REPO)


@pytest.mark.parametrize("path,value", [
    ("llama_swap.base_url", "http://host/sk-%61bcdefghijklmnopqrstuvwxyz"),
    ("runner.codex.bin", "/opt/%73k-abcdefghijklmnopqrstuvwxyz/codex"),
    ("runner.trade.model", "xoxc-1234567890-abcdefghijkl"),
])
def test_encoded_and_session_keys_are_refused(path, value):
    assert _is_secret(path, value) is True
