from pathlib import Path
from copy import deepcopy
from unittest.mock import MagicMock

import pytest
import yaml

from agentic_fx.config import ImproveToolBudgetSettings


@pytest.mark.parametrize("values", [
    {"self_test_warn_after": 4, "max_self_test_runs": 3},
    {"max_self_tests_before_backtest": 4, "max_self_test_runs": 3},
])
def test_improve_tool_budget_rejects_threshold_above_run_limit(values):
    with pytest.raises(ValueError):
        ImproveToolBudgetSettings(**values)
from pydantic import ValidationError

from agentic_fx.config import (
    BacktestSettings, ConfigError, DatafeedSettings, Settings, find_duplicate_keys,
    load_settings, load_settings_text,
)
from agentic_fx.core.accounting import drawdown_pct
from agentic_fx.setup.settings_migrate import CURRENT_SCHEMA_VERSION

EXAMPLE = Path(__file__).resolve().parents[1] / "config" / "settings.yaml.example"


def test_example_file_loads():
    s = load_settings(EXAMPLE)
    assert isinstance(s, Settings)
    assert s.display_timezone == "Asia/Tokyo"
    assert s.pairs == ["USDJPY"]
    assert s.risk.rr_min == 1.5
    assert s.risk.risk_per_trade_pct == 0.5
    assert s.risk.swing_risk_factor == 0.5
    assert s.risk.max_total_risk_pct == 1.5
    assert s.risk.max_leverage == 10
    assert s.risk.pair_rules["USDJPY"].sl_distance_min_pips == 5
    assert s.risk.pair_rules["USDJPY"].assumed_spread_pips == 1.0
    assert s.runner.trade.backend == "local"
    assert s.datafeed.yfinance.enabled is True
    assert s.datafeed.mt5.enabled is False
    assert s.datafeed.primary == "yfinance"
    # 既定の allowlist は空であるべき (検査⑤の守りを弱めない既定値)。
    assert s.service.secret_env_allowlist == []
    assert s.schema_version == CURRENT_SCHEMA_VERSION
    assert s.api.enabled is True
    from agentic_fx.datafeed.user_agent import user_agent
    # 版の更新時に example と現行 fixture の更新漏れを検出する。
    assert s.improve.research.user_agent == user_agent()


def test_duplicate_settings_keys_fail_with_key_and_line_numbers():
    with pytest.raises(ConfigError, match=r"display_timezone.*行 1, 2"):
        load_settings_text("display_timezone: UTC\ndisplay_timezone: Asia/Tokyo\n")



def test_recursive_settings_anchor_raises_config_error():
    with pytest.raises(ConfigError):
        load_settings_text("a: &x\n  b: *x\n")


def test_duplicate_keys_distinguish_scalar_tags():
    assert find_duplicate_keys("1: a\n'1': b\n") == {}


def test_duplicate_string_keys_are_reported():
    assert find_duplicate_keys("name: a\n'name': b\n") == {"name": [1, 2]}


def test_settings_examples_have_no_duplicate_keys():
    root = Path(__file__).resolve().parents[1]
    examples = [root / "config" / "settings.yaml.example"]
    examples.extend(sorted((root / "tests" / "fixtures" / "settings_examples").glob("v*.yaml")))
    assert examples[1:]
    for path in examples:
        assert find_duplicate_keys(path.read_text(encoding="utf-8")) == {}, path


def test_research_user_agent_default_matches_shared_user_agent():
    from agentic_fx.datafeed.user_agent import user_agent
    from agentic_fx.config import ResearchSettings
    assert ResearchSettings().user_agent == user_agent()


def test_schema_version_defaults_to_zero_for_existing_settings():
    raw = load_settings(EXAMPLE).model_dump()
    raw.pop("schema_version")
    assert Settings.model_validate(raw).schema_version == 0


@pytest.mark.parametrize("outage", [{}, {"flat_stall_max_sec": 1800},
                                    {"ready_confirm_ticks": 3}, {"auto_resume_when_flat": True}])
def test_datafeed_outage_settings_are_no_longer_accepted(monkeypatch, outage):
    raw = _base_raw_datafeed(monkeypatch)
    raw["datafeed"]["outage"] = outage
    with pytest.raises(ValidationError, match="outage"):
        Settings.model_validate(raw)


def test_example_does_not_emit_deprecated_key_warnings(caplog):
    load_settings(EXAMPLE)
    messages = [record.getMessage() for record in caplog.records]
    assert not any(key in message for key in ("producer_source", "trade_interval_min", "primary_intervals") for message in messages)


@pytest.mark.parametrize(
    ("cutoff", "valid"),
    [
        ("15:59", True),
        ("16:00", False),
        ("17:00", False),
        ("9:00", False),
        ("14:60", False),
        ("１４:００", False),
        ("14:00", True),
    ],
)
def test_friday_swing_cutoff_ny_validation(cutoff, valid):
    raw = deepcopy(load_settings(EXAMPLE).model_dump())
    raw["risk"]["friday_swing_cutoff_ny"] = cutoff
    if valid:
        assert Settings.model_validate(raw).risk.friday_swing_cutoff_ny == cutoff
    else:
        with pytest.raises(ValidationError, match="friday_swing_cutoff_ny"):
            Settings.model_validate(raw)


@pytest.mark.parametrize(
    ("primary", "enabled", "legacy", "has_key", "error", "expected"),
    [
        (None, {"yfinance"}, None, False, None, "yfinance"),
        (None, set(), None, False, "primary_source_required", None),
        (None, {"yfinance", "mt5"}, None, False, "primary_source_required", None),
        ("yfinance", {"yfinance"}, None, False, None, "yfinance"),
        ("unknown", {"yfinance", "mt5"}, None, False, "unknown_primary_source", None),
        ("yfinance", {"mt5"}, None, False, "primary_source_disabled", None),
        ("twelvedata", {"twelvedata"}, None, False, "primary_source_unusable", None),
        ("twelvedata", {"twelvedata"}, None, True, None, "twelvedata"),
        (None, {"yfinance"}, "yfinance", False, None, "yfinance"),
        ("yfinance", {"yfinance"}, "yfinance", False, "ambiguous_primary_source", None),
        ("yfinance", {"yfinance"}, "mt5", False, "ambiguous_primary_source", None),
    ],
)
def test_primary_source_matrix(monkeypatch, primary, enabled, legacy, has_key,
                               error, expected):
    raw = load_settings(EXAMPLE).model_dump()
    raw = deepcopy(raw)
    for name in ("yfinance", "mt5", "twelvedata"):
        raw["datafeed"][name]["enabled"] = name in enabled
    if primary is None:
        raw["datafeed"].pop("primary")
    else:
        raw["datafeed"]["primary"] = primary
    if legacy is not None:
        raw["plugin"]["producer_source"] = legacy
    monkeypatch.delenv("TWELVEDATA_API_KEY", raising=False)
    if has_key:
        monkeypatch.setenv("TWELVEDATA_API_KEY", "test-key")
    if error:
        with pytest.raises(ValidationError, match=error):
            Settings.model_validate(raw)
    else:
        assert Settings.model_validate(raw).datafeed.primary == expected


# ---- datafeed.fallbacks (A2-3a [quote-primary-only]) ----------------------
#
# primary が不通のときだけ試す明示 fallback。既定は無し (無言の切替をしない)。


def _base_raw_datafeed(monkeypatch):
    monkeypatch.delenv("TWELVEDATA_API_KEY", raising=False)
    raw = deepcopy(load_settings(EXAMPLE).model_dump())
    return raw


def test_fallbacks_default_empty(monkeypatch):
    raw = _base_raw_datafeed(monkeypatch)
    s = Settings.model_validate(raw)
    assert s.datafeed.fallbacks == []


