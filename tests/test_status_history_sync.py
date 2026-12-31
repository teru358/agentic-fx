"""`afx status` の history_sync ブロック (同期の永続表の観測、合成 DB)。"""
from __future__ import annotations

import ast
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentic_fx import status_history as sh
from agentic_fx.config import load_settings_text
from agentic_fx.store import history_conflicts as hc
from agentic_fx.store import history_sync as sync_store
from agentic_fx.store.db import connect, init_db
from tests.status_support import REPO
from tests.test_status_history import _fill, _settings

pytestmark = pytest.mark.real_history_guard

UTC = timezone.utc
NOW = datetime(2026, 11, 10, 6, 2, 20, tzinfo=UTC)
REQ_1 = "9f9f9f9f9f9f40d18444444444444444"
SRC = REPO / "src" / "agentic_fx"


@pytest.fixture
def world(tmp_path):
    conn = connect(tmp_path / "data" / "agentic.db")
    init_db(conn)
    _fill(conn, "USDJPY")
    yield tmp_path, conn
    conn.close()


def _settings_with_reference():
    settings = _settings()
    settings.datafeed.watch_symbols = ["JP225"]
    settings.datafeed.primary = "mt5"
    return settings


def _collect(world, settings=None, lock_state="unknown"):
    root, conn = world
    return sh.collect(root, settings or _settings_with_reference(), conn, "Asia/Tokyo", NOW, lock_state=lock_state)


def _text(world, settings=None, tz="Asia/Tokyo", lock_state="unknown"):
    return "\n".join(sh.render(_collect(world, settings, lock_state), tz))


def _run(conn, run_id, *, status="ok", rc=0, trigger="manual", started=NOW, failure=None,
         requests=3, request_id=None):
    sync_store.insert_run(
        conn, run_id=run_id, owner="o", trigger=trigger, source="mt5", interval="5m",
        calendar_version="c", lookback_days=7, epoch="none", t=started, b=started - timedelta(days=7),
        e=started, started_at=started, request_id=request_id)
    sync_store.finish_run(conn, run_id, status=status, rc=rc, finished_at=started + timedelta(minutes=1),
                          requests=requests, inserted=5, unchanged=7, failure_code=failure)
    conn.commit()


def _gap(conn, symbol, day, kind, *, state="open", detail=None, missing=3):
    sync_store.observe_gap(conn, source="mt5", interval="5m", symbol=symbol, day_utc=day, kind=kind,
                           missing_count=missing, detail=detail, run_id=None, now=NOW)
    if state != "open":
        conn.execute("UPDATE history_sync_gaps SET state=? WHERE symbol=? AND day_utc=? AND kind=?",
                     (state, symbol, day, kind))
    conn.commit()


def _conflict(conn, state="open"):
    hc.upsert(conn, source="mt5", interval="5m", symbol="USDJPY", bar_time="2026-11-09T01:00:00+00:00",
              history_epoch="none", existing=(1.0, 2.0, 0.5, 1.5, 1.0, None),
              incoming=(1.0, 2.0, 0.5, 1.6, 1.0, None), origin="sync", seen_at=NOW.isoformat())
    conn.execute("UPDATE history_conflicts SET state=?", (state,))
    conn.commit()


def test_without_the_sync_tables_the_block_is_not_initialized_and_asks_for_a_restart(world):
    root, conn = world
    for name in ("history_sync_runs", "history_sync_series", "history_sync_series_state",
                 "history_sync_gaps", "history_sync_daily", "history_sync_resume"):
        conn.execute(f"DROP TABLE {name}")
    conn.commit()
    result = _collect(world)
    assert result.history_sync.state is sh.SyncState.NOT_INITIALIZED
    text = _text(world)
    assert "history sync: not initialized" in text
    assert "daemon を再起動して同期の schema を導入" in text
    assert "last run" not in text
    assert result.evaluation_history.state is sh.State.READY


def test_a_fresh_database_has_never_run_and_a_ready_history_has_no_next(world):
    result = _collect(world)
    sync = result.history_sync
    assert sync.state is sh.SyncState.NEVER_RUN and sync.next_actions == ()
    text = "\n".join(sh.render(result, "Asia/Tokyo"))
    assert "history sync: never_run" in text
    assert "対象は holdout 内と直近。in-sample は作らない" in text
    assert "last run: none" in text and "last success: none" in text
    assert "  next:" not in text
    assert "evaluation history: ready" in text


def _promote_record(conn, **overrides):
    import json
    from agentic_fx.store import alert_state
    record = {"version": 1, "last_run_at": "2026-11-10T06:00:00+00:00",
              "last_ok_at": "2026-11-10T06:00:00+00:00",
              "pairs": {"USDJPY": {"result": "ok", "reason": None, "inserted": 12,
                                   "held_blocks": 1, "mismatched": 0,
                                   "last_bar": "2026-11-10T05:55:00+00:00"}}}
    record.update(overrides)
    alert_state.set(conn, alert_state.HISTORY_PROMOTE_STATE_KEY, json.dumps(record), now=NOW)


def test_the_fixed_effective_lines_are_gone_and_two_lines_describe_the_pairs_and_the_references(world):
    text = _text(world)
    for gone in ("effective: disabled", "self-measurement", "worker: not_running",
                 "measurement_not_accepted"):
        assert gone not in text
    assert "  trading pairs: auto copy of ingested bars enabled; no record yet" in text
    assert "  reference symbols: auto fetch from the bridge enabled; no record yet" in text
    assert "manual sync only" not in text
    promote = _collect(world).history_sync.promote
    assert promote.state is sh.PromoteState.ENABLED and promote.record is sh.PromoteRecord.NONE


