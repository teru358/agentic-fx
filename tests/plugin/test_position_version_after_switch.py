"""版の違いの語を、実際の配備の操作の後の plugins/ で確かめる。"""
from __future__ import annotations

from agentic_fx.ops import position_version_view as view
from tests.plugin.test_signal_producer_generation import TICK, _World


def test_orders_of_the_replaced_version_are_marked_after_a_real_switch(tmp_path):
    world = _World(tmp_path)
    old = [("sma", world.meta(world.b).content_hash)]
    assert view.notes(view.scan(world.root), old) == []
    world.rollback(world.a, TICK)
    assert view.notes(view.scan(world.root), old) == [{"strategy": "sma", "state": "前の版"}]
    (world.root / "sma").unlink()
    assert view.notes(view.scan(world.root), old) == [{"strategy": "sma", "state": "停止した戦略"}]
    assert view.notes(view.scan(None), old) == [{"strategy": "sma", "state": "版不明"}]