def test_fallback_source_must_be_enabled(monkeypatch):
    raw = _base_raw_datafeed(monkeypatch)
    raw["datafeed"]["primary"] = "yfinance"
    raw["datafeed"]["fallbacks"] = ["mt5"]   # mt5 は example では disabled
    with pytest.raises(ValidationError, match="fallback_source_disabled"):
        Settings.model_validate(raw)


def test_fallback_source_cannot_duplicate_primary(monkeypatch):
    raw = _base_raw_datafeed(monkeypatch)
    raw["datafeed"]["primary"] = "yfinance"
    raw["datafeed"]["fallbacks"] = ["yfinance"]
    with pytest.raises(ValidationError, match="fallback_duplicates_primary"):
        Settings.model_validate(raw)


def test_fallback_twelvedata_requires_api_key(monkeypatch):
    raw = _base_raw_datafeed(monkeypatch)
    raw["datafeed"]["primary"] = "yfinance"
    raw["datafeed"]["twelvedata"]["enabled"] = True
    raw["datafeed"]["fallbacks"] = ["twelvedata"]
    with pytest.raises(ValidationError, match="fallback_source_unusable"):
        Settings.model_validate(raw)


def test_fallback_unknown_source_rejected(monkeypatch):
    raw = _base_raw_datafeed(monkeypatch)
    raw["datafeed"]["primary"] = "yfinance"
    raw["datafeed"]["fallbacks"] = ["dukascopy"]
    with pytest.raises(ValidationError, match="unknown_fallback_source"):
        Settings.model_validate(raw)


def test_fallback_duplicates_rejected(monkeypatch):
    raw = _base_raw_datafeed(monkeypatch)
    raw["datafeed"]["primary"] = "mt5"
    raw["datafeed"]["mt5"]["enabled"] = True
    raw["datafeed"]["fallbacks"] = ["yfinance", "yfinance"]
    with pytest.raises(ValidationError, match="must not contain duplicates"):
        Settings.model_validate(raw)


def test_fallback_accepted_when_enabled_and_distinct_from_primary(monkeypatch):
    raw = _base_raw_datafeed(monkeypatch)
    raw["datafeed"]["primary"] = "mt5"
    raw["datafeed"]["mt5"]["enabled"] = True
    raw["datafeed"]["fallbacks"] = ["yfinance"]
    s = Settings.model_validate(raw)
    assert s.datafeed.primary == "mt5"
    assert s.datafeed.fallbacks == ["yfinance"]


def test_backtest_settings_omitted_eval_source_means_unconfigured():
    assert BacktestSettings(
        holdout_months=1, initial_balance=1.0).eval_source == "none"


def test_backtest_settings_constructs_default_history_dataset():
    settings = BacktestSettings(holdout_months=1, initial_balance=1.0)
    assert settings.base_interval == "1m"
    assert settings.dataset().as_dict() == {
        "source": "none", "base_interval": "1m"}


def test_backtest_settings_accepts_unconfigured_history_source():
    settings = BacktestSettings(
        holdout_months=1, initial_balance=1.0, eval_source="none")

    assert settings.dataset().unconfigured is True


@pytest.mark.parametrize("field,value", [("eval_source", "bogus"),
                                           ("base_interval", "2m")])
def test_backtest_settings_delegates_invalid_dataset_to_validation(field, value):
    values = {"holdout_months": 1, "initial_balance": 1.0, field: value}
    with pytest.raises(ValidationError):
        BacktestSettings(**values)


def test_opencode_is_improve_only_and_codex_llama_swap_is_rejected():
    """opencode を trade に通す、または codex の llama_swap 封鎖を外す変異は
    shell 境界/namespace tools 非互換を再導入するため validator で pin する。"""
    raw = load_settings(EXAMPLE).model_dump()
    raw["runner"]["trade"]["backend"] = "opencode"
    with pytest.raises(ValidationError, match="opencode"):
        Settings.model_validate(raw)


@pytest.mark.parametrize(
    ("backend", "context_limit", "valid"),
    [("opencode", 0, False), ("opencode", 65536, True), ("local", 0, True)],
)
def test_opencode_context_limit_is_required_only_for_opencode(
        backend, context_limit, valid):
    raw = load_settings(EXAMPLE).model_dump()
    raw["runner"]["improve"]["backend"] = backend
    raw["runner"]["opencode"]["context_limit"] = context_limit
    if valid:
        assert Settings.model_validate(raw).runner.opencode.context_limit == context_limit
    else:
        with pytest.raises(ValidationError, match="context_limit must be >0"):
            Settings.model_validate(raw)
    raw = load_settings(EXAMPLE).model_dump()
    raw["runner"]["codex"]["provider"] = "llama_swap"
    with pytest.raises(ValidationError, match="namespace tools"):
        Settings.model_validate(raw)


def test_pair_without_rule_rejected(tmp_path):
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["pairs"] = ["USDJPY", "GBPUSD"]  # GBPUSD の pair_rules がない
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError, match="GBPUSD"):
        load_settings(p)


def test_sl_min_must_be_lt_max(tmp_path):
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["risk"]["pair_rules"]["USDJPY"]["sl_distance_min_pips"] = 300
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError):
        load_settings(p)


def test_missing_file_raises():
    with pytest.raises(ConfigError, match="not found"):
        load_settings(Path("/nonexistent/settings.yaml"))


def test_invalid_yaml_key_raises(tmp_path):
    p = tmp_path / "s.yaml"
    p.write_text("pairs: [USDJPY]\nrisk: {rr_min: -1}\n")
    with pytest.raises(ConfigError):
        load_settings(p)


def test_kill_switch_cannot_be_disabled(tmp_path):
    # 全モデルを再帰的に走査し、kill switch を無効化するフィールドが存在しないこと (構造的担保)
    from pydantic import BaseModel

    seen: set[type] = set()

    def walk(model: type[BaseModel]):
        if model in seen:
            return
        seen.add(model)
        for name, field in model.model_fields.items():
            assert not ("kill" in name and ("enable" in name or "disable" in name)), name
            ann = field.annotation
            for t in (ann, *getattr(ann, "__args__", ())):
                if isinstance(t, type) and issubclass(t, BaseModel):
                    walk(t)

    walk(Settings)

    # 無効化キーを混入させると ConfigError (extra="forbid")
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["risk"]["kill_switch_enabled"] = False
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError, match="kill_switch_enabled"):
        load_settings(p)


# round2 #1 是正 (裁定B、2026-08-29): `drawdown_kill_pct` に上限が無いと
# `9999`/`1e9` を受理し、drawdown kill switch (CLAUDE.md 絶対制約) が
# de facto 無効化できてしまう (probe 実測)。
def test_drawdown_kill_pct_rejects_unreachable_values(tmp_path):
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["risk"]["drawdown_kill_pct"] = 9999
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError):
        load_settings(p)


def test_drawdown_kill_pct_le_100_latches_at_equity_zero(tmp_path):
    # 上限値自体が「到達可能性の保証」であることを固定する — `le=1e9` への
    # 変異では `9999` 拒否テストだけでは殺せない (equity=0 が
    # drawdown_pct の最大到達値 100.0 であることまで見る)。
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["risk"]["drawdown_kill_pct"] = 100.0
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    s = load_settings(p)
    assert s.risk.drawdown_kill_pct == 100.0
    assert drawdown_pct(equity=0.0, hwm=1000.0) == 100.0
    assert drawdown_pct(equity=0.0, hwm=1000.0) >= s.risk.drawdown_kill_pct

    # round2 最終是正 A5 (2026-08-29、verified-local-round2.md A5): `le=100`
    # の**値**が未 pin だった (`le=200` への変異が生存する)。100 を 1 でも
    # 超えたら拒否されることを直接固定する。
    raw["risk"]["drawdown_kill_pct"] = 100.1
    p2 = tmp_path / "s2.yaml"
    p2.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError):
        load_settings(p2)