def test_a_disabled_setting_and_an_out_of_scope_feed_are_shown_by_their_cause(world):
    settings = _settings_with_reference()
    settings.backtest.history_sync.auto_enabled = False
    off = _collect(world, settings).history_sync.promote
    assert (off.state, off.reason) == (sh.PromoteState.DISABLED, "auto_enabled_false")
    assert "auto copy of ingested bars disabled (backtest.history_sync.auto_enabled=false)" \
        in _text(world, settings)
    other = _settings_with_reference()
    other.datafeed.primary = "yfinance"
    out = _collect(world, other).history_sync.promote
    assert (out.state, out.reason) == (sh.PromoteState.OUT_OF_SCOPE, "datafeed_primary_not_mt5")
    assert "not applicable (datafeed.primary is not mt5)" in _text(world, other)


def test_a_recorded_result_shows_the_last_run_the_last_bar_and_the_mismatch_count(world):
    root, conn = world
    _promote_record(conn, pairs={"USDJPY": {
        "result": "partial", "reason": "database_busy", "inserted": 4, "held_blocks": 2,
        "mismatched": 3, "last_bar": "2026-11-10T05:55:00+00:00"}})
    text = _text(world)
    assert "enabled; last run 2026-11-10 15:00:00 +09:00 (last ok 2026-11-10 15:00:00 +09:00)" in text
    assert ("USDJPY: partial (database_busy) last bar 2026-11-10 14:55:00 +09:00 "
            "inserted=4 held=2") in text
    assert "既にある足と違う: 3 本" in text and "`afx history sync --day <日>` で取り直して" in text
    assert "取り直しても食い違いが出ない場合は、そのままでよい" in text


def test_no_mismatch_line_when_nothing_differs(world):
    _promote_record(world[1])
    assert "既にある足と違う" not in _text(world)


@pytest.mark.parametrize("value", [
    "not json", "[]", '{"version": 2}', '{"version": true}',
    '{"version": 1, "last_run_at": "x", "last_ok_at": null, "pairs": {}}',
    '{"version": 1, "last_run_at": "2026-11-10T06:00:00+00:00", "last_ok_at": null, "pairs": 3}',
    '{"version": 1, "last_run_at": "2026-11-10T06:00:00+00:00", "last_ok_at": null, '
    '"pairs": {"USDJPY": {"result": "boom", "reason": null, "inserted": 0, "held_blocks": 0, '
    '"mismatched": 0, "last_bar": null}}}',
    '{"version": 1, "last_run_at": "2026-11-10T06:00:00+00:00", "last_ok_at": null, '
    '"pairs": {"USDJPY": {"result": "ok", "reason": null, "inserted": -1, "held_blocks": 0, '
    '"mismatched": 0, "last_bar": null}}}',
])
def test_a_broken_or_unknown_record_is_unknown_and_never_drops_the_status(world, value):
    from agentic_fx.store import alert_state
    root, conn = world
    alert_state.set(conn, alert_state.HISTORY_PROMOTE_STATE_KEY, value, now=NOW)
    result = _collect(world)
    assert result.history_sync.promote.record is sh.PromoteRecord.UNKNOWN
    assert "the last result is unreadable" in "\n".join(sh.render(result, "UTC"))
    assert result.evaluation_history.state is sh.State.READY


@pytest.mark.parametrize("reason", ["Bad Reason!", "private_token_abc123", "lease_busy", "",
                                    "x" * 80, 5])
def test_a_reason_outside_the_writers_words_is_shown_as_unknown_and_never_as_written(
        world, reason):
    root, conn = world
    _promote_record(conn, pairs={"USDJPY": {
        "result": "failed", "reason": reason, "inserted": 0, "held_blocks": 0,
        "mismatched": 0, "last_bar": None}})
    result = _collect(world)
    promote = result.history_sync.promote
    assert promote.record is sh.PromoteRecord.OK
    assert promote.pairs[0].reason == "unknown"
    text = "\n".join(sh.render(result, "UTC"))
    assert "USDJPY: failed (unknown)" in text
    if isinstance(reason, str) and len(reason) > 4:
        assert reason not in text


def test_every_word_the_writer_records_is_shown_as_written(world):
    from agentic_fx.core import history_promote
    root, conn = world
    for word in sorted(history_promote.REASONS):
        _promote_record(conn, pairs={"USDJPY": {
            "result": "failed", "reason": word, "inserted": 0, "held_blocks": 0,
            "mismatched": 0, "last_bar": None}})
        assert _collect(world).history_sync.promote.pairs[0].reason == word


def test_a_missing_alert_state_table_does_not_drop_the_status(world):
    root, conn = world
    conn.execute("DROP TABLE alert_state")
    conn.commit()
    result = _collect(world)
    assert result.history_sync.promote.record is sh.PromoteRecord.UNKNOWN
    assert result.evaluation_history.state is sh.State.READY


def test_a_disabled_setting_never_reads_the_record(world):
    root, conn = world
    _promote_record(conn)
    settings = _settings_with_reference()
    settings.backtest.history_sync.auto_enabled = False
    assert _collect(world, settings).history_sync.promote.pairs == ()


def test_the_evaluated_until_line_shows_the_oldest_pair_bar_and_the_days_behind(world):
    root, conn = world
    _fill(conn, "EURUSD", until=datetime(2026, 11, 9, 12, 0, tzinfo=UTC))
    settings = _settings_with_reference()
    settings.pairs = ["USDJPY", "EURUSD"]
    text = _text(world, settings)
    assert "  評価は 2026-11-09 20:55:00 +09:00 の足まで (0 日遅れ)" in text


