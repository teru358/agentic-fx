"""設定の数値は有限だけを受ける。無限大は `gt` を通り、上限の検査を無効にする。"""
from pathlib import Path

import pytest
import yaml

from agentic_fx import config
from agentic_fx.config import ConfigError, load_settings_text

EXAMPLE = (Path(__file__).parents[1] / "config" / "settings.yaml.example").read_text("utf-8")


@pytest.mark.parametrize("value", [".inf", "-.inf", ".nan"])
@pytest.mark.parametrize("path", [
    "risk.rr_min", "risk.max_total_risk_pct", "risk.max_leverage",
    "risk.daily_loss_limit_pct", "risk.limit_deviation_pct", "risk.max_slippage_pct",
    "risk.commission_per_lot", "risk.pair_rules.USDJPY.assumed_spread_pips",
    "risk.pair_rules.USDJPY.sl_distance_max_pips", "paper.starting_balance",
    "worker.snapshot_max_age_sec",
])
def test_non_finite_numbers_are_refused(path, value):
    raw = yaml.safe_load(EXAMPLE)
    *parents, key = path.split(".")
    node = raw
    for name in parents:
        node = node.setdefault(name, {})
    node[key] = yaml.safe_load(value)
    with pytest.raises(ConfigError, match=key):
        load_settings_text(yaml.safe_dump(raw))


def test_every_settings_model_refuses_non_finite_numbers():
    def models(cls):
        for sub in cls.__subclasses__():
            yield sub
            yield from models(sub)
    found = list(models(config._Strict))
    assert config.RiskSettings in found
    assert all(m.model_config.get("allow_inf_nan") is False for m in found)


def test_the_example_still_loads():
    load_settings_text(EXAMPLE)