def test_drawdown_kill_pct_above_threshold_warns_at_startup(tmp_path, caplog):
    import logging
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["risk"]["drawdown_kill_pct"] = 99.0
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    with caplog.at_level(logging.WARNING, logger="agentic_fx.config"):
        load_settings(p)
    assert any("drawdown_kill_pct" in r.message for r in caplog.records)


# round2 最終是正 A4 (2026-08-29、verified-local-round2.md A4): 上のテストは
# `99.0` (= どの変異 (`>`→`>=`、しきい値 20→21/20→98) でも WARN 側に落ちる
# 値) だけを流しているため、しきい値そのものが未 pin だった。境界 2 値
# (`20.0`=WARN 無し、`20.1`=WARN 有り) を直接固定する。
@pytest.mark.parametrize("value,expect_warn", [(20.0, False), (20.1, True)])
def test_drawdown_kill_pct_warn_threshold_boundary(tmp_path, caplog, value,
                                                    expect_warn):
    import logging
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["risk"]["drawdown_kill_pct"] = value
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    with caplog.at_level(logging.WARNING, logger="agentic_fx.config"):
        load_settings(p)
    assert any("drawdown_kill_pct" in r.message
              for r in caplog.records) is expect_warn


def test_unknown_top_level_key_rejected(tmp_path):
    p = tmp_path / "s.yaml"
    p.write_text("pairs: [USDJPY]\ntypo_key: 1\n")
    with pytest.raises(ConfigError, match="typo_key"):
        load_settings(p)


def test_paper_settings():
    s = load_settings(EXAMPLE)
    assert s.paper.starting_balance == 1_000_000


def test_account_currency_default_example():
    s = load_settings(EXAMPLE)
    assert s.account_currency == "JPY"


@pytest.mark.parametrize("value", ["JPY", "USD"])
def test_account_currency_accepts_valid_iso4217_like_codes(tmp_path, value):
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["account_currency"] = value
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    s = load_settings(p)
    assert s.account_currency == value


@pytest.mark.parametrize("value", ["jpy", "JPYY", ""])
def test_account_currency_rejects_invalid_codes(tmp_path, value):
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["account_currency"] = value
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError):
        load_settings(p)


def test_display_timezone_defaults_to_utc(tmp_path):
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    del raw["display_timezone"]
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    s = load_settings(p)
    assert s.display_timezone == "UTC"


def _with_datafeed(tmp_path, **overrides):
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["datafeed"].update(overrides)
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    return p


def _settings_with(**datafeed_overrides) -> Settings:
    """Example を読んで Settings.model_validate() で再検証する。
    model_copy は validation をスキップするため、Settings-level の
    model_validator を検証する必要があるときはこのヘルパを使う。"""
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["datafeed"].update(datafeed_overrides)
    return Settings.model_validate(raw)


def test_intervals_defaults_from_example():
    s = load_settings(EXAMPLE)
    assert "1m" in s.datafeed.intervals
    assert set(s.datafeed.primary_intervals) <= set(s.datafeed.intervals)


def test_intervals_must_include_1m(tmp_path):
    """1m はペーパー約定判定の構造的要件なので外せない。"""
    with pytest.raises(ConfigError, match="1m"):
        load_settings(_with_datafeed(tmp_path, intervals=["1h", "4h"],
                                     primary_intervals=["1h"]))


def test_primary_intervals_must_be_subset(tmp_path):
    with pytest.raises(ConfigError, match="subset"):
        load_settings(_with_datafeed(tmp_path, intervals=["1m", "1h"],
                                     primary_intervals=["4h"]))


def test_unknown_interval_rejected(tmp_path):
    with pytest.raises(ConfigError, match="unknown interval"):
        load_settings(_with_datafeed(tmp_path, intervals=["1m", "3h"],
                                     primary_intervals=["1m"]))


def test_empty_primary_intervals_rejected(tmp_path):
    with pytest.raises(ConfigError):
        load_settings(_with_datafeed(tmp_path, primary_intervals=[]))


@pytest.mark.parametrize(
    ("decision_timeframes", "expected", "error"),
    [
        (None, "1h", None),
        (["15m"], "15m", None),
        ([], None, "exactly one"),
        (["15m", "1h"], None, "multi-decision-timeframes"),
    ],
)
def test_decision_timeframe_contract(decision_timeframes, expected, error):
    import yaml

    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["datafeed"].pop("primary_intervals", None)
    raw["schedule"].pop("trade_interval_min", None)
    if decision_timeframes is not None:
        raw["datafeed"]["decision_timeframes"] = decision_timeframes
    if error:
        with pytest.raises(ValidationError, match=error):
            Settings.model_validate(raw)
    else:
        settings = Settings.model_validate(raw)
        assert settings.datafeed.decision_timeframe == expected
        assert settings.datafeed.decision_timeframe_width.total_seconds() == {
            "1h": 3600, "15m": 900,
        }[expected]


def test_context_timeframes_accept_valid_values_in_all_validation_paths():
    settings = _settings_with(context_timeframes=["4h"])
    assert settings.datafeed.context_timeframes == ["4h"]

    direct = DatafeedSettings.model_validate(settings.datafeed.model_dump())
    assert direct.context_timeframes == ["4h"]

    worker_copy = Settings.model_validate(settings.model_dump())
    assert worker_copy.datafeed.context_timeframes == ["4h"]


@pytest.mark.parametrize(
    ("context_timeframes", "reason"),
    [
        (["4h", "4h"], "context_timeframes must not contain duplicates"),
        (["1h"], "context_timeframes must not include the decision timeframe"),
        (["1d"], "context_timeframes must be a subset of intervals"),
    ],
)
def test_context_timeframes_rejected_consistently_in_all_validation_paths(
        tmp_path, context_timeframes, reason):
    import yaml

    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    datafeed = _settings_with(context_timeframes=[]).datafeed.model_dump()
    datafeed["context_timeframes"] = context_timeframes
    with pytest.raises(ValidationError, match=reason):
        DatafeedSettings.model_validate(datafeed)

    # Settings は YAML から得た正規化前の生 dict を通す。
    settings_raw = deepcopy(raw)
    settings_raw["datafeed"]["context_timeframes"] = context_timeframes
    with pytest.raises(ValidationError, match=reason):
        Settings.model_validate(settings_raw)

    # YAML 読込も同じく正規化前の生 dict をファイルへ書く。
    yaml_path = tmp_path / "settings.yaml"
    yaml_path.write_text(yaml.safe_dump(settings_raw), encoding="utf-8")
    with pytest.raises(ConfigError, match=reason):
        load_settings(yaml_path)

    # worker 経路だけは検証済み Settings の dump を再検証する。
    valid = _settings_with(context_timeframes=[])
    worker_copy = valid.model_dump()
    worker_copy["datafeed"]["context_timeframes"] = context_timeframes
    with pytest.raises(ValidationError, match=reason):
        Settings.model_validate(worker_copy)


def test_context_daily_call_budget_defaults_and_validates():
    settings = _settings_with()
    assert settings.datafeed.context_daily_call_budget == 1000
    assert _settings_with(context_daily_call_budget=1).datafeed.context_daily_call_budget == 1
    assert _settings_with(context_daily_call_budget=None).datafeed.context_daily_call_budget is None
    with pytest.raises(ValidationError, match="greater than or equal to 1"):
        _settings_with(context_daily_call_budget=0)