def test_the_evaluated_until_line_counts_whole_days_late(world):
    root, conn = world
    conn.execute("DELETE FROM ohlcv_history")
    conn.commit()
    _fill(conn, "USDJPY", until=datetime(2026, 11, 6, 12, 0, tzinfo=UTC),
          start=datetime(2026, 9, 1, tzinfo=UTC))
    result = _collect(world)
    assert result.evaluation_history.state is sh.State.READY
    assert result.evaluation_history.days_behind == 3
    assert "の足まで (3 日遅れ)" in "\n".join(sh.render(result, "UTC"))


def test_no_evaluated_until_line_without_any_bar(world):
    root, conn = world
    conn.execute("DELETE FROM ohlcv_history")
    conn.commit()
    text = _text(world)
    assert "評価は" not in text


def test_the_texts_no_longer_say_there_is_no_automatic_sync():
    for text in sh._NEXT_TEXT.values():
        assert "自動同期はまだありません" not in text and "自動自己計測" not in text


def test_a_non_mt5_dataset_is_not_applicable(world):
    result = _collect(world, _settings(eval_source="dukascopy"))
    assert result.history_sync.state is sh.SyncState.NOT_APPLICABLE
    none = sh.collect(world[0], _settings(eval_source="none"), world[1], "UTC", NOW)
    assert none.history_sync.state is sh.SyncState.NOT_APPLICABLE
    assert "last run" not in "\n".join(sh.render(result, "UTC"))


def test_the_last_run_and_the_last_success_are_shown_separately_in_the_display_zone(world):
    root, conn = world
    _run(conn, "a1a1a1a1a1a14b2c8000000000000000", started=NOW - timedelta(hours=3), request_id=REQ_1, trigger="manual")
    _run(conn, "c3c3c3c3c3c34d4e9111111111111111", status="failed", rc=1, started=NOW - timedelta(hours=1),
         failure="bridge_unavailable")
    sync = _collect(world).history_sync
    assert sync.state is sh.SyncState.ATTENTION
    assert sync.last_run.run_id == "c3c3c3c3c3c34d4e9111111111111111" and sync.last_success.run_id == "a1a1a1a1a1a14b2c8000000000000000"
    text = _text(world)
    last = next(l for l in text.splitlines() if l.startswith("  last run:"))
    ok = next(l for l in text.splitlines() if l.startswith("  last success:"))
    assert "status=failed rc=1 run=c3c3c3c3c3c34d4e9111111111111111 trigger=manual error=bridge_unavailable" in last
    assert "started 2026-11-10 14:02:20 +09:00" in last and "requests=3" in last
    assert f"run=a1a1a1a1a1a14b2c8000000000000000 request={REQ_1}" in ok
    assert "`afx history sync` を実行 (daemon は止めなくてよい" in text and "daemon を止めて" not in text


def test_series_cursors_gaps_expired_days_and_conflicts_are_counted_for_this_dataset_only(world):
    root, conn = world
    _run(conn, "0a0a0a0a0a0a41b2b333333333333333")
    sync_store.advance_cursor(conn, "mt5", "5m", "USDJPY", last_processed_e=NOW - timedelta(hours=2),
                              run_id="0a0a0a0a0a0a41b2b333333333333333", now=NOW)
    sync_store.record_series_failure(conn, "mt5", "5m", "JP225", error_code="bridge_unavailable",
                                     run_id="0a0a0a0a0a0a41b2b333333333333333", now=NOW)
    sync_store.set_rr_cursor(conn, "mt5", "5m", "USDJPY", now=NOW)
    _gap(conn, "USDJPY", "2026-11-05", "primary_exact")
    _gap(conn, "USDJPY", "2026-11-06", "unprocessed")
    _gap(conn, "JP225", "2026-11-04", "reference_suspected", detail={"median_fill_ppm": 987000})
    _gap(conn, "USDJPY", "2026-10-01", "primary_exact", state="expired")
    _gap(conn, "JP225", "2026-10-01", "reference_suspected", state="expired")
    _gap(conn, "USDJPY", "2026-11-01", "primary_exact", state="resolved")
    _gap(conn, "USDJPY", "2026-11-02", "primary_exact")
    conn.execute("UPDATE history_sync_gaps SET source='dukascopy' WHERE day_utc='2026-11-02'")
    _conflict(conn)
    _conflict(conn, state="kept")
    sync = _collect(world).history_sync
    assert dict(sync.open_gaps) == {"primary_exact": 1, "reference_suspected": 1, "unprocessed": 1}
    assert sync.expired_days == 1 and sync.open_conflicts == 0
    by_symbol = {s.symbol: s for s in sync.series}
    assert set(by_symbol) == {"USDJPY", "JP225"}                       # __control__ は出さない
    assert by_symbol["JP225"].last_error == "bridge_unavailable"
    assert by_symbol["JP225"].next_retry_at is not None
    text = _text(world)
    assert "series USDJPY: cursor 2026-11-10 13:02:20 +09:00 attempts=0" in text
    assert "series JP225: cursor uninitialized attempts=1" in text
    assert "open gaps: primary_exact=1 reference_suspected=1 unprocessed=1" in text
    assert "expired: holdout 外、自動修復なし 1 日" in text
    assert "`afx history gaps list` で範囲を確認" in text
    assert text.count("  next:") == 2                                     # sync と gaps のみ


