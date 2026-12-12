"""対話 shell に承認・保護の回復の操作は無いので、製品の文面と運用文書がそれを案内しない。"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
REMOVED_PROMPT_FORM = re.compile(
    r"afx>\s*(?:approve|reject|approval\s+(?:retry|list)|killswitch|data\s+resume)")
REMOVED_SHELL_GUIDE = re.compile(r"対話シェルで\s*`?(?:approval|approve|reject)")
SERVICE_SHELL_GUIDE = "サービスの対話シェルで"


def _files():
    for base in (REPO / "src", REPO / "afx-ops"):
        yield from (path for path in base.rglob("*.py") if "__pycache__" not in path.parts)
    for path in (REPO / "docs" / "operations").rglob("*.md"):
        if "archive" not in path.relative_to(REPO / "docs" / "operations").parts:
            yield path


def _hits(pattern):
    found = []
    for path in _files():
        text = path.read_text(encoding="utf-8")
        for number, line in enumerate(text.splitlines(), 1):
            if pattern.search(line):
                found.append(f"{path.relative_to(REPO)}:{number}: {line.strip()[:80]}")
    return found


def test_no_guidance_tells_the_operator_to_decide_or_recover_at_the_shell_prompt():
    assert _hits(REMOVED_PROMPT_FORM) == []


def test_no_guidance_sends_an_approval_operation_to_the_service_shell():
    assert _hits(REMOVED_SHELL_GUIDE) == []


def test_no_guidance_says_the_service_shell_without_naming_an_operation_it_has():
    assert _hits(re.compile(re.escape(SERVICE_SHELL_GUIDE))) == []