def test_context_daily_call_budget_yaml_null_is_accepted_without_warning(
        tmp_path, caplog):
    import yaml

    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["datafeed"]["context_daily_call_budget"] = None
    raw["datafeed"].pop("primary_intervals", None)
    raw["schedule"].pop("trade_interval_min", None)
    raw["plugin"].pop("producer_source", None)
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    caplog.clear()
    assert load_settings(path).datafeed.context_daily_call_budget is None
    assert not caplog.records


def test_context_daily_call_budget_yaml_zero_is_rejected(tmp_path):
    import yaml

    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["datafeed"]["context_daily_call_budget"] = 0
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ConfigError, match="greater than or equal to 1"):
        load_settings(path)


@pytest.mark.parametrize("decision", ["4h", "1d"])
def test_derived_only_decision_timeframe_is_rejected(decision):
    import yaml

    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["datafeed"].pop("primary_intervals", None)
    raw["schedule"].pop("trade_interval_min", None)
    raw["datafeed"]["decision_timeframes"] = [decision]
    with pytest.raises(ValidationError, match="派生専用") as exc:
        Settings.model_validate(raw)
    assert "[1h]" in str(exc.value)


@pytest.mark.parametrize(("decision", "primary_intervals", "error"), [
    (["1h"], ["1h"], None), (["60m"], ["60m"], None),
    (["15m"], ["15m"], None), (["15m"], ["1h"], "primary_intervals"),
])
def test_primary_timeframe_is_derived_and_legacy_trade_interval_is_rejected(
        caplog, decision, primary_intervals, error):
    import yaml

    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["datafeed"]["decision_timeframes"] = decision
    raw["datafeed"]["primary_intervals"] = primary_intervals
    if error:
        with pytest.raises(ValidationError, match=error):
            Settings.model_validate(raw)
    else:
        caplog.clear()
        with caplog.at_level("WARNING", logger="agentic_fx.config"):
            normalized = Settings.model_validate(raw)
        assert normalized.datafeed.primary_intervals == [
            "1h" if interval == "60m" else interval for interval in decision]
        assert caplog.text.count("primary_intervals is deprecated") == 1

    raw["datafeed"]["primary_intervals"] = [
        "1h" if interval == "60m" else interval for interval in decision]
    raw["schedule"]["trade_interval_min"] = 60
    with pytest.raises(ValidationError, match="trade_interval_min"):
        Settings.model_validate(raw)


# --- conversion_skew_max_min (レビュー指摘 F1: 換算 skew は freshness の
# 使い回しにしない専用キー) -------------------------------------------------

def test_conversion_skew_max_min_defaults_from_example():
    s = load_settings(EXAMPLE)
    assert s.datafeed.conversion_skew_max_min > 0
    # F1: 専用キーが freshness_max_min より厳しい (小さい) こと自体が
    # 「skew 検証が freshness に埋没しない」ための前提条件。
    assert s.datafeed.conversion_skew_max_min < s.datafeed.freshness_max_min


def test_conversion_skew_max_min_missing_rejected(tmp_path):
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    del raw["datafeed"]["conversion_skew_max_min"]
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError):
        load_settings(p)


def test_conversion_skew_max_min_nonpositive_rejected(tmp_path):
    with pytest.raises(ConfigError):
        load_settings(_with_datafeed(tmp_path, conversion_skew_max_min=0.0))


def test_conversion_skew_max_min_equal_to_freshness_rejected(tmp_path):
    """F1 の再発防止: 専用キーを freshness_max_min と同値に (誤って) 設定
    すると、skew 検証が freshness 検証に埋没して発火しなくなる (レビュー
    実測の再現条件そのもの)。起動時に弾く。"""
    with pytest.raises(ConfigError, match="conversion_skew_max_min"):
        load_settings(_with_datafeed(tmp_path, conversion_skew_max_min=20.0,
                                     freshness_max_min=20.0))


def test_conversion_skew_max_min_larger_than_freshness_rejected(tmp_path):
    with pytest.raises(ConfigError, match="conversion_skew_max_min"):
        load_settings(_with_datafeed(tmp_path, conversion_skew_max_min=30.0,
                                     freshness_max_min=20.0))


def test_empty_pairs_rejected(tmp_path):
    """空の pairs を設定検証で弾く。

    init / trade_loop の fail closed は `settings.pairs[0]` を確認対象に
    するため、ここが通ると IndexError で init が例外死する。検証で弾かれる
    ことをテストで固定しておく (min_length=1 が消えたら落ちる)。
    """
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["pairs"] = []
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError, match="pairs"):
        load_settings(p)


def test_invalid_display_timezone_rejected(tmp_path):
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["display_timezone"] = "Not/A_Real_Zone"
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError, match="not a known IANA timezone"):
        load_settings(p)


def test_plugin_signal_queue_settings_defaults_from_example():
    """プラン 7 Task 7: settings.yaml.example の値と PluginSettings 既定値の
    乖離を検出する (キー有無は extra="forbid" で検出できるが、値のドリフト
    は別に assert しないと見逃す)。"""
    s = load_settings(EXAMPLE)
    assert s.plugin.signal_requeue_max == 2
    assert s.plugin.signal_lease_min == 15
    assert s.plugin.signal_freshness_bars == 2
    # プラン 7 Task 8 追加分
    assert s.plugin.signal_min_interval_min == 10
    assert s.plugin.signal_daily_max == 12


def test_backtest_and_analysis_defaults():
    s = load_settings(EXAMPLE)
    assert s.backtest.holdout_months == 3
    assert s.backtest.initial_balance > 0
    assert s.backtest.eval_source == "none"
    assert s.datafeed.watch_symbols == []
    assert s.analysis.max_watch_symbols == 10
    assert "max_gap_pct" not in s.analysis.model_fields_set


@pytest.mark.parametrize("source", ["mt5", "none"])
def test_backtest_eval_source_accepts_import_source_or_unconfigured_source(source):
    raw = load_settings(EXAMPLE).model_dump()
    raw["backtest"]["eval_source"] = source

    assert Settings.model_validate(raw).backtest.eval_source == source


@pytest.mark.parametrize("source", ["yfinance", "unknown"])
def test_backtest_eval_source_rejects_non_import_source(source):
    raw = load_settings(EXAMPLE).model_dump()
    raw["backtest"]["eval_source"] = source

    with pytest.raises(ValidationError, match=r"dukascopy.*mt5"):
        Settings.model_validate(raw)


def test_watch_symbols_never_extend_pairs():
    """watch は取引対象ではない — pair enum / risk 検証との独立を実 assert でピン。"""
    # watch_symbols を足した settings でも:
    s = _settings_with(
        watch_symbols=["XAUUSD"], primary="mt5",
        mt5={"enabled": True, "bridge_url": "http://localhost:8812"})
    # ① 取引側の pair enum (共通 pair_param と取引意図の schema) は settings.pairs のみ。
    #    読み取り tool (get_ohlcv) は参照銘柄を読める (取引はできない)
    from agentic_fx.loops.summary import trade_intent_schema
    from agentic_fx.tools import market_tools
    from agentic_fx.tools.registry import ToolRegistry
    assert market_tools.pair_param(s)["pair"]["enum"] == list(s.pairs)
    assert trade_intent_schema(s.pairs)["properties"]["pair"]["enum"] == list(s.pairs)
    reg = ToolRegistry()
    reg.register_all(market_tools.build(MagicMock(), MagicMock(), s))
    schema = [t for t in reg.openai_tools(["get_ohlcv"])][0]
    enum = schema["function"]["parameters"]["properties"]["pair"]["enum"]
    assert enum == [*s.pairs, "XAUUSD"] and "XAUUSD" not in s.pairs
    # ② watch_symbols は risk.pair_rules の検証対象外 (load が通ること自体が証明)