def test_open_conflicts_are_counted_and_point_to_list_and_show(world):
    root, conn = world
    _conflict(conn)
    sync = _collect(world).history_sync
    assert sync.open_conflicts == 1 and sh.NextAction.LIST_CONFLICTS in sync.next_actions
    text = _text(world)
    assert "open conflicts: 1" in text
    assert "`afx history conflicts list` / `show <id>`" in text and "daemon は止めなくてよい" in text
    assert "daemon の停止が必要" not in text
    conn.execute("UPDATE history_conflicts SET state='kept'")
    conn.commit()
    assert _collect(world).history_sync.open_conflicts == 0


def test_a_reference_suspect_reads_both_the_new_and_the_legacy_detail_keys(world):
    root, conn = world
    _gap(conn, "JP225", "2026-11-04", "reference_suspected", detail={"median_fill_ppm": 987000}, missing=12)
    _gap(conn, "JP225", "2026-11-05", "reference_suspected", detail={"twice_median": 247}, missing=0)
    conn.execute("UPDATE history_sync_gaps SET detail_json='{\"twice_median\":247}' WHERE day_utc='2026-11-05'")
    _gap(conn, "JP225", "2026-11-06", "reference_suspected", detail={"unknown": 1})
    conn.commit()
    items = {d.day: d.detail for d in _collect(world).history_sync.suspected}
    assert items["2026-11-04"] == sync_store.GapDetail(median_fill_ppm=987000)
    assert items["2026-11-05"] == sync_store.GapDetail(legacy_median_bars=123.5)
    assert items["2026-11-06"] == sync_store.GapDetail()
    text = _text(world)
    assert "JP225 2026-11-04 bars=12 median_fill=98.70%" in text
    assert "JP225 2026-11-05 bars=0 median_bars=123.5 (旧形式)" in text
    assert "商品休場を含む疑い。採用可能とは解釈しない" in text
    assert "\n  next:" not in text.split("reference_suspected")[0]


@pytest.mark.parametrize("raw,expected", [
    (None, sync_store.GapDetail()), ("", sync_store.GapDetail()), ("not json", sync_store.GapDetail()),
    ("[1]", sync_store.GapDetail()), ('{"median_fill_ppm":true}', sync_store.GapDetail()),
    ('{"median_fill_ppm":-1}', sync_store.GapDetail()), ('{"twice_median":"9"}', sync_store.GapDetail()),
    ('{"median_fill_ppm":5,"twice_median":9}', sync_store.GapDetail(median_fill_ppm=5)),
])
def test_read_gap_detail_rejects_malformed_values(raw, expected):
    assert sync_store.read_gap_detail(raw) == expected


def test_the_writer_never_emits_the_legacy_key(world):
    root, conn = world
    _gap(conn, "JP225", "2026-11-04", "reference_suspected", detail={"median_fill_ppm": 5})
    stored = conn.execute("SELECT detail_json FROM history_sync_gaps").fetchone()[0]
    assert "twice_median" not in stored
    src = (SRC / "backtest" / "history_sync.py").read_text(encoding="utf-8")
    assert "twice_median" not in src


def test_a_configured_history_executor_url_is_reported_without_its_value(world):
    canary = "cnr" + "-user:" + "pw" + "-secret@"
    text = (REPO / "config" / "settings.yaml.example").read_text(encoding="utf-8")
    settings = load_settings_text(text)
    settings.backtest.eval_source = "mt5"
    settings.backtest.base_interval = "5m"
    settings.pairs = ["USDJPY"]
    settings.datafeed.mt5.history_executor_url = f"https://{canary}history.example.invalid:8812"
    result = _collect(world, settings)
    assert result.history_sync.executor_unsupported is True
    rendered = "\n".join(sh.render(result, "UTC"))
    assert "3b (履歴専用の別 bridge) は未実装・未対応" in rendered and "値は表示しません" in rendered
    for secret in (canary, "cnr-user", "pw-secret", "history.example.invalid"):
        assert secret not in rendered and secret not in repr(result)
    clean = "\n".join(sh.render(_collect(world), "UTC"))
    assert "未実装・未対応" not in clean and not _collect(world).history_sync.executor_unsupported


def test_free_text_in_the_tables_never_reaches_the_block(world):
    root, conn = world
    canary = "cnr-" + "free text secret/https://x.invalid?k=v"
    _run(conn, "e5e5e5e5e5e54f6aa222222222222222", status="failed", rc=1, failure="bridge_unavailable")
    conn.execute("UPDATE history_sync_runs SET failure_code=?, request_id=?, deferred_reason=?",
                 (canary, canary, canary))
    sync_store.record_series_failure(conn, "mt5", "5m", "JP225", error_code="x", run_id="e5e5e5e5e5e54f6aa222222222222222", now=NOW)
    conn.execute("UPDATE history_sync_series_state SET last_error=?, last_health=?", (canary, canary))
    conn.commit()
    result = _collect(world)
    assert result.history_sync.last_run.failure_code == "unknown"
    text = "\n".join(sh.render(result, "UTC"))
    assert "cnr-" not in text and "secret" not in text and "invalid" not in text
    assert "cnr-" not in repr(result)


def test_a_read_failure_makes_only_this_block_unavailable(world):
    root, conn = world
    conn.execute("ALTER TABLE history_sync_gaps RENAME COLUMN kind TO kind_x")
    result = _collect(world)
    assert result.history_sync.state is sh.SyncState.UNAVAILABLE
    assert result.history_sync.reason_code is sh.ReasonCode.SYNC_QUERY_FAILED
    assert result.evaluation_history.state is sh.State.READY
    text = "\n".join(sh.render(result, "UTC"))
    assert "history sync: unavailable" in text and "reason: sync_query_failed" in text


