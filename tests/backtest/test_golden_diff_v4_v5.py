"""golden-v4 → v5 の許容差分だけを機械分類する。

v5 は保護を足の時刻順に判定する規則。この区間では注文・成績・資金曲線は変わらず、口座の
記録だけが、決済の前 (含み損益) から決済の後 (確定した残高) の値に替わる。
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

GOLDEN_DIR = Path(__file__).parent / "golden"


def _load(name: str) -> dict:
    return json.loads((GOLDEN_DIR / name).read_text(encoding="utf-8"))


def _classify(v4: dict, v5: dict) -> dict:
    assert set(v4) == set(v5)
    for key in set(v4) - {"metrics", "snapshots"}:
        assert json.dumps(v4[key], sort_keys=True) == json.dumps(v5[key], sort_keys=True), key
    assert v4["metrics"] == {**v5["metrics"], "replay_rules": 2}
    assert v5["metrics"]["replay_rules"] == 3
    assert len(v4["snapshots"]) == len(v5["snapshots"])
    closed_at = {o["closed_at"] for o in v5["orders"] if o["closed_at"]}
    at_close, hwm_only = set(), 0
    for old, new in zip(v4["snapshots"], v5["snapshots"]):
        if old == new:
            continue
        changed = {k for k in old if old[k] != new[k]}
        if new["ts"] in closed_at:
            assert changed <= {"balance", "equity", "hwm"}
            assert new["balance"] == new["equity"]      # 決済の後: 含み損益は無い
            at_close.add(new["ts"])
        else:
            assert changed == {"hwm"} and new["ts"] > max(at_close)
            hwm_only += 1
    assert at_close == closed_at
    return {"closing_ticks": len(at_close), "rebased_hwm_after_the_trip": hwm_only}


def test_v4_to_v5_diff_is_fully_classified():
    out = _classify(_load("golden-v4.json"), _load("golden-v5.json"))
    assert out["closing_ticks"] == 3


@pytest.mark.parametrize("mutation", ["order", "metric", "equity_away_from_a_close", "extra_row"])
def test_unclassified_differences_are_rejected(mutation):
    v4, bad = _load("golden-v4.json"), copy.deepcopy(_load("golden-v5.json"))
    if mutation == "order":
        bad["orders"][0]["close_price"] += 0.01
    elif mutation == "metric":
        bad["metrics"]["pf"] = 9.9
    elif mutation == "equity_away_from_a_close":
        bad["snapshots"][0]["equity"] -= 1
    else:
        bad["snapshots"].append(dict(bad["snapshots"][0]))
    with pytest.raises(AssertionError):
        _classify(v4, bad)
