"""golden-v3 → v4 の許容差分だけを機械分類する。

v4 は DD を止めず記録のみにする規則。作動後の拒否が消え、口座の流れに
作動の cut snapshot が 1 行増える。
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

GOLDEN_DIR = Path(__file__).parent / "golden"
UNCHANGED = {"orders", "equity_curve", "start", "end", "first_decision_at",
             "fallback_spread_used"}


def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _load(name: str) -> dict:
    return json.loads((GOLDEN_DIR / name).read_text(encoding="utf-8"))


def _classify(v3: dict, v4: dict) -> dict:
    assert set(v3) - set(v4) == {"kill_switch_events"}
    assert set(v4) <= set(v3)
    for key in UNCHANGED:
        assert _canonical(v4[key]) == _canonical(v3[key]), key
    # 指標: kill_switch_latches が dd_trips + replay_rules に替わり、他は不変
    assert set(v3["metrics"]) - set(v4["metrics"]) == {"kill_switch_latches"}
    assert set(v4["metrics"]) - set(v3["metrics"]) == {"dd_trips", "replay_rules"}
    assert type(v4["metrics"]["dd_trips"]) is int
    assert v4["metrics"]["dd_trips"] == v3["metrics"]["kill_switch_latches"]
    assert v4["metrics"]["replay_rules"] == 2
    for key, value in v3["metrics"].items():
        if key != "kill_switch_latches":
            assert _canonical(v4["metrics"][key]) == _canonical(value), key
    # 口座の流れ: v3 の行は順序・内容とも残り、増えるのは作動の cut だけ
    extra = [r for r in v4["snapshots"] if r["source"] == "auto_dd_cut"]
    rest = [r for r in v4["snapshots"] if r["source"] != "auto_dd_cut"]
    assert len(extra) == v4["metrics"]["dd_trips"]
    assert len(rest) == len(v3["snapshots"])
    cut_ts = extra[0]["ts"] if extra else None
    hwm_changed = 0
    for new, old in zip(rest, v3["snapshots"]):
        strip = lambda r: {k: v for k, v in r.items() if k not in ("id", "hwm")}
        assert strip(new) == strip(old)
        if new["hwm"] != old["hwm"]:
            # 作動以後の仮想 HWM の付け直しだけが差になる
            assert new["ts"] >= cut_ts and new["hwm"] < old["hwm"]
            hwm_changed += 1
    assert hwm_changed > 0
    return {"removed_kill_switch_events": len(v3["kill_switch_events"]),
            "metric_key_swap": 1, "added_cut_snapshots": len(extra),
            "changed_orders": 0, "unclassified": 0}


def test_v3_to_v4_diff_is_fully_classified():
    out = _classify(_load("golden-v3.json"), _load("golden-v4.json"))
    assert out["added_cut_snapshots"] == 1
    assert out["changed_orders"] == 0 and out["unclassified"] == 0
    assert out["removed_kill_switch_events"] == 1


@pytest.mark.parametrize("mutation", [
    "order", "metric", "extra_snapshot", "latches_back", "events_back"])
def test_unclassified_differences_are_rejected(mutation):
    v3, v4 = _load("golden-v3.json"), _load("golden-v4.json")
    bad = copy.deepcopy(v4)
    if mutation == "order":
        bad["orders"][0]["status"] = "x"
    elif mutation == "metric":
        bad["metrics"]["pf"] = 9.9
    elif mutation == "extra_snapshot":
        bad["snapshots"].append(dict(bad["snapshots"][0], source="paper"))
    elif mutation == "latches_back":
        bad["metrics"]["kill_switch_latches"] = 1
    else:
        bad["kill_switch_events"] = []
    with pytest.raises(AssertionError):
        _classify(v3, bad)
