"""比較で見つかった警告と照合先を承認依頼 payload の欄にする関数と、agent へ返す
`approval_pending` の投影の文法。"""
from __future__ import annotations

import pytest

from agentic_fx import improve_notice_codes as codes
from agentic_fx.loops import improve_quality as quality
from agentic_fx.loops.improve_context import (
    approval_pending_last_result, project_last_result)

LOGIC = {"kind": "logic", "source": "deployed", "name": "alpha"}


def test_nothing_found_leaves_the_payload_untouched():
    assert quality.quality_payload_fields({"gate_warnings": ["x"]}, [], []) == {}


def test_new_warnings_are_added_after_the_stored_ones_without_dropping_any():
    payload = {"gate_warnings": ["scale_dependent", "bogus", 3]}
    out = quality.quality_payload_fields(
        payload, ["duplicate_logic", "scale_dependent", "family_match"], [LOGIC])
    assert out["gate_warnings"] == [
        "scale_dependent", "duplicate_logic", "family_match"]
    assert out["quality_matches"] == [LOGIC]
    assert "quality_matches_omitted" not in out
    assert out["quality_matches"][0] is not LOGIC


def test_every_vocabulary_word_fits_and_a_foreign_word_is_dropped():
    words = sorted(codes.INDICATOR_PAYLOAD_WARNING_CODES)
    out = quality.quality_payload_fields({}, [*words, "made_up"], [])
    assert out["gate_warnings"] == words


def test_matches_are_capped_and_the_omitted_count_is_recorded():
    rows = [dict(LOGIC, name=f"n{i}") for i in range(20)]
    out = quality.quality_payload_fields({}, ["duplicate_logic"], rows)
    assert out["quality_matches"] == rows[:codes.QUALITY_MAX_MATCHES]
    assert out["quality_matches_omitted"] == 4


# --- agent への投影 -----------------------------------------------------------

def test_the_stored_form_lists_fixed_words_in_a_fixed_order():
    assert approval_pending_last_result(7) == "approval_pending:7"
    assert approval_pending_last_result(
        7, ["family_match", "scale_dependent", "duplicate_logic",
            "indicator_duplicate"], "alpha") == (
        "approval_pending:7;warn=indicator_duplicate,duplicate_logic,"
        "family_match:alpha")
    assert approval_pending_last_result(
        7, ["duplicate_metrics", "comparison_unavailable"]) == (
        "approval_pending:7;warn=duplicate_metrics,comparison_unavailable")


def test_a_family_name_that_is_not_a_plain_name_is_not_stored():
    assert approval_pending_last_result(
        7, ["family_match"], "Bad Name") == "approval_pending:7;warn=family_match"


@pytest.mark.parametrize("stored,expected", [
    ("approval_pending:7;warn=duplicate_logic,duplicate_metrics",
     "approval_pending (警告: duplicate_logic, duplicate_metrics)"),
    ("approval_pending:7;warn=duplicate_metrics,duplicate_logic",
     "approval_pending (警告: duplicate_logic, duplicate_metrics)"),
    ("approval_pending:7;warn=duplicate_logic,duplicate_logic",
     "approval_pending (警告: duplicate_logic)"),
    ("approval_pending:7;warn=scale_dependent,duplicate_logic",
     "approval_pending (警告: duplicate_logic)"),
    ("approval_pending:7;warn=made_up", "approval_pending"),
    ("approval_pending:7;warn=family_match:alpha",
     "approval_pending (警告: family_match:alpha)"),
    ("approval_pending:7;warn=family_match:other",
     "approval_pending (警告: family_match)"),
    ("approval_pending:7;warn=family_match:Bad-Name", "approval_pending"),
    ("approval_pending:7;warn=family_match:bad_name_9",
     "approval_pending (警告: family_match)"),
    ("approval_pending:7;warn=duplicate_logic:alpha",
     "approval_pending"),
    ("approval_pending:7;warn=indicator_duplicate,comparison_unavailable",
     "approval_pending (警告: indicator_duplicate, comparison_unavailable)"),
    # 文法に合わない値は従来どおり語頭へ畳む
    ("approval_pending:7 extra", "approval_pending"),
    ("approval_pending:7;warn=duplicate_logic extra", "approval_pending"),
    ("approval_pending:7;warn=", "approval_pending"),
    ("approval_pending:x;warn=duplicate_logic", "approval_pending"),
    ("approval_pending;warn=duplicate_logic", "unclassified"),
    ("approval_pending:7;warn=duplicate_logic;warn=family_match",
     "approval_pending"),
    ("approval_pending:7", "approval_pending"),
])
def test_the_projection_keeps_only_allowed_elements(stored, expected):
    assert project_last_result(stored, deployed_names={"alpha"}) == expected


def test_the_projection_never_returns_a_name_that_is_not_deployed():
    out = project_last_result(
        "approval_pending:7;warn=family_match:secret_name", deployed_names=set())
    assert out == "approval_pending (警告: family_match)"
    assert "secret_name" not in out
