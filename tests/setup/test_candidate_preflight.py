"""起動前検査に候補の全文を渡す場合と、値だけで起動が落ちる項目。"""
import re
from pathlib import Path

import pytest

from agentic_fx import service
from agentic_fx.config import load_settings_text
from agentic_fx.setup.preflight import PreflightFailure, run_check

TEXT = (Path(__file__).parents[1] / "fixtures/settings_examples/v9.yaml").read_text()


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
