"""本番の組み立て (`build_app`) で、配備されていない戦略の指値が取り消される。"""
from datetime import timedelta

from agentic_fx.store import missions

from tests.test_real_spread_wiring import (  # noqa: F401 - fixture
    reaching_bar, reserve, status, step, world)


def _from_strategy(app, clock, oid, name):
    """注文を戦略 `name` の signal の採否へ結ぶ。"""
    conn, now = app.conn_core, clock.now()
    intent, mid = conn.execute(
        "SELECT i.id,i.mission_id FROM orders o JOIN trade_intents i ON i.id=o.intent_id "
        "WHERE o.id=?", (oid,)).fetchone()
    missions.set_trigger(conn, mid, f"signal:{name}")
    sid = conn.execute(
        "INSERT INTO signals(plugin,content_hash,pair,timeframe,bar_ts,kind,payload_json,"
        "status,created_at) VALUES (?,'x','USDJPY','1h',?,'strategy','{}','consumed',?)",
        (name, now.isoformat(), (now - timedelta(minutes=1)).isoformat())).lastrowid
    conn.execute(
        "INSERT INTO signal_decisions(mission_id,signal_id,trade_intent_id,decision,actor,"
        "decided_at) VALUES (?,?,?,'accept','llm',?)", (mid, sid, intent, now.isoformat()))
    conn.commit()


def test_the_production_scheduler_cancels_only_the_limit_of_a_missing_strategy(world):
    app, _market, clock = world
    deployed = app.root / "plugins" / "live"
    deployed.mkdir(parents=True)
    (app.root / "plugins" / ".versions").mkdir()
    (deployed / "plugin.py").write_text("def evaluate(df, indicators, signals, params):\n"
                                        "    return {'action': 'hold'}\n")
    (deployed / "config.yaml").write_text(
        "kind: strategy\ntimeframe: 1h\npairs: [USDJPY]\nexit_mode: levels\n")
    (deployed / "test_plugin.py").write_text("def test_plugin():\n    pass\n")
    stopped, kept = reserve(app, clock), reserve(app, clock)
    _from_strategy(app, clock, stopped, "gone")
    _from_strategy(app, clock, kept, "live")

    step(app, clock)

    assert (status(app, stopped), status(app, kept)) == ("cancelled", "pending_fill")
