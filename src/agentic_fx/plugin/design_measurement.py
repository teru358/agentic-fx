"""Summarize the design observed in an in-sample replay."""
from __future__ import annotations

import json
import math
import statistics

_EMPTY = {'v': 1, 'directions': None, 'stop_width': None, 'reward_ratio': None}
EMPTY_DESIGN_JSON = json.dumps(_EMPTY, separators=(',', ':'))


def measure_design(proposals, declared):
    result = dict(_EMPTY)
    if declared is not None:
        result['directions'] = [side for side in ('long', 'short') if side in declared]
    if any(p.get('take_profit') is None for p in proposals):
        result['reward_ratio'] = 'none'
    if len(proposals) < 10 or any(p['entry_type'] != 'market' for p in proposals):
        return result
    widths = [abs(float(p['signal_close']) - float(p['stop_loss'])) for p in proposals]
    if any(not math.isfinite(width) or width <= 0 for width in widths):
        return result
    median = statistics.median(widths)
    if not math.isfinite(median) or median <= 0:
        return result
    spread = max(widths) - min(widths)
    result['stop_width'] = ('constant' if spread <= median * .05 or
                            math.isclose(spread, median * .05, rel_tol=1e-10, abs_tol=1e-12)
                            else 'varies')
    if any(p.get('take_profit') is None for p in proposals):
        return result
    ratios = [abs(float(p['take_profit']) - float(p['signal_close'])) / width
              for p, width in zip(proposals, widths)]
    if all(math.isfinite(ratio) and ratio > 0 for ratio in ratios):
        ratio = round(statistics.median(ratios), 1)
        if ratio > 0:
            result['reward_ratio'] = ratio
    return result


def base_word(words, declared):
    """向きごとの語を、宣言した向きについて 1 語にまとめる。"""
    found = [words[side] for side in declared or ()]
    if 'below' in found:
        return 'below'
    return 'above' if found and all(word == 'above' for word in found) else 'unknown'


def design_json(value):
    """Validate the entire summary before serializing it for the ledger."""
    try:
        if isinstance(value, str):
            value = json.loads(value)
        if not isinstance(value, dict) or set(value) not in (set(_EMPTY), set(_EMPTY) | {'base'}) or type(value['v']) is not int or value['v'] != 1:
            return EMPTY_DESIGN_JSON
        directions, width, ratio = value['directions'], value['stop_width'], value['reward_ratio']
        if directions not in (None, ['long'], ['short'], ['long', 'short']):
            return EMPTY_DESIGN_JSON
        if width not in (None, 'constant', 'varies'):
            return EMPTY_DESIGN_JSON
        if ratio not in (None, 'none') and (type(ratio) not in (int, float) or not math.isfinite(ratio)
                                  or ratio <= 0 or ratio > 1_000_000
                                  or not math.isclose(ratio * 10, round(ratio * 10), abs_tol=1e-8)):
            return EMPTY_DESIGN_JSON
        if 'base' in value and value['base'] not in ('above', 'below', 'unknown'):
            value = {**value, 'base': 'unknown'}
        return json.dumps(value, allow_nan=False, separators=(',', ':'))
    except Exception:
        return EMPTY_DESIGN_JSON
