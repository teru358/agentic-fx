"""起動前検査に候補の全文を渡す場合と、値だけで起動が落ちる項目。"""
import os
import re
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml

from agentic_fx import service
from agentic_fx.config import load_settings_text
from agentic_fx.datafeed import bridge_observe
from agentic_fx.setup.preflight import PreflightFailure, run_check

TEXT = (Path(__file__).parents[1] / "fixtures/settings_examples/v10.yaml").read_text()


def unsupported_pair():
    text = TEXT.replace("pairs: [USDJPY]", "pairs: [GBPUSD]").replace(
        "    EURUSD: {sl_distance_min_pips:",
        "    GBPUSD: {sl_distance_min_pips: 5, sl_distance_max_pips: 200, assumed_spread_pips: 1.0}\n"
        "    EURUSD: {sl_distance_min_pips:")
    assert text.count("GBPUSD") == 2
    return text


def unknown_log_level():
    text = TEXT.replace("level: INFO", "level: VERBOSE")
    assert text != TEXT
    return text


def huge(key, value="100000000000000000000"):
    """`key` の行を大きすぎる整数にした候補。"""
    def make():
        text, count = re.subn(rf"(?m)^(  {key}: )\d+", rf"\g<1>{value}", TEXT)
        assert count == 1, key
        return text

    return make


HUGE = [(huge("closed_bar_grace_sec"), "datafeed.closed_bar_grace_sec"),
        (huge("signal_lease_min"), "plugin.signal_lease_min"),
        (huge("signal_requeue_max"), "plugin.signal_requeue_max")]


@pytest.fixture(autouse=True)
def quiet_shell(monkeypatch):
    monkeypatch.setattr("agentic_fx.setup.preflight._shell_secret_note", lambda settings: [])


def test_candidate_preflight_uses_text_and_fresh_context(tmp_path, monkeypatch):
    seen = []

    def check(settings, context):
        assert not context.cli_verified
        context.cli_verified[("x", "y")] = []
        context.activity.write("ignored")
        seen.append(settings.pairs)
        return settings

    monkeypatch.setattr(service, "STARTUP_CHECKS", (check,))
    assert run_check(tmp_path, settings_text=TEXT).ok
    assert run_check(tmp_path, settings_text=TEXT).ok
    assert len(seen) == 2
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("make,field", [(unsupported_pair, "pairs"),
                                        (unknown_log_level, "logging.level"), *HUGE])
def test_check_and_build_app_reject_the_same_candidate(tmp_path, make, field):
    text = make()
    report = run_check(tmp_path, settings_text=text)
    assert "settings_invalid" in report.fatal
    assert field in report.messages["settings_invalid"]
    with pytest.raises(PreflightFailure, match=field):
        service.build_app(tmp_path, settings=load_settings_text(text))
    # 部品を作る前に落ちる
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("make", [unsupported_pair, unknown_log_level])
def test_run_service_stops_before_logging_and_build(tmp_path, monkeypatch, capsys, make):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "settings.yaml").write_text(make())
    monkeypatch.setattr(service, "ensure_initialized", lambda root: None)

    def unreachable(*args, **kwargs):
        raise AssertionError("起動を続けた")

    monkeypatch.setattr(service, "build_app", unreachable)
    monkeypatch.setattr(service, "setup_technical_logging", unreachable)
    assert service.run_service(tmp_path) == 78
    assert "settings_invalid" in capsys.readouterr().err


@pytest.mark.parametrize("link", [os.symlink, os.link])
def test_a_linked_settings_file_is_checked_like_the_start_reads_it(tmp_path, link):
    (tmp_path / "config").mkdir()
    (tmp_path / "real.yaml").write_text(TEXT)
    link(tmp_path / "real.yaml", tmp_path / "config" / "settings.yaml")
    assert run_check(tmp_path).fatal == run_check(tmp_path, settings_text=TEXT).fatal


def test_a_settings_file_that_is_no_plain_file_is_fatal_and_does_not_block(tmp_path):
    (tmp_path / "config").mkdir()
    os.mkfifo(tmp_path / "config" / "settings.yaml")
    report = run_check(tmp_path)
    assert report.fatal == ["settings_invalid"]
    assert "regular file" in report.messages["settings_invalid"]


# ---- 候補の bridge への問合せ ------------------------------------------------

LOCAL_BRIDGE = "http://localhost:8812"


