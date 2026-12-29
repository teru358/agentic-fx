import json
from pathlib import Path


def test_v10_changes_only_the_replay_rules_number():
    """日次決済の時刻の規則を替えても、期限にかからない再生の結果は変わらない。"""
    root = Path(__file__).parent / 'golden'
    old = json.loads((root / 'golden-v9.json').read_text())
    new = json.loads((root / 'golden-v10.json').read_text())
    assert old['metrics'].pop('replay_rules') == 6
    assert new['metrics'].pop('replay_rules') == 7
    assert new == old