def test_watch_symbols_capped_by_max():
    """選定基準⑤: 上限は設定バリデータで機械的に強制 (レビュー裁定)。"""
    with pytest.raises(ValidationError):
        _settings_with(watch_symbols=[f"SYM{i}" for i in range(11)])  # 11 > 10


def test_cache_retention_days_is_90_in_the_example_and_30_when_omitted():
    from agentic_fx.config import DatafeedSettings
    assert load_settings(EXAMPLE).datafeed.cache_retention_days == 90
    assert DatafeedSettings.model_fields["cache_retention_days"].default == 30


def test_cache_retention_days_must_be_positive(tmp_path):
    with pytest.raises(ConfigError, match="cache_retention_days"):
        load_settings(_with_datafeed(tmp_path, cache_retention_days=0))


def test_reflection_and_alert_defaults_from_example():
    s = load_settings(EXAMPLE)
    assert s.reflection.max_attempts == 2
    assert s.alert.consecutive_gate_reject == 10


def test_reflection_max_attempts_must_be_at_least_one():
    """Task 15: `ge=1` を落とすと `max_attempts: 0` が通り、抽出条件
    `a.attempts < 0` により **どの order も一度も振り返られなくなる**
    (無効化キーが増える)。設計書 D1 は上限の下限を 1 に固定する。"""
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["reflection"] = {"max_attempts": 0}
    with pytest.raises(ValidationError):
        Settings.model_validate(raw)


def test_alert_consecutive_gate_reject_must_be_at_least_one():
    """Task 17: `ge=1` を落とすと `consecutive_gate_reject: 0` が通り、
    却下が 1 本も無くても閾値を満たしてしまう (`count < 0` が常に偽) ため
    **区間ごとに必ず 1 通の誤通知**が出る。`reflection.max_attempts` 側と
    対称に下限を pin する (レビュー 1 周目 ローカル LLM)。"""
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["alert"] = {"consecutive_gate_reject": 0}
    with pytest.raises(ValidationError):
        Settings.model_validate(raw)


@pytest.mark.parametrize("section,key", [
    ("reflection", "max_attempts"), ("alert", "consecutive_gate_reject")])
def test_nested_unknown_key_rejected(section, key):
    """`ReflectionSettings` / `AlertSettings` の `_Strict` 継承の pin
    (レビュー 1 周目 ローカル LLM)。`test_unknown_top_level_key_rejected` は
    トップレベルしか見ないため、これらが `_Strict` を外しても生き残る。
    外れると **設定キーの打ち間違いが黙って既定値で動く**。"""
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw[section] = {key: 2, "typo_key": 1}
    with pytest.raises(ValidationError):
        Settings.model_validate(raw)


def test_every_nested_settings_type_forbids_unknown_keys():
    """入れ子設定型の `_Strict` 継承の pin (レビュー 2 周目 ローカル LLM)。
    `test_nested_unknown_key_rejected` は reflection / alert の 2 セクション
    しか見ないため、**それ以外の設定型が `_Strict` を外しても** 全テストが
    緑のまま通る (実測: `DatafeedSettings` / `ScheduleSettings` はフルスイート
    2066 passed のまま生存)。外れると **設定キーの打ち間違いが黙って既定値で
    動く** — 打ち間違えた側は「設定した」と思い込む。"""
    import inspect

    from pydantic import BaseModel

    from agentic_fx import config as cfg

    types = [o for _, o in inspect.getmembers(cfg, inspect.isclass)
             if issubclass(o, BaseModel) and o.__module__ == cfg.__name__]
    assert len(types) >= 10, types
    loose = [t.__name__ for t in types
             if t.model_config.get("extra") != "forbid"]
    assert loose == [], f"未知キーを拒否しない設定型: {loose}"


def test_settings_yaml_example_has_cli_runner_settings():
    s = load_settings(EXAMPLE)
    assert s.runner.claude.bin == "claude"
    assert s.runner.claude.credentials_file == "~/.claude/.credentials.json"
    assert s.runner.codex.bin
    assert s.runner.codex.provider == "chatgpt"
    assert s.runner.opencode.bin == "~/.opencode/bin/opencode"
    assert s.runner.cli_terminate_grace_sec > 0


def test_settings_yaml_example_has_improve_settings():
    s = load_settings(EXAMPLE)
    assert s.improve.parallel >= 1
    assert s.improve.mission_max_turns >= 1
    assert s.improve.mission_timeout_sec >= 60
    assert s.improve.llama_swap_verified is False
    assert "max_new_backlog_per_mission" not in s.improve.model_fields_set
    assert s.improve.backtest_rpc_timeout_sec > 0
    assert s.improve.accept_drain_sec == 30.0
    assert s.improve.archive_max_bytes == 200 * 1024 * 1024
    assert not hasattr(s.improve, "archive_max_missions")
    assert s.improve.research.max_searches >= 1


def test_improve_settings_archive_threshold_default_without_yaml():
    """`ImproveSettings` の既定値そのもの (yaml に無くても効く)。"""
    from agentic_fx.config import ImproveSettings

    s = ImproveSettings()
    assert s.archive_max_bytes == 200 * 1024 * 1024
    assert "archive_max_missions" not in ImproveSettings.model_fields


def test_settings_yaml_example_has_schedule_improve_at():
    s = load_settings(EXAMPLE)
    assert s.schedule.improve_at


# round2 #3 是正 (2026-08-29、verified-round2.md #3): `schedule.improve_at`
# に形式検証が無いと ImproveSupervisor.tick が毎tick ValueError を投げ、
# scheduler_thread の except Exception: が飲んで改善ループが恒久沈黙する。
# 裁定E (round2 最終是正、2026-08-29): `config._check_improve_at` は
# `fullmatch` で末尾改行付き入力を拒否する (M1 是正) が、その規約自体は
# 未 pin だった。"Sat 03:00\n" は `.match()` なら通ってしまう値。
@pytest.mark.parametrize("value", ["Saturday 03:00", "03:00", "Sat 03:00\n"])
def test_improve_at_is_validated_against_cadence_weekly(tmp_path, value):
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["schedule"]["improve"] = "weekly"
    raw["schedule"]["improve_at"] = value
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError):
        load_settings(p)


def test_improve_at_is_validated_against_cadence_daily(tmp_path):
    # cadence と組で見ることを固定する — 片方の正規表現だけ見る変異
    # (例えば常に _WEEKLY_AT_RE を使う) を殺す。"Sat 03:00" は
    # weekly の形式であって daily としては不正。
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["schedule"]["improve"] = "daily"
    raw["schedule"]["improve_at"] = "Sat 03:00"
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError):
        load_settings(p)


def test_improve_at_valid_values_pass_for_each_cadence(tmp_path):
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["schedule"]["improve"] = "weekly"
    raw["schedule"]["improve_at"] = "Sat 03:00"
    p1 = tmp_path / "s1.yaml"
    p1.write_text(yaml.safe_dump(raw))
    assert load_settings(p1).schedule.improve_at == "Sat 03:00"

    raw["schedule"]["improve"] = "daily"
    raw["schedule"]["improve_at"] = "03:00"
    p2 = tmp_path / "s2.yaml"
    p2.write_text(yaml.safe_dump(raw))
    assert load_settings(p2).schedule.improve_at == "03:00"


def test_runner_choice_backend_accepts_codex():
    from agentic_fx.config import RunnerChoice
    assert RunnerChoice(backend="codex", model="m").backend == "codex"


def test_runner_choice_backend_rejects_unknown_value():
    from agentic_fx.config import RunnerChoice
    with pytest.raises(ValidationError):
        RunnerChoice(backend="bogus", model="m")


