"""復旧の手順が文書のとおりに効くこと (文書のコマンドと JSON をそのまま使う)。"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from agentic_fx.core.app_state_health import MISSING, OK, UNREADABLE, AppStateHealth
from agentic_fx.service import ensure_initialized
from agentic_fx.store.state import StateStore

DOC = Path(__file__).parents[1] / "docs" / "operations" / "bot-and-killswitch.md"


def _recovery_section() -> str:
    text = DOC.read_text(encoding="utf-8")
    return text.split("状態ファイルの復旧\n", 1)[1]


def _blocks(lang: str) -> list[str]:
    return re.findall(rf"```{lang}\n(.*?)```", _recovery_section(), flags=re.S)


@pytest.mark.parametrize("broken, observed", [(False, MISSING), (True, UNREADABLE)])
def test_following_the_document_recovers_a_running_observation(tmp_path, broken, observed):
    state_dir = tmp_path / "data" / "state"
    state_dir.mkdir(parents=True)
    path = state_dir / "app_state.json"
    health = AppStateHealth(StateStore(path, must_exist=True))
    if broken:
        path.write_text('{"initialized": tr', encoding="utf-8")
    assert health.observe() == observed

    move_broken, move_restored = _blocks("sh")
    content, = _blocks("json")
    if broken:
        subprocess.run(move_broken, shell=True, check=True, cwd=tmp_path)
        assert health.observe() == MISSING
    (state_dir / "app_state.restore").write_text(content, encoding="utf-8")
    subprocess.run(move_restored, shell=True, check=True, cwd=tmp_path)

    assert health.observe() == OK
    ensure_initialized(tmp_path)  # 次の起動も通る
    assert not StateStore(path).load().kill_switch_latched


def test_the_guidance_names_an_existing_section():
    from agentic_fx.ops.state_error_view import RECOVERY_REFERENCE
    file_name, heading = re.fullmatch(r"(\S+) の『(.+)』", RECOVERY_REFERENCE).groups()
    target = Path(__file__).parents[1] / file_name
    headings = [line for line in target.read_text(encoding="utf-8").splitlines()
                if line.startswith("## ")]
    assert any(line.endswith(heading) for line in headings)
