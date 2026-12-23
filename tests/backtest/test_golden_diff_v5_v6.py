"""指値のない固定履歴では再生版以外の値が変わらない。"""
import json
from pathlib import Path


def test_v5_to_v6_changes_only_replay_rule_version():
    root = Path(__file__).parent / "golden"
    old = json.loads((root / "golden-v5.json").read_text())
    new = json.loads((root / "golden-v6.json").read_text())
    assert old["metrics"]["replay_rules"] == 3
    assert new["metrics"]["replay_rules"] == 4
    new["metrics"]["replay_rules"] = 3
    assert new == old