def test_trade_backend_codex_is_rejected(tmp_path):
    """trade.backend=codex は起動時に拒否する (§1.4: codex は shell を
    外せない。trade worker は Landlock 無し + データ資格情報を持つ)。"""
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["runner"]["trade"]["backend"] = "codex"
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError, match="codex"):
        load_settings(p)


def test_improve_backend_codex_is_accepted(tmp_path):
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["runner"]["improve"]["backend"] = "codex"
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    s = load_settings(p)
    assert s.runner.improve.backend == "codex"


def test_codex_settings_extra_forbid():
    """既存 `_Strict` 継承規約 (未知キー拒否) が新規 config クラスにも
    適用されていることを pin する。"""
    from agentic_fx.config import CodexCliSettings
    with pytest.raises(ValidationError):
        CodexCliSettings(bin="/x/codex", unknown_key=1)


def test_improve_mission_timeout_sec_minimum_is_60():
    """Step 17 M5 killer: `ImproveSettings.mission_timeout_sec` は `ge=60`
    で下限を強制する (骨格 §1.4 の既定 3600 と `ge=60` は設計書 §1.4 逐語)。"""
    from agentic_fx.config import ImproveSettings
    with pytest.raises(ValidationError):
        ImproveSettings(mission_timeout_sec=59)


def test_improve_gate_default_requires_three_self_tests():
    """個人 YAML に gate 節が無くても安全な下限を維持する。"""
    from agentic_fx.config import ImproveSettings
    assert ImproveSettings().gate.min_test_functions == 3


def test_plugin_settings_pytest_timeout_sec_default():
    """6-A Step 1: pytest_timeout_sec の既定値が 300.0 であること。"""
    from agentic_fx.config import PluginSettings
    assert PluginSettings().pytest_timeout_sec == 300.0


def test_plugin_settings_pytest_timeout_sec_overridable():
    """6-A Step 1: pytest_timeout_sec がオーバーライド可能であること。"""
    from agentic_fx.config import PluginSettings
    assert PluginSettings(pytest_timeout_sec=60.0).pytest_timeout_sec == 60.0


def test_settings_yaml_example_has_pytest_timeout_sec():
    """6-A Step 1: settings.yaml.example に pytest_timeout_sec キーが含まれ、
    値が 300.0 であること。"""
    from agentic_fx.config import load_settings
    settings = load_settings(EXAMPLE)
    assert settings.plugin.pytest_timeout_sec == 300.0


def test_floor_config_defaults_f8_1():
    """[floor-config] T3 pin F8-1: `ImproveGateSettings` の 3 キー既定値
    (設計書 §6 T3 逐語)。"""
    from agentic_fx.config import ImproveGateSettings
    s = ImproveGateSettings()
    assert s.min_pf == 1.0
    assert s.require_positive_avg_r is True
    assert s.require_holdout_evaluable is False
    assert s.max_drawdown == 0.20
    assert s.max_trades_per_eval_bar == 0.25


@pytest.mark.parametrize("key", ["max_drawdown", "max_trades_per_eval_bar"])
@pytest.mark.parametrize("value", [0, -0.1, 1.0001, True, False, "0.2",
                                    float("nan"), float("inf")])
def test_floor_config_new_limits_are_strict_optional_unit_floats(key, value):
    from agentic_fx.config import ImproveGateSettings
    with pytest.raises(ValidationError):
        ImproveGateSettings(**{key: value})


def test_floor_config_new_limits_accept_null_and_yaml_integer_one():
    from agentic_fx.config import ImproveGateSettings
    assert ImproveGateSettings(max_drawdown=None,
                               max_trades_per_eval_bar=None).snapshot()["max_drawdown"] is None
    assert ImproveGateSettings(max_drawdown=1,
                               max_trades_per_eval_bar=1).max_drawdown == 1.0


def test_floor_config_example_keys_match_settings_type_f8_2():
    """[floor-config] T3 pin F8-2: `settings.yaml.example` の
    `improve.gate` のキー集合が `ImproveGateSettings` のフィールド集合と
    一致する (`_Strict` = extra forbid のため、片方だけの追記は起動時に
    ValidationError または既定値埋没のどちらかで気づかれずに終わる)。"""
    import yaml

    from agentic_fx.config import ImproveGateSettings

    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    example_keys = set(raw["improve"]["gate"].keys())
    model_keys = set(ImproveGateSettings.model_fields.keys())
    assert example_keys == model_keys


def test_floor_config_min_pf_rejects_negative_f8_3():
    """[floor-config] T3 pin F8-3: `min_pf` は負値を拒否する (`ge=0.0`)。"""
    from agentic_fx.config import ImproveGateSettings
    with pytest.raises(ValidationError):
        ImproveGateSettings(min_pf=-0.1)


def test_max_backtests_per_candidate_below_pairs_count_rejected_f8_5(tmp_path):
    """[floor-config] T3 pin F8-5: `improve.tool_budget
    .max_backtests_per_candidate < len(pairs)` は `ValidationError`
    (境界 `==` は通る、codex I10)。**`ge=1` 単体の既存制約では検出でき
    ない値** (2 pairs に対し 1) を使う — `max_backtests_per_candidate=0`
    は既存フィールド制約 (`ge=1`) だけで落ちてしまい、本 pin が検出したい
    「クロスフィールド」の欠落を見逃す。"""
    import yaml

    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["pairs"] = ["USDJPY", "EURUSD"]
    raw["risk"]["pair_rules"]["EURUSD"] = dict(raw["risk"]["pair_rules"]["USDJPY"])
    raw.setdefault("improve", {}).setdefault(
        "tool_budget", {})["max_backtests_per_candidate"] = 1
    with pytest.raises(ValidationError):
        Settings.model_validate(raw)


def test_max_backtests_per_candidate_equal_to_pairs_count_passes_f8_5b():
    """[floor-config] T3 pin F8-5 の境界対: `==` は通る。"""
    import yaml

    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["pairs"] = ["USDJPY", "EURUSD"]
    raw["risk"]["pair_rules"]["EURUSD"] = dict(raw["risk"]["pair_rules"]["USDJPY"])
    raw.setdefault("improve", {}).setdefault(
        "tool_budget", {})["max_backtests_per_candidate"] = 2
    Settings.model_validate(raw)  # ValidationError を投げない


def test_settings_round_trip_through_model_dump_keeps_decision_timeframe(tmp_path):
    """mission worker は親の `model_dump()` を `model_validate` し直す。判断足を 15m に
    した設定で、legacy の `trade_interval_min` が既定値 60 のまま dump されると再検証で
    起動拒否になる (2026-09-24 実機)。派生値を書き戻して往復できること。"""
    from agentic_fx.config import Settings
    raw = _base_settings_dict() if "_base_settings_dict" in globals() else None
    if raw is None:
        import yaml
        raw = yaml.safe_load(open("config/settings.yaml.example"))
    raw["datafeed"]["decision_timeframes"] = ["15m"]
    raw["datafeed"].pop("primary_intervals", None)
    raw.get("schedule", {}).pop("trade_interval_min", None)
    first = Settings.model_validate(raw)
    assert first.datafeed.decision_timeframe == "15m"
    assert "trade_interval_min" not in first.schedule.model_fields_set
    second = Settings.model_validate(first.model_dump())
    assert second.datafeed.decision_timeframe == "15m"
    assert second.datafeed.primary_intervals == ["15m"]


