"""承認の頁の字数の上限では、取引の頻度と時間足をほかの節より先に落とす。"""
from __future__ import annotations

import json

import pytest

from afx_ops import reevaluation_text
from afx_ops.metric_words import without_frequency
from afx_ops.web import render

from tests.web.test_approval_page_budget import DETAIL, change_data, make_change

ROW = {"pair": "USDJPY", "trades": 132, "pf": 1.2, "avg_r": 0.1, "eval_days": 365,
       "month_blocks": 12, "month_blocks_active": 11, "month_blocks_peak": 20}


def _page(detail, change):
    data = change_data(change)
    return render.render_approval(detail, data, "overview").decode("utf-8") + render.render_approval(
        detail, data, "result").decode("utf-8") + render.render_approval(
        detail, data, "change").decode("utf-8")


def _case(count):
    change = make_change()
    change["params"] = {"items": [{"key": f"params.value_{n}", "old": "a" * 60, "new": "b" * 60}
                                  for n in range(count)],
                        "omitted": 0, "invalid_keys": 0, "flatten_omitted": 0, "reason": None}
    change["performance"] = {"in_sample": [ROW] * 12, "holdout": [ROW] * 12}
    detail = json.loads(json.dumps(DETAIL))
    detail.update(eval_timeframe="1h", base_interval="5m")
    return detail, change


def test_additions_never_cost_the_page_anything():
    seen = set()
    for count in range(0, 120):
        detail, change = _case(count)
        plain = without_frequency({**detail, "change": change})
        body = _page(detail, change)
        base = _page({key: value for key, value in plain.items() if key != "change"},
                     plain["change"])
        assert body.count("params.value_") == base.count("params.value_"), count
        seen.add(("月に約" in body, render.FREQUENCY_OMITTED in body))
    assert (True, False) in seen and (False, True) in seen, seen


def _reevaluation_case(warning):
    detail, change = _case(40)
    detail["candidate_origin"] = "reevaluation"
    detail["warnings"] = [{"code": "floor_failed", "text": "x" * 400} for _ in range(warning)]
    metrics = {key: value for key, value in ROW.items() if key != "pair"}
    detail["reevaluation"] = {
        "name": "sma_cross", "reevaluates_approval_id": 3, "eval_timeframe": "1h",
        "previous_at": None, "eval_now": None, "rules_differ": False, "period": "differs",
        "rows": [{"pair": f"PAIR{n:02d}", "scope": scope, "current": metrics,
                  "previous": {"metrics": metrics, "source": "run", "run_id": 123456}}
                 for n in range(6) for scope in ("in_sample", "holdout")]}
    return detail, change


@pytest.mark.parametrize("warning", range(0, 40, 2))
def test_additions_never_drop_another_section_of_the_page(monkeypatch, warning):
    detail, change = _reevaluation_case(warning)
    body = _page(detail, change)
    for module in (render, reevaluation_text):
        monkeypatch.setattr(module, "frequency_items", lambda *args, **kwargs: [])
    monkeypatch.setattr(render, "timeframe_text", lambda *args, **kwargs: None)
    base = _page(detail, change)
    for marker in ("params.value_", "PAIR", "trades=", "x" * 400):
        assert body.count(marker) >= base.count(marker), marker
    assert body.count(render.EXTRA_OMITTED_SECTION) <= base.count(render.EXTRA_OMITTED_SECTION)
    assert ("Output clipped" in body) == ("Output clipped" in base)


def _stub(**changes):
    values = {"shrunk": (0,), "omitted_tabs": frozenset(), "extras": [("overview", "節")],
              "clipped": False, **changes}
    return type("Page", (), values)()


@pytest.mark.parametrize("worse", [
    {"shrunk": (1,)}, {"omitted_tabs": frozenset({"overview"})}, {"extras": []},
    {"clipped": True}])
def test_the_page_rejects_a_form_that_loses_something(worse):
    assert render._keeps_page(_stub(), _stub())
    assert not render._keeps_page(_stub(**worse), _stub())
