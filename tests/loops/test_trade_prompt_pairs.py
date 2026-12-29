"""取引判断の指示文が、取引できる銘柄を設定から示し、特定の銘柄に寄らない。"""
import json
import re

import jsonschema
import pytest

from agentic_fx.core.contracts import Origin, TradeIntent
from agentic_fx.datafeed.price_provider import _SPECS
from agentic_fx.loops.prompts_loader import load_prompt
from agentic_fx.loops.summary import trade_intent_schema
from agentic_fx.runners.base import MissionResult
from agentic_fx.tools import econ_reaction_tools, market_tools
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
                                  "signal_policy_default", "ask_mission", "reflection",
                                  "improve_mission"])
def test_the_fixed_text_names_no_particular_pair(name):
    text = load_prompt(name)
    assert [pair for pair in _SPECS if pair in text] == []


@pytest.mark.parametrize("pair", ["USDJPY", "EURUSD"])
@pytest.mark.parametrize("entry_type", ["market", "limit"])
def test_the_example_is_accepted_once_filled_in(pair, entry_type):
    text = load_prompt("trade_mission")
    example = re.search(r'\{"action": "open".*?\}', text, re.S).group()
    example = example.replace("0.0-1.0", "0.5").replace("<銘柄>", pair)
    output = json.loads(example)
    assert all(isinstance(output[key], float)
               for key in ("limit_price", "stop_loss", "take_profit"))
    output |= {"direction": "long", "horizon": "day", "entry_type": entry_type,
               "limit_price": 1.1, "stop_loss": 1.0, "take_profit": 1.3}
    if entry_type == "market":
        del output["limit_price"], output["expires_in"]
    jsonschema.validate(output, trade_intent_schema(["USDJPY", "EURUSD"]))
    intent = TradeIntent.from_llm_dict(output, origin=Origin.SCHEDULER)
    assert (intent.pair, intent.entry_type.value) == (pair, entry_type)


def test_the_tool_parameters_name_no_particular_pair_in_their_description():
    from tests.loops.test_trade_loop import SETTINGS
    settings = SETTINGS.model_copy(update={"pairs": ["USDJPY", "EURUSD"]})
    params = [market_tools.pair_param(settings)["pair"],
              market_tools.read_symbol_param(settings)["pair"],
              econ_reaction_tools.build(None, settings, {})[0].parameters["properties"]["pair"]]
    for param in params:
        assert {"USDJPY", "EURUSD"} <= set(param["enum"])
        assert not any(pair in param["description"] for pair in _SPECS)