@pytest.mark.parametrize("value", [0, -1.0])
def test_dispatch_ceiling_sec_must_be_positive(value):
    import yaml

    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["worker"]["dispatch_ceiling_sec"] = value
    with pytest.raises(ValidationError, match="dispatch_ceiling_sec"):
        Settings.model_validate(raw)
    raw["worker"]["dispatch_ceiling_sec"] = 1800.0
    assert Settings.model_validate(raw).worker.dispatch_ceiling_sec == 1800.0


@pytest.mark.parametrize(
    ("context_timeframes", "reason"),
    [
        (["4h", "1h"], "context_timeframes must not include the decision timeframe"),
        (["4h", "1d"], "context_timeframes must be a subset of intervals"),
    ],
)
def test_context_timeframes_checks_every_element(context_timeframes, reason):
    with pytest.raises(ValidationError, match=reason):
        _settings_with(context_timeframes=context_timeframes)


def test_context_timeframes_compared_with_decision_timeframe_when_constructed_directly():
    datafeed = _settings_with().datafeed.model_dump()
    datafeed.update(intervals=["1m", "15m", "1h"], decision_timeframes=["15m"],
                    primary_intervals=["1h"], context_timeframes=["15m"])
    with pytest.raises(ValidationError,
                       match="context_timeframes must not include the decision timeframe"):
        DatafeedSettings.model_validate(datafeed)


def test_settings_without_api_block_uses_enabled_default():
    raw = load_settings(EXAMPLE).model_dump()
    raw.pop("api")
    s = Settings.model_validate(raw)
    assert s.api.enabled is True
    assert s.api.socket_path == "data/run/api.sock"


def test_notify_improve_events_defaults_to_true_and_example_states_it():
    assert load_settings(EXAMPLE).notify.improve_events is True
    raw = load_settings(EXAMPLE).model_dump()
    raw["notify"].pop("improve_events")
    assert Settings.model_validate(raw).notify.improve_events is True
    assert "  improve_events: true" in EXAMPLE.read_text()


@pytest.mark.parametrize("value", ["false", 0, 1, "yes", None])
def test_notify_improve_events_rejects_non_bool(value):
    raw = load_settings(EXAMPLE).model_dump()
    raw["notify"]["improve_events"] = value
    with pytest.raises(ValidationError):
        Settings.model_validate(raw)


def test_notify_improve_events_false_is_accepted():
    raw = load_settings(EXAMPLE).model_dump()
    raw["notify"]["improve_events"] = False
    assert Settings.model_validate(raw).notify.improve_events is False


def test_baseline_gate_is_not_a_settings_key():
    import yaml
    from agentic_fx.config import ImproveSettings

    s = ImproveSettings()
    assert "baseline_gate" not in ImproveSettings.model_fields
    assert s.baseline_replay_wall_clock_max_sec == 300
    ex = load_settings(EXAMPLE).improve
    assert "baseline_gate" not in ImproveSettings.model_fields
    assert ex.baseline_replay_wall_clock_max_sec == 300
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["improve"]["baseline_gate"] = "enforce"
    with pytest.raises(ValidationError, match="baseline_gate"):
        Settings.model_validate(raw)


def test_indicator_duplicate_mode_is_not_a_settings_key():
    import yaml
    from agentic_fx.config import ImproveSettings
    assert "indicator_duplicate_mode" not in ImproveSettings.model_fields
    assert ImproveSettings().indicator_similar_corr == 0.98
    assert ImproveSettings().indicator_fixture_wall_clock_max_sec == 60
    ex = load_settings(EXAMPLE).improve
    assert "indicator_duplicate_mode" not in ImproveSettings.model_fields
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["improve"]["indicator_duplicate_mode"] = "enforce"
    with pytest.raises(ValidationError, match="indicator_duplicate_mode"):
        Settings.model_validate(raw)


@pytest.mark.parametrize("value", ["off", "Shadow", "ENFORCE", True, 0, None])
def test_baseline_gate_rejects_other_modes(value):
    with pytest.raises(ValidationError):
        Settings.model_validate({**load_settings(EXAMPLE).model_dump(),
                                 "improve": {**load_settings(EXAMPLE).improve.model_dump(),
                                             "baseline_gate": value}})


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), "300"])
def test_baseline_replay_wall_clock_rejects_bad_values(value):
    from agentic_fx.config import ImproveSettings

    with pytest.raises(ValidationError):
        ImproveSettings(baseline_replay_wall_clock_max_sec=value)


def _example_raw_without_econ() -> dict:
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw.pop("econ")
    return raw


def test_econ_section_is_optional_and_defaults_to_the_window_rule():
    s = Settings.model_validate(_example_raw_without_econ())
    assert (s.econ.window.importance_min, s.econ.window.before_min,
            s.econ.window.after_min) == (3, 30, 15)
    assert s.econ.signal_capacity_daily_max is None
    raw = _example_raw_without_econ()
    raw["econ"] = {"signal_capacity_daily_max": 5}
    s = Settings.model_validate(raw)
    assert s.econ.window.importance_min == 3
    assert s.econ.signal_capacity_daily_max == 5


def test_example_states_the_econ_window_defaults_and_the_schema_is_v11():
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    assert raw["schema_version"] == CURRENT_SCHEMA_VERSION == 11
    assert raw["econ"] == {"window": {"importance_min": 3, "before_min": 30,
                                      "after_min": 15}}
    s = load_settings(EXAMPLE)
    assert s.econ.model_dump() == Settings.model_validate(
        _example_raw_without_econ()).econ.model_dump()
    assert "  # signal_capacity_daily_max:" in EXAMPLE.read_text(encoding="utf-8")


def test_v4_to_v5_migration_does_not_inject_econ():
    from agentic_fx.setup.settings_migrate import migrate
    v4 = (Path(__file__).resolve().parent / "fixtures" / "settings_examples"
          / "v4.yaml").read_text(encoding="utf-8")
    result = migrate(v4)
    assert result.ok
    import yaml
    assert "econ" not in yaml.safe_load(result.text)
    assert "econ:" not in result.text


@pytest.mark.parametrize("window", [
    {"importance_min": 0}, {"importance_min": 4}, {"before_min": -1},
    {"after_min": -1}, {"importance_min": 2.0}, {"before_min": "30"},
    {"after_min": True}, {"importance_min": None}, {"unknown_key": 1},
])
def test_econ_window_out_of_range_is_rejected_before_start(tmp_path, window):
    import yaml
    raw = _example_raw_without_econ()
    raw["econ"] = {"window": window}
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError):
        load_settings(p)


@pytest.mark.parametrize("window", [
    {"importance_min": 1, "before_min": 0, "after_min": 0},
    {"importance_min": 3, "before_min": 240, "after_min": 240},
])
def test_econ_window_accepts_boundary_values(window):
    raw = _example_raw_without_econ()
    raw["econ"] = {"window": window}
    s = Settings.model_validate(raw)
    assert s.econ.window.model_dump() == window


@pytest.mark.parametrize("value", [0, -1, 1.5, 2.0, "10", True, False])
def test_signal_capacity_daily_max_must_be_an_integer_of_at_least_one(
        tmp_path, value):
    import yaml
    raw = _example_raw_without_econ()
    raw["econ"] = {"signal_capacity_daily_max": value}
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError):
        load_settings(p)


def test_signal_capacity_daily_max_accepts_one_and_is_not_compared_here():
    raw = _example_raw_without_econ()
    raw["econ"] = {"signal_capacity_daily_max": 1}
    assert Settings.model_validate(raw).econ.signal_capacity_daily_max == 1
    raw["econ"] = {"signal_capacity_daily_max": 10_000_000}
    assert (Settings.model_validate(raw).econ.signal_capacity_daily_max
            == 10_000_000)


