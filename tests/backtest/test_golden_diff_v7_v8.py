"""参照系列を使わない固定履歴では、再生の規則の版以外の値が変わらない。"""
import json
from pathlib import Path


def test_v7_to_v8_changes_only_replay_rule_version():
    root = Path(__file__).parent / "golden"
    old = json.loads((root / "golden-v7.json").read_text())
    new = json.loads((root / "golden-v8.json").read_text())
    assert old["metrics"]["replay_rules"] == 4
    assert new["metrics"]["replay_rules"] == 5
    new["metrics"]["replay_rules"] = 4
    assert new == old