def test_eval_window_is_a_separate_slot_that_sync_never_fills(world):
    root, conn = world
    _run(conn, "e5e5e5e5e5e54f6aa222222222222222")
    result = _collect(world)
    assert result.eval_window == sh.NOT_COLLECTED
    text = "\n".join(sh.render(result, "UTC"))
    assert "eval_window: not_collected" in text
    for word in ("theta", "θ", "in_sample", "evaluable", "not_evaluated"):
        assert word not in text
    assert not hasattr(result.history_sync, "eval_window")


def test_the_unknown_path_reads_only_the_allowed_tables_and_no_prices_of_conflicts(world):
    root, conn = world
    _run(conn, "e5e5e5e5e5e54f6aa222222222222222")
    _conflict(conn)
    _gap(conn, "JP225", "2026-11-04", "reference_suspected", detail={"median_fill_ppm": 1})
    seen: list[tuple[str, str]] = []

    def authorizer(action, arg1, arg2, _db, _trigger):
        if action == sqlite3.SQLITE_READ:
            seen.append((arg1, arg2))
        return sqlite3.SQLITE_OK

    conn.set_authorizer(authorizer)
    try:
        sh.collect(root, _settings(), conn, "UTC", NOW)
    finally:
        conn.set_authorizer(None)
    tables = {t for t, _c in seen}
    allowed = {"sqlite_master", "sqlite_schema", "ohlcv_history", "history_sync_runs",
               "history_sync_series", "history_sync_series_state", "history_sync_gaps",
               "history_conflicts", "history_revisions"}
    assert tables <= allowed, tables - allowed
    # 日を指定した照合の見分けに要る列だけ
    assert {c for t, c in seen if t == "history_sync_series"} <= {"run_id", "range_kind", ""}
    conflict_columns = {c for t, c in seen if t == "history_conflicts"}
    assert conflict_columns <= {"state", "source", "interval", ""}, conflict_columns
    assert not {"existing_json", "incoming_json", "reason_ref"} & {c for _t, c in seen}


def _importers_of(module: str) -> set[str]:
    found = set()
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""] + [f"{node.module}.{a.name}" for a in node.names]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            if any(n == f"agentic_fx.{module}" or n.endswith(f".{module}") for n in names):
                found.add(path.relative_to(SRC).as_posix())
    return found


def test_the_structured_block_is_only_used_by_the_human_status_surface():
    allowed = {"status.py"}
    assert _importers_of("status_history") - {"status_history.py"} <= allowed
    for agent_facing in ("loops", "runners", "tools", "mission_worker.py", "policy_projection.py"):
        for importer in _importers_of("status_history"):
            assert not importer.startswith(agent_facing)



def _stale_running(conn, run_id="aa" * 6 + "4" + "000" + "8" + "0" * 15):
    _run(conn, run_id, status="running", rc=0)
    conn.execute("UPDATE history_sync_runs SET status='running', finished_at=NULL")
    conn.commit()


def test_a_running_row_without_the_fetch_lock_is_a_trace_of_a_stop(world):
    root, conn = world
    _stale_running(conn)
    observed = _collect(world, lock_state="free").history_sync
    assert observed.state is sh.SyncState.ATTENTION
    assert observed.last_run.status == "interrupted"
    assert observed.next_actions == (sh.NextAction.RUN_SYNC,)
    assert "history sync: attention" in _text(world, lock_state="free")