def test_econ_settings_survive_the_worker_model_dump_round_trip():
    raw = _example_raw_without_econ()
    raw["econ"] = {"window": {"importance_min": 2, "before_min": 5,
                              "after_min": 7},
                   "signal_capacity_daily_max": 300}
    s = Settings.model_validate(raw)
    again = Settings.model_validate(s.model_dump())
    assert again.econ == s.econ


def test_friday_swing_cutoff_limit_is_derived_from_rollover_and_margin():
    from datetime import date, datetime

    from agentic_fx.core import fx_time

    rollover = datetime.combine(date(2026, 1, 1), fx_time.ROLLOVER_NY)
    assert fx_time.FRIDAY_SWING_CUTOFF_LIMIT_NY == (
        rollover - fx_time.SWING_CUTOFF_MARGIN).time()
    assert fx_time.FRIDAY_SWING_CUTOFF_LIMIT_NY.hour == 16


# ---- datafeed.mt5.history_executor_url ------------------------------------------

def _mt5_raw(**mt5):
    import yaml
    raw = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    raw["datafeed"]["mt5"] = {"enabled": False, "bridge_url": "http://bridge.invalid", **mt5}
    return raw


def test_history_executor_url_defaults_to_none_and_never_falls_back_to_bridge_url():
    s = load_settings(EXAMPLE)
    assert s.datafeed.mt5.history_executor_url is None
    assert s.datafeed.mt5.bridge_url and s.datafeed.mt5.history_executor() is None


def test_history_executor_url_accepts_an_http_url_and_rejects_other_values():
    mt5 = Settings.model_validate(_mt5_raw(history_executor_url="http://exec.invalid:8813")
                                  ).datafeed.mt5
    assert mt5.history_executor() == "http://exec.invalid:8813"
    for bad in ("ftp://x", "exec.invalid", ""):
        with pytest.raises(ValidationError):
            Settings.model_validate(_mt5_raw(history_executor_url=bad))


def test_history_executor_url_is_not_shown_in_repr_str_dump_or_json():
    canary = "http://" + "exec-" + "canary.invalid:8813"
    s = Settings.model_validate(_mt5_raw(history_executor_url=canary))
    for text in (repr(s), str(s), repr(s.datafeed.mt5), s.datafeed.mt5.model_dump_json(),
                 str(s.model_dump()), s.model_dump_json()):
        assert canary not in text
    assert s.datafeed.mt5.history_executor() == canary


def test_history_executor_url_is_excluded_from_the_settings_dump_sent_to_workers():
    import json
    canary = "http://" + "exec-" + "canary.invalid:8813"
    s = Settings.model_validate(_mt5_raw(history_executor_url=canary))
    dumped = s.model_dump()
    assert "history_executor_url" not in dumped["datafeed"]["mt5"]
    assert canary not in json.dumps(dumped)

@pytest.mark.parametrize('kind', ['scheme', 'type', 'space'])
def test_history_executor_validation_errors_hide_input(kind):
    import yaml
    from agentic_fx.config import Mt5Settings, ConfigError, load_settings_text
    canary = 'secret-' + 'canary-429'
    bad = {'scheme': 'ftp://user:' + canary + '@host/x',
           'type': int('829' + '374'), 'space': ' ftp://user:' + canary + '@host/x '}[kind]
    marker = str(bad) if kind == 'type' else canary
    with pytest.raises(ValidationError) as direct:
        Mt5Settings.model_validate({'history_executor_url': bad})
    assert marker not in str(direct.value)
    with pytest.raises(ConfigError) as nested:
        load_settings_text(yaml.safe_dump(_mt5_raw(history_executor_url=bad)))
    for item in (nested.value, nested.value.__cause__, nested.value.__context__):
        assert marker not in str(item)
        assert marker[:8] not in str(item)

@pytest.mark.parametrize('kind', ['field', 'other', 'model'])
def test_secret_is_absent_from_all_settings_error_links(kind):
    import yaml
    from agentic_fx.config import ConfigError, load_settings_text
    canary = 'secret' + '87'
    raw = _mt5_raw(history_executor_url='https://user:' + canary + '@host/x')
    if kind == 'field':
        raw['datafeed']['mt5']['history_executor_url'] = 'ftp://user:' + canary + '@host/x'
    elif kind == 'other':
        raw['risk'] = 123
    else:
        raw = {'datafeed': {'mt5': {'history_executor_url':
               canary}}}
    with pytest.raises(ConfigError) as exc:
        load_settings_text(yaml.safe_dump(raw))
    if kind == 'model':
        assert 'primary_source_required' in str(exc.value)
    for item in (exc.value, exc.value.__cause__, exc.value.__context__):
        assert canary not in str(item)
        assert canary[:8] not in str(item)


def test_settings_error_without_secret_keeps_original_validation_display():
    import yaml
    from agentic_fx.config import ConfigError, load_settings_text
    raw = _mt5_raw()
    raw['risk'] = 123
    with pytest.raises(ValidationError) as expected:
        Settings.model_validate(raw)
    with pytest.raises(ConfigError) as actual:
        load_settings_text(yaml.safe_dump(raw))
    assert str(actual.value) == str(expected.value)


def test_settings_secret_error_reports_location_without_input():
    import yaml
    from agentic_fx.config import ConfigError, load_settings_text
    canary = 'secret' + '87'
    raw = _mt5_raw(history_executor_url='https://user:' + canary + '@host/x')
    raw['risk'] = 123
    with pytest.raises(ConfigError) as exc:
        load_settings_text(yaml.safe_dump(raw))
    assert 'risk:' in str(exc.value)
    assert 'input_value' not in str(exc.value)
    assert canary not in str(exc.value)
    assert canary[:8] not in str(exc.value)


def _with_market_map(symbols: dict):
    raw = yaml.safe_load(Path("config/settings.yaml.example").read_text(encoding="utf-8"))
    raw["market_map"] = {"symbols": symbols}
    return Settings.model_validate(raw)


def test_market_map_symbols_are_empty_by_default_and_may_overlap_the_trading_pairs():
    assert _with_market_map({}).market_map.symbols == {}
    named = {"JPY": "USDJPY", "GBP": "GBPUSD.a", "CHF": "usdchf"}
    assert _with_market_map(named).market_map.symbols == named


@pytest.mark.parametrize("symbols,word", [
    ({"USD": "USDUSD"}, "literal_error"),
    ({"SEK": "USDSEK"}, "literal_error"),
    ({"GBP": "EURUSD"}, "market_map_symbol_mismatch"),
    ({"GBP": "EURGBP"}, "market_map_symbol_mismatch"),
    ({"GBP": "USDGBP"}, "market_map_symbol_mismatch"),
    ({"JPY": "JPYUSD"}, "market_map_symbol_mismatch"),
    ({"EUR": "EUR.USD"}, "market_map_symbol_mismatch"),
    ({"GBP": "GBPUSD" + "x" * 27}, "market_map_symbol_mismatch"),
    ({"GBP": "GBPUSDAUDUSD", "AUD": "GBPUSDAUDUSD"}, "market_map_symbols_duplicate"),
])
def test_market_map_symbols_reject_other_currencies_wrong_names_and_duplicates(symbols, word):
    with pytest.raises(ValidationError) as caught:
        _with_market_map(symbols)
    assert word in str(caught.value)


def test_market_map_names_follow_the_dollar_position_of_the_calculation():
    from agentic_fx.core.market_map import DOLLAR_POSITION

    for currency, position in DOLLAR_POSITION.items():
        pair = currency + "USD" if position == "quote" else "USD" + currency
        for name in (pair, pair + ".a", "m" + pair):
            assert _with_market_map({currency: name}).market_map.symbols == {currency: name}
        with pytest.raises(ValidationError, match="market_map_symbol_mismatch"):
            _with_market_map({currency: pair[3:] + pair[:3]})