def mt5_text(url=LOCAL_BRIDGE, watch=("JP225",)):
    raw = yaml.safe_load(TEXT)
    raw["datafeed"].update(primary="mt5", watch_symbols=list(watch))
    raw["datafeed"]["yfinance"] = {"enabled": False}
    raw["datafeed"]["mt5"] = {"enabled": True, "bridge_url": url}
    return yaml.safe_dump(raw, sort_keys=False)


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    """`/symbols` への問合せを記録する。稼働中の観測に書いたら `observed` に残る。"""
    calls, observed = [], []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        return httpx.Response(200, json=["JP225"], request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(bridge_observe, "_record", lambda *args: observed.append(args))
    monkeypatch.setenv("MT5_BRIDGE_API_KEY", "bridge-key-value")
    (tmp_path / "config").mkdir()
    return SimpleNamespace(root=tmp_path, calls=calls, observed=observed)


def current(bridge, url):
    (bridge.root / "config" / "settings.yaml").write_text(mt5_text(url))


def sent_headers(bridge):
    [(_url, kwargs)] = bridge.calls
    assert kwargs["timeout"] == 5
    return kwargs["headers"]


@pytest.mark.parametrize("url", [LOCAL_BRIDGE, "https://bridge.example"])
def test_candidate_sends_the_key_only_to_the_running_destination(bridge, url):
    run_check(bridge.root, settings_text=mt5_text(url), running_bridge_url=url)
    assert sent_headers(bridge) == {"X-Bridge-Api-Key": "bridge-key-value"}


@pytest.mark.parametrize("now,candidate", [
    (LOCAL_BRIDGE, "http://evil.example:8812"),
    (LOCAL_BRIDGE, "https://evil.example"),
    ("http://lan.example:8812", "http://lan.example:8812"),  # 平文の外部は今の宛先でも送らない
])
def test_candidate_withholds_the_key(bridge, now, candidate):
    current(bridge, candidate)  # file を書き換えても、稼働中の宛先にはならない
    run_check(bridge.root, settings_text=mt5_text(candidate), running_bridge_url=now)
    assert sent_headers(bridge) == {}


def test_candidate_withholds_the_key_when_the_running_value_is_unknown(bridge):
    current(bridge, LOCAL_BRIDGE)
    run_check(bridge.root, settings_text=mt5_text())
    assert sent_headers(bridge) == {}


def test_a_refused_query_without_the_key_is_only_a_warning(bridge, monkeypatch):
    monkeypatch.setattr(httpx, "get", lambda url, **kwargs: httpx.Response(
        401, request=httpx.Request("GET", url)))
    report = run_check(bridge.root, settings_text=mt5_text("https://new.example"))
    assert report.ok and "watch_symbols_unchecked" in report.warning


def test_candidate_query_is_not_recorded_as_a_live_observation(bridge):
    current(bridge, LOCAL_BRIDGE)
    run_check(bridge.root, settings_text=mt5_text())
    assert len(bridge.calls) == 1 and bridge.observed == []


def test_check_of_the_file_keeps_its_key_and_observation(bridge):
    current(bridge, "http://lan.example:8812")
    run_check(bridge.root)
    assert sent_headers(bridge)["X-Bridge-Api-Key"] == "bridge-key-value"
    assert len(bridge.observed) == 1


# ---- 検査の結果に候補の値を入れない -------------------------------------------

TOKEN = "sk-abcdefghij0123456789"


def with_value(path, value):
    raw = yaml.safe_load(TEXT)
    node = raw
    *parents, leaf = path.split(".")
    for part in parents:
        node = node.setdefault(part, {})
    node[leaf] = value
    return yaml.safe_dump(raw, sort_keys=False)


RULE = {"sl_distance_min_pips": 5, "sl_distance_max_pips": 200, "assumed_spread_pips": 1.0}

LEAKS = [
    ("display_timezone", with_value("display_timezone", TOKEN)),
    ("account_currency", with_value("account_currency", TOKEN)),
    ("logging.level", with_value("logging.level", TOKEN)),
    ("risk.pair_rules", with_value("pairs", [TOKEN])),
    ("pairs", yaml.safe_dump(yaml.safe_load(with_value("pairs", [TOKEN])) | {
        "risk": yaml.safe_load(TEXT)["risk"] | {"pair_rules": {TOKEN: RULE}}})),
    ("risk.pair_rules", with_value(f"risk.pair_rules.{TOKEN}", {"x": 1})),
    ("risk.friday_swing_cutoff_ny", with_value("risk.friday_swing_cutoff_ny", TOKEN)),
    ("schedule", with_value("schedule.improve_at", TOKEN)),
    ("runner.trade.backend", with_value("runner.trade.backend", TOKEN)),
    ("runner", with_value("runner.codex.provider", TOKEN)),
    ("datafeed", with_value("datafeed.primary", TOKEN)),
    ("datafeed", with_value("datafeed.fallbacks", [TOKEN])),
    ("datafeed", with_value("datafeed.intervals", ["1m", TOKEN])),
    ("datafeed.retention", with_value("datafeed.retention", {TOKEN: {"1m": TOKEN}})),
    ("datafeed.mt5.history_executor_url", with_value("datafeed.mt5.history_executor_url", TOKEN)),
    ("backtest", with_value("backtest.eval_source", TOKEN)),
    ("risk", with_value(f"risk.{TOKEN}", 1)),
    ("settings", with_value(TOKEN, 1)),
    ("重複", TEXT + f"\n{TOKEN}: 1\n{TOKEN}: 2\n"),
    ("YAML", TEXT + f"\nbroken: [{TOKEN}\n"),
    ("", with_value("schema_version", TOKEN)),
]


NUMBER = 123456789012


@pytest.mark.parametrize("path", [(), ("risk", "pair_rules"), ("datafeed", "retention"),
                                  ("datafeed", "retention", "yfinance")])
def test_candidate_report_drops_a_number_used_as_a_key(tmp_path, path):
    raw = yaml.safe_load(TEXT)
    node = raw
    for part in path:
        node = node.setdefault(part, {})
    node[NUMBER] = "x"
    report = run_check(tmp_path, settings_text=yaml.safe_dump(raw, sort_keys=False))
    assert not report.ok and str(NUMBER) not in repr(report)


@pytest.mark.parametrize("where,text", LEAKS)
def test_candidate_report_names_the_field_but_not_the_value(tmp_path, where, text):
    report = run_check(tmp_path, settings_text=text)
    assert not report.ok
    assert TOKEN not in repr(report) and TOKEN.upper() not in repr(report)
    assert where in " ".join(report.messages.values())


def test_a_dotted_value_in_a_validation_message_is_not_taken_for_a_field(tmp_path):
    report = run_check(tmp_path, settings_text=with_value("display_timezone", "private.value"))
    assert "display_timezone" in report.messages["settings_invalid"]
    assert "private.value" not in repr(report)


@pytest.mark.parametrize("which", ["trade", "improve"])
def test_candidate_report_drops_a_missing_cli_path(tmp_path, which):
    raw = yaml.safe_load(with_value("runner.claude.bin", f"/nonexistent/{TOKEN}"))
    raw["runner"][which]["backend"] = "claude"
    report = run_check(tmp_path, settings_text=yaml.safe_dump(raw))
    assert "bin_not_found" in report.warning
    assert TOKEN not in repr(report)
    assert f"runner.{which}" in report.messages["bin_not_found"]


def test_candidate_report_drops_an_unknown_watch_symbol(bridge):
    report = run_check(bridge.root, settings_text=mt5_text(watch=[TOKEN]))
    assert "watch_symbol_unknown" in report.warning and TOKEN not in repr(report)
    assert "datafeed.watch_symbols" in report.messages["watch_symbol_unknown"]


def test_check_of_the_file_still_shows_the_value(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "settings.yaml").write_text(with_value("logging.level", "VERBOSE"))
    assert "VERBOSE" in run_check(tmp_path).messages["settings_invalid"]


@pytest.mark.parametrize("path", ["display_timezone", "runner.improve.model", "runner.codex.bin"])
def test_candidate_values_do_not_reach_any_logger(tmp_path, caplog, monkeypatch, path):
    """起動と共通の検査が警告に値を書いても、候補の間は log に残らない。"""
    marker = "Etc/GMT-9" if path == "display_timezone" else "/nonexistent/marker-9f31"
    data = yaml.safe_load(TEXT)
    target = data
    *heads, leaf = path.split(".")
    for head in heads:
        target = target[head]
    target[leaf] = marker
    if path == "runner.codex.bin":
        data["runner"]["improve"].update(backend="codex", model="some-model")

    def shouting(settings, context):
        import logging
        for name in ("agentic_fx.service", "agentic_fx.service.child", "httpx"):
            logging.getLogger(name).warning("value %s", marker)
            try:
                raise ValueError(marker)
            except ValueError:
                logging.getLogger(name).exception("failed")
        return settings
    monkeypatch.setattr(service, "STARTUP_CHECKS", (*service.STARTUP_CHECKS, shouting))
    with caplog.at_level("DEBUG"):
        run_check(tmp_path, settings_text=yaml.safe_dump(data))
    assert len(caplog.records) >= 6
    assert marker not in caplog.text


def test_logs_outside_the_candidate_check_are_unchanged(caplog):
    import logging
    from agentic_fx.setup import candidate_logs
    with candidate_logs.withheld():
        logging.getLogger("x").warning("inside %s", 1)
    logging.getLogger("x").warning("outside %s", 2)
    assert [r.getMessage() for r in caplog.records] == [candidate_logs.WITHHELD, "outside 2"]