def test_a_running_row_under_a_held_fetch_lock_is_shown_as_running(world):
    import fcntl
    from agentic_fx import status
    root, conn = world
    _stale_running(conn)
    (root / "data").mkdir(exist_ok=True)
    with open(root / "data" / "history-fetch.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        state = status.probe_fetch_lock(root)
        observed = _collect(world, lock_state=state).history_sync
        text = _text(world, lock_state=state)
    assert state == "locked" and status.probe_fetch_lock(root) == "free"
    assert observed.state is sh.SyncState.RUNNING and observed.next_actions == ()
    assert "history sync: running (開始 2026-11-10 15:02:20 +09:00)" in text


def test_the_fetch_lock_probe_never_creates_the_file_and_a_missing_file_means_nobody_fetches(tmp_path):
    from agentic_fx import status
    assert status.probe_fetch_lock(tmp_path) == "free"
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize("daemon", [True, False])
def test_status_tells_a_running_sync_from_a_stopped_one_whether_or_not_the_daemon_runs(
        world, monkeypatch, daemon):
    """同期は instance lock を持ち続けないので、daemon の有無に左右されない。"""
    import fcntl
    from agentic_fx import status
    root, conn = world
    _stale_running(conn)
    monkeypatch.setattr(status, "_settings_text", lambda _root: ("ok", ""))
    monkeypatch.setattr(status, "_parse_settings", lambda s, _raw: (s, _settings_with_reference()))

    def text():
        if daemon:
            return "\n".join(status._locked_history(root, NOW)[1])
        seen = {}
        real = sh.collect
        monkeypatch.setattr(sh, "collect", lambda *a, **kw: seen.setdefault("h", real(*a, **kw)))
        status.collect_status(root, instance="free", now=NOW)
        monkeypatch.setattr(sh, "collect", real)
        return "\n".join(sh.render(seen["h"], "Asia/Tokyo"))
    assert "history sync: attention" in text() and "status=interrupted" in text()
    with open(root / "data" / "history-fetch.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert "history sync: running" in text()


def _day_run(conn, run_id, **kw):
    _run(conn, run_id, **kw)
    sync_store.insert_series(
        conn, run_id=run_id, op_seq=1, operation="gap", symbol="USDJPY",
        range_kind=sync_store.DAY_RANGE_KIND, range_start=NOW - timedelta(days=8),
        range_end=NOW - timedelta(days=7), day_utc="2026-11-02", started_at=NOW)
    conn.commit()


def test_a_day_run_never_stands_in_for_the_normal_sync(world):
    """1 日だけの照合が成功しても、通常の同期の失敗と再実行の案内は消えない。"""
    root, conn = world
    normal, day = "dd" * 6 + "4" + "333" + "8" + "3" * 15, "ee" * 6 + "4" + "444" + "8" + "4" * 15
    _run(conn, normal, status="failed", rc=1, failure="timeout", started=NOW - timedelta(days=3))
    _day_run(conn, day, started=NOW - timedelta(hours=1))
    observed = _collect(world).history_sync
    text = _text(world)
    assert observed.state is sh.SyncState.ATTENTION
    assert observed.last_run.status == "failed" and observed.last_success is None
    assert observed.last_day_run.status == "ok"
    assert sh.NextAction.RUN_SYNC in observed.next_actions
    assert "last --day run: status=ok" in text and "last success: none" in text


def test_only_day_runs_means_the_normal_sync_has_never_run(world):
    root, conn = world
    _day_run(conn, "ee" * 6 + "4" + "444" + "8" + "4" * 15)
    assert _collect(world).history_sync.state is sh.SyncState.NEVER_RUN


def test_open_gaps_are_counted_by_the_same_conditions_as_the_lists(world):
    root, conn = world
    _gap(conn, "OLDSYM", "2026-11-05", "primary_exact")
    _gap(conn, "OLDSYM", "2026-11-06", "unprocessed")
    _gap(conn, "JP225", "2026-13-45", "reference_suspected")
    _gap(conn, "JP225", "2026-02-30", "reference_suspected")
    observed = _collect(world).history_sync
    assert dict(observed.open_gaps) == {"primary_exact": 0, "reference_suspected": 0, "unprocessed": 0}
    assert observed.suspected == () and observed.next_actions == ()
    _gap(conn, "JP225", "2026-11-04", "reference_suspected")
    again = _collect(world).history_sync
    assert dict(again.open_gaps)["reference_suspected"] == 1
    assert again.next_actions == (sh.NextAction.LIST_GAPS,)


def test_the_allowed_reasons_come_from_the_sync_layer_alone(world, monkeypatch):
    from agentic_fx.backtest import history_sync as layer
    root, conn = world
    _run(conn, "bb" * 6 + "4" + "111" + "9" + "1" * 15, status="failed", rc=1, failure="brand_new_code")
    sync_store.record_series_failure(conn, "mt5", "5m", "USDJPY", error_code="partial",
                                     run_id="bb" * 6 + "4" + "111" + "9" + "1" * 15, now=NOW)
    shown = _collect(world).history_sync
    assert shown.last_run.failure_code == "unknown"
    assert shown.series[0].last_error == "partial"
    monkeypatch.setattr(layer, "REASON_CODES", layer.REASON_CODES | {"brand_new_code"})
    shown = _collect(world).history_sync
    assert shown.last_run.failure_code == "brand_new_code"
    assert {"failed", "partial"} <= layer.REASON_CODES


def test_not_configured_survives_a_malformed_mt5_section(world):
    root, conn = world
    settings = _settings(eval_source="none")
    settings.datafeed.mt5 = None
    result = sh.collect(root, settings, conn, "UTC", NOW)
    assert result.evaluation_history.state is sh.State.NOT_CONFIGURED
    assert result.history_sync.executor_unsupported is False


@pytest.mark.parametrize("status", ["deferred", "completed_with_gaps"])
def test_a_deferred_last_run_without_a_primary_gap_is_not_an_alarm(world, status):
    root, conn = world
    _run(conn, "cc" * 6 + "4" + "222" + "a" + "2" * 15, status=status, rc=3)
    conn.execute("UPDATE history_sync_runs SET deferred_reason='market_closed'")
    conn.commit()
    observed = _collect(world).history_sync
    text = _text(world)
    assert observed.state is sh.SyncState.DEFERRED and observed.next_actions == ()
    assert f"history sync: {status} (market_closed)" in text and "history sync: attention" not in text
    _gap(conn, "USDJPY", "2026-11-05", "primary_exact")
    assert _collect(world).history_sync.state is sh.SyncState.ATTENTION


def test_only_the_shown_suspected_rows_are_read_and_the_rest_is_counted(world):
    root, conn = world
    for day in range(1, 16):
        _gap(conn, "JP225", f"2026-10-{day:02d}", "reference_suspected")
    observed = _collect(world).history_sync
    assert len(observed.suspected) == sh._MAX_DAYS_SHOWN
    assert dict(observed.open_gaps)["reference_suspected"] == 15
    assert "(+5 more)" in _text(world)


def test_unknown_lock_does_not_mark_running_as_interrupted(world, monkeypatch):
    from agentic_fx import status
    _stale_running(world[1])
    monkeypatch.setattr(status, "probe_instance_lock", lambda root: (_ for _ in ()).throw(AssertionError("unexpected probe")))
    observed = _collect(world).history_sync
    assert observed.last_run.status == "running"
    assert observed.state == sh.SyncState.RUNNING


# ---- 参照銘柄の自動取得 -----------------------------------------------------------------


def _reference_record(conn, **overrides):
    import json
    from agentic_fx.store import alert_state
    record = {"version": 1, "last_run_at": "2026-11-10T05:00:00+00:00",
              "last_ok_at": "2026-11-10T05:10:00+00:00", "reason": None,
              "symbols": {"JP225": {"result": "ok", "reason": None, "inserted": 12,
                                    "last_bar": "2026-11-10T04:30:00+00:00",
                                    "review_day": "2026-11-05", "mismatch": None}}}
    record.update(overrides)
    alert_state.set(conn, alert_state.HISTORY_REFERENCE_STATE_KEY, json.dumps(record), now=NOW)


def test_a_recorded_reference_round_shows_the_runs_the_symbols_and_the_ending_reason(world):
    _reference_record(world[1], reason="timeout", last_ok_at=None, symbols={
        "JP225": {"result": "partial", "reason": "timeout", "inserted": 4,
                  "last_bar": "2026-11-10T04:30:00+00:00", "review_day": "2026-11-05",
                  "mismatch": {"day": "2026-11-09", "count": 2}}})
    text = _text(world)
    assert "auto fetch from the bridge enabled; last run 2026-11-10 14:00:00 +09:00 " \
           "(last complete -); the round ended: timeout" in text
    assert ("JP225: partial (timeout) last bar 2026-11-10 13:30:00 +09:00 inserted=4 "
            "reviewed to 2026-11-05") in text
    assert "既にある足と違う: 2 本 (2026-11-09" in text
    assert "`afx history sync --day 2026-11-09 --symbol JP225` で取り直して照合・記録できます" in text
    assert "取り直しても食い違いが出ない場合は、そのままでよい" in text


@pytest.mark.parametrize("word", ["fetch_in_progress", "manual_running"])
def test_a_round_that_found_the_lock_held_is_shown_by_its_word(world, word):
    _reference_record(world[1], reason=word, last_ok_at=None, symbols={})
    assert f"; the round ended: {word}" in _text(world)


def test_a_disabled_or_out_of_scope_reference_fetch_is_shown_by_its_cause_and_never_reads(world):
    _reference_record(world[1])
    off = _settings_with_reference()
    off.backtest.history_sync.auto_enabled = False
    ref = _collect(world, off).history_sync.reference
    assert (ref.state, ref.reason, ref.symbols) == (
        sh.PromoteState.DISABLED, "auto_enabled_false", ())
    assert "auto fetch from the bridge disabled (backtest.history_sync.auto_enabled=false); " \
           "manual sync only" in _text(world, off)
    none = _settings_with_reference()
    none.datafeed.watch_symbols = []
    assert _collect(world, none).history_sync.reference.reason == "no_reference_symbols"
    other = _settings_with_reference()
    other.datafeed.primary = "yfinance"
    other.datafeed.watch_symbols = []
    assert _collect(world, other).history_sync.reference.reason == "datafeed_primary_not_mt5"


def test_the_reference_fetch_is_not_shown_when_the_evaluation_source_is_not_mt5(world):
    other = _settings_with_reference()
    other.backtest.eval_source = "dukascopy"
    assert _collect(world, other).history_sync.reference is None
    assert "auto fetch from the bridge" not in _text(world, other)


def test_no_round_completing_for_24_open_hours_adds_one_line_and_not_before(world):
    _reference_record(world[1], last_ok_at="2026-11-09T05:00:00+00:00")
    assert "no complete round for 24 open hours" in _text(world)
    _reference_record(world[1], last_ok_at="2026-11-10T01:00:00+00:00")
    assert "no complete round" not in _text(world)
    # 一度も完走していなければ、最初の回から数える (最後の回からではない)
    _reference_record(world[1], last_ok_at=None, first_run_at="2026-11-09T05:00:00+00:00")
    assert "no complete round for 24 open hours" in _text(world)
    _reference_record(world[1], last_ok_at=None, first_run_at="2026-11-10T01:00:00+00:00")
    assert "no complete round" not in _text(world)


@pytest.mark.parametrize("value", [
    "not json", "[]", '{"version": 2}',
    '{"version": 1, "last_run_at": "x", "last_ok_at": null, "symbols": {}}',
    '{"version": 1, "last_run_at": "2026-11-10T06:00:00+00:00", "last_ok_at": null, "symbols": 3}',
    '{"version": 1, "last_run_at": "2026-11-10T06:00:00+00:00", "last_ok_at": null, '
    '"symbols": {"JP225": {"result": "boom"}}}',
    '{"version": 1, "last_run_at": "2026-11-10T06:00:00+00:00", "last_ok_at": null, '
    '"symbols": {"JP225": {"result": []}}}'])
def test_a_broken_reference_record_is_unreadable_and_never_drops_the_status(world, value):
    from agentic_fx.store import alert_state
    alert_state.set(world[1], alert_state.HISTORY_REFERENCE_STATE_KEY, value, now=NOW)
    result = _collect(world)
    assert result.history_sync.reference.record is sh.PromoteRecord.UNKNOWN
    assert "auto fetch from the bridge enabled; the last result is unreadable" in "\n".join(
        sh.render(result, "UTC"))
    assert result.evaluation_history.state is sh.State.READY


def test_a_missing_alert_state_table_does_not_drop_the_reference_block(world):
    world[1].execute("DROP TABLE alert_state")
    world[1].commit()
    assert _collect(world).history_sync.reference.record is sh.PromoteRecord.UNKNOWN


@pytest.mark.parametrize("reason", ["Bad Reason!", "private_token_abc123", "", "x" * 80, 5])
def test_a_reference_reason_outside_the_writers_words_is_shown_as_unknown(world, reason):
    _reference_record(world[1], reason=reason, symbols={
        "JP225": {"result": "failed", "reason": reason, "inserted": 0, "last_bar": None,
                  "review_day": None, "mismatch": None}})
    ref = _collect(world).history_sync.reference
    assert ref.symbols[0].reason == "unknown"
    text = _text(world)
    if isinstance(reason, str) and len(reason) > 4:
        assert reason not in text


def test_every_word_the_reference_writer_records_is_shown_as_written(world):
    from agentic_fx.core import history_reference
    for word in sorted(history_reference.REASONS):
        _reference_record(world[1], symbols={"JP225": {
            "result": "failed", "reason": word, "inserted": 0, "last_bar": None,
            "review_day": None, "mismatch": None}})
        assert _collect(world).history_sync.reference.symbols[0].reason == word


def test_only_the_configured_reference_symbols_are_shown_whatever_the_trading_pair(world):
    _reference_record(world[1], symbols={
        "JP225": {"result": "ok", "reason": None, "inserted": 1, "last_bar": None,
                  "review_day": None, "mismatch": None},
        "OLD": {"result": "ok", "reason": None, "inserted": 1, "last_bar": None,
                "review_day": None, "mismatch": None}})
    settings = _settings_with_reference()
    settings.pairs = ["EURUSD"]
    settings.datafeed.watch_symbols = ["USDJPY", "JP225"]
    ref = _collect(world, settings).history_sync.reference
    assert [i.symbol for i in ref.symbols] == ["JP225"]
    assert "USDJPY" not in "\n".join(sh._auto_reference_lines(ref, "UTC", NOW)).replace(
        "afx history sync", "")


def test_the_next_step_says_to_wait_for_the_automatic_fetch_only_when_it_is_enabled(world):
    root, conn = world
    _run(conn, "r" * 32, status="failed", rc=1)
    assert "参照銘柄は自動で取る" in _text(world)
    off = _settings_with_reference()
    off.backtest.history_sync.auto_enabled = False
    assert "参照銘柄は手動の同期だけで取ります" in _text(world, off)
    assert "参照銘柄は自動で取る" not in _text(world, off)


def test_only_open_hours_count_towards_the_stall_line():
    start = datetime(2026, 11, 7, 0, 0, tzinfo=UTC)         # 土曜 0 時 (閉場)
    assert sh._open_hours_since(start, datetime(2026, 11, 9, 12, 0, tzinfo=UTC)) == 14


@pytest.mark.parametrize(("fields", "line"), [
    ({"mismatch": {"day": "2026-11-09", "count": 1},
      "mismatches": [{"day": "2026-11-09", "count": 1}, {"day": "2026-11-02", "count": 2}]},
     "既にある足と違う: 3 本 (2026-11-09、2026-11-02、"),
    ({"mismatches": [{"day": f"2026-11-0{d}", "count": 1} for d in (9, 6, 5, 4, 3)]},
     "既にある足と違う: 5 本 (2026-11-09、2026-11-06、2026-11-05 ほか 2 日、"),
    ({"mismatch": {"day": "2026-11-09", "count": 2}}, "既にある足と違う: 2 本 (2026-11-09、"),
    ({"mismatches": ["x", {"day": "bad", "count": 1}, {"day": "2026-11-02", "count": 1}]},
     "既にある足と違う: 1 本 (2026-11-02、"),
    ({"mismatch": {"day": "bad", "count": 1}}, None),
    ({"mismatches": []}, None)])
def test_every_day_with_a_difference_is_shown_and_a_broken_entry_is_dropped(world, fields, line):
    _reference_record(world[1], symbols={
        "JP225": {"result": "ok", "reason": None, "inserted": 1, "last_bar": None,
                  "review_day": None, **fields}})
    text = _text(world)
    assert "JP225: ok" in text
    assert ("既にある足と違う" in text) is (line is not None) and (line is None or line in text)


def test_an_unstable_response_is_shown_by_its_word(world):
    _reference_record(world[1], symbols={
        "JP225": {"result": "failed", "reason": "response_unstable", "inserted": 0,
                  "last_bar": None, "review_day": None, "mismatches": []}})
    assert "JP225: failed (response_unstable)" in _text(world)


def test_the_mismatch_command_names_the_shown_days_and_the_symbol(world):
    _reference_record(world[1], symbols={
        "JP225": {"result": "ok", "reason": None, "inserted": 1, "last_bar": None,
                  "review_day": None,
                  "mismatches": [{"day": f"2026-11-0{d}", "count": 1} for d in (9, 6, 5, 4, 3)]}})
    text = _text(world)
    assert "`afx history sync --day 2026-11-09 --day 2026-11-06 --day 2026-11-05 --symbol JP225`" in text
    assert "--day 2026-11-04" not in text


def test_the_mismatch_command_leaves_out_a_day_that_is_not_final_yet(world):
    """当日は `--day` が断るので、案内のコマンドに入れない。"""
    def show(*days):
        _reference_record(world[1], symbols={
            "JP225": {"result": "ok", "reason": None, "inserted": 1, "last_bar": None,
                      "review_day": None, "mismatches": [{"day": d, "count": 1} for d in days]}})
        return _text(world)
    text = show("2026-11-10", "2026-11-09")
    assert "`afx history sync --day 2026-11-09 --symbol JP225`" in text
    assert "`afx history sync --day 2026-11-09 --symbol JP225`" in show("2026-11-09", "2026-01-05")
    only_today = show("2026-11-10")
    assert "--day 2026-11-10" not in only_today and "全部確定した (翌日以後の)" in only_today
