"""取引判断の指示文が、取引できる銘柄を設定から示し、特定の銘柄に寄らない。"""
import pytest

from agentic_fx.datafeed.price_provider import _SPECS
from agentic_fx.loops.prompts_loader import load_prompt
from agentic_fx.runners.base import MissionResult
from tests.loops.test_trade_loop import _loop
from tests.loops.test_trade_loop_signal import _add_signal

HEAD = "## 取引できる銘柄 (システム生成)\n"


def _prompt(tmp_path, pairs, trigger="cron"):
    output = {"action": "hold", "reasoning": "t"} if trigger == "cron" else {
        "decision": "reject", "reject_code": "news_shock"}
    conn, loop, runner, _ = _loop(tmp_path, [MissionResult("completed", output, [])])
    loop.settings = loop.settings.model_copy(update={"pairs": pairs})
    if trigger == "signal":
        _add_signal(conn)
    seen = []
    original = runner.run
    runner.run = lambda mission: seen.append(mission.prompt) or original(mission)
    loop.run_once(trigger)
    return seen[0]


@pytest.mark.parametrize("pairs", [["USDJPY"], ["EURUSD"], ["USDJPY", "EURUSD"]])
def test_the_trade_prompt_lists_the_pairs_of_the_settings(tmp_path, pairs):
    prompt = _prompt(tmp_path, pairs)
    assert prompt.count(HEAD) == 1
    assert prompt.split(HEAD)[1].splitlines()[0] == ", ".join(pairs)


def test_a_signal_decision_does_not_get_the_list(tmp_path):
    assert HEAD not in _prompt(tmp_path, ["USDJPY", "EURUSD"], "signal")


@pytest.mark.parametrize("name", ["trade_mission", "signal_decision_mission",
                                  "signal_policy_default", "ask_mission", "reflection"])
def test_the_fixed_text_names_no_particular_pair(name):
    text = load_prompt(name)
    assert [pair for pair in _SPECS if pair in text] == []
