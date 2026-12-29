"""上乗せの結果と向きの検査結果の見本。形は `measure_excess` と `check_directions` の戻り値。"""
import copy

EXCESS = {
    "rules": 1, "value": 0.06, "interval": [-0.01, 0.13], "proposals": 1400,
    "scored": 1341, "reason": None,
    "skipped": {"no_bar": 59, "no_tp": 0, "crossed": 0},
    "unscorable_share": 0.0, "baseline_unscorable_share": 0.0,
    "spread_filled_share": 0.17,
    "by_direction": {
        "long": {"proposals": 1300, "scored": 1241, "mean_r": 0.10,
                 "baseline_r": 0.03, "value": 0.07},
        "short": {"proposals": 100, "scored": 100, "mean_r": 0.05,
                  "baseline_r": 0.02, "value": 0.03}},
    "limits": {"min_scored": 30, "max_unscorable_share": 0.05,
               "timeout_seconds": 60, "width_groups": 5,
               "bootstrap_draws": 2000, "max_empty_draw_share": 0.1},
}

DIRECTIONS = {
    "declared": ["long", "short"], "proposals": {"long": 1300, "short": 100},
    "limit_proposals": 0, "findings": [], "min_proposals": 10,
}


def stored(**changes) -> dict:
    """承認 payload に残る形。"""
    out = copy.deepcopy(EXCESS)
    out.update(declared=["long", "short"], direction_proposals={"long": 1300, "short": 100},
               limit_proposals=0, findings=[], tried_versions={"USDJPY": 801})
    out["limits"].update(min_direction_proposals=10, max_failing_value=0)
    out.update(changes)
    return out
