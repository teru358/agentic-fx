"""tests/loops/test_improve_loop_*.py 共有 fixture (プラン10 Task10、B3)。

`tests/loops/test_trade_loop.py` の `connect(tmp_path/"t.db")` +
`init_db(conn)` パターンを踏襲する。"""
from __future__ import annotations


import pytest

from agentic_fx.activity import ActivityLog
from agentic_fx.core.contracts import FixedClock
from agentic_fx.loops.improve_rpc_ledger import ImproveRpcLedger
from agentic_fx.loops.improve_run_context import ImproveRunContext
from agentic_fx.store import backlog as backlog_store
from agentic_fx.store import improve_runs as improve_runs_store
from agentic_fx.store import improve_waves
from agentic_fx.store import missions as missions_store
from agentic_fx.store.db import connect, connect_readonly, init_db
from tests.fixtures.improve_loop_min import NOW, SETTINGS, FakeRag as _FakeRag, build_loop


@pytest.fixture
def replayed_proposals(monkeypatch):
    """再生を偽装する test は intent source が呼ばれないので、再生で long の提案が
    足りるだけ出て、上乗せが正だったことにする。向きの検査は実物のまま (候補の
    config に `directions` の宣言が要る)。"""
    from agentic_fx.plugin import strategy_gate

    class _Replayed(strategy_gate.ProposalRecorder):
        def __init__(self, inner, *, pair, sink):
            super().__init__(inner, pair=pair, sink=sink)
            sink.extend(
                {"pair": pair, "decided_at": NOW, "direction": "long",
                 "entry_type": "market", "stop_loss": 1.0, "take_profit": 2.0,
                 "signal_close": 1.5}
                for _ in range(strategy_gate.MIN_DIRECTION_PROPOSALS))

    monkeypatch.setattr(strategy_gate, "ProposalRecorder", _Replayed)
    monkeypatch.setattr("agentic_fx.loops.improve_loop.ProposalRecorder", _Replayed)
    monkeypatch.setattr(
        strategy_gate, "_measure_excess",
        lambda *a, **kw: {"rules": 1, "value": 0.1, "reason": None})


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    init_db(c)
    yield c
    c.close()


@pytest.fixture
def clock():
    return FixedClock(NOW)


def _build_loop(conn, tmp_path, *, clock=None):
    return build_loop(conn, tmp_path, clock=clock)


@pytest.fixture
def loop_min(conn, tmp_path, clock):
    return _build_loop(conn, tmp_path, clock=clock)


@pytest.fixture
def loop_full(conn, tmp_path, clock):
    # precheck 2026-08-22 wave2: T10-B3 — loop_min と同一構築 (上記説明参照)
    loop = _build_loop(conn, tmp_path, clock=clock)
    loop._conn_for_test = conn  # テストシーム：conn close を回避
    return loop


@pytest.fixture
def loop_no_seam(tmp_path, clock):
    """束D検収是正 (verified-local-round1.md §11 #3, A20/A35/L-B7/ACC-B2):
    `loop_min`/`loop_full` は write/readonly 両 factory に**同一 conn**
    (`loop_min`) または `_conn_for_test` seam (`loop_full`) を立てるため、
    Tx-0 の原子性 (別接続からの durable commit 確認)・Tx-1 の真の CAS
    競合・`prepare()` の本番 conn 経路 (`_conn_for_test` 無し = 呼出ごとに
    close する側) が構造的に検証できない。この fixture は **seam を
    一切立てず**、`db_write_conn_factory`/`db_readonly_conn_factory` を
    本番 (`service.py:969`) と同型の「毎回 `db_path` へ新規接続」にする。
    既存の `loop_min`/`loop_full` は他テストの回帰を避けるため残す。"""
    from agentic_fx.loops.improve_loop import ImproveLoop

    db_path = tmp_path / "t.db"
    bootstrap = connect(db_path)
    init_db(bootstrap)
    bootstrap.close()
    loop = ImproveLoop(
        root=tmp_path, settings=SETTINGS, clock=clock,
        db_write_conn_factory=lambda: connect(db_path),
        db_readonly_conn_factory=lambda: connect_readonly(db_path),
        activity=ActivityLog(tmp_path / "activity.log"), rag=_FakeRag())
    return loop, db_path


@pytest.fixture
def loop_and_ctx(loop_min, conn, tmp_path):
    """`ImproveRunContext` を直接構築する軽量 fixture — `prepare()` の
    Tx-0/workdir 作成を経由せず、`commit()` 経由メソッド (`_select_and_bind`
    等) の単体テストに使う。"""
    staging_dir = tmp_path / "staging"
    source_snapshot_dir = tmp_path / "source"
    staging_dir.mkdir(parents=True, exist_ok=True)
    source_snapshot_dir.mkdir(parents=True, exist_ok=True)

    # 10.4+ 節のテスト用に backlog 行を作っておく
    # (test_out_of_partition_selection_is_not_rejected_only_logged が需要)
    # ID 1, 2 は allowed_backlog_ids に含まれる
    # ID 999 は存在するがまたれる allowed_backlog_ids に含まれない (out_of_partition 用)
    backlog_store.add(conn, "idea-1", "user", NOW)
    backlog_store.add(conn, "idea-2", "user", NOW)
    # sqlite3 の AUTOINCREMENT は挙動が複雑なため、999 を直接挿入
    conn.execute(
        "INSERT INTO improvement_backlog (id, idea, source, status, created_at, "
        "updated_at) VALUES (999, 'out-of-partition-idea', 'user', 'open', ?, ?)",
        (NOW.isoformat(),) * 2)
    conn.commit()

    ledger = ImproveRpcLedger(rpc_timeout_sec_by_kind={
        "run_backtest": 600.0, "analyze_corr": 600.0})
    ctx = ImproveRunContext(
        mission_id=1, run_id=1, staging_dir=staging_dir,
        source_snapshot_dir=source_snapshot_dir,
        allowed_backlog_ids=frozenset({1, 2}),  # 10.4 用に設定
        slot_key=None, ledger=ledger, rpc_handlers={})
    return loop_min, ctx, conn


@pytest.fixture
def loop_and_ctx_with_open_backlog(loop_min, conn, tmp_path, clock):
    """`loop_and_ctx` を拡張し、open status の backlog 行と実際の run 行を
    1 件ずつ作成して返す (10.5 の _select_and_bind テスト用)。"""
    staging_dir = tmp_path / "staging"
    source_snapshot_dir = tmp_path / "source"
    staging_dir.mkdir(parents=True, exist_ok=True)
    source_snapshot_dir.mkdir(parents=True, exist_ok=True)

    # backlog 行を複数作成 (パターンマッチに引っかからないもので準備)
    conn.execute(
        "INSERT INTO improvement_backlog (id, idea, source, status, created_at, "
        "updated_at) VALUES (999, 'out-of-partition-idea', 'user', 'open', ?, ?)",
        (NOW.isoformat(),) * 2)
    # open status の backlog を 1 件追加 (テスト用に使う)
    backlog_id = backlog_store.add(conn, "selectable-idea", "user", NOW)

    # 実際の mission/run を作成
    mission_id = missions_store.start(
        conn, "improve", loop_min._settings.runner.improve.backend,
        loop_min._settings.runner.improve.model, now=NOW, commit=False)
    run_id = improve_runs_store.start(
        conn, backlog_id=None, mission_id=mission_id, now=NOW, commit=False)
    conn.commit()

    ledger = ImproveRpcLedger(rpc_timeout_sec_by_kind={
        "run_backtest": 600.0, "analyze_corr": 600.0})
    ctx = ImproveRunContext(
        mission_id=mission_id, run_id=run_id, staging_dir=staging_dir,
        source_snapshot_dir=source_snapshot_dir,
        allowed_backlog_ids=frozenset({1, 2}),
        slot_key=None, ledger=ledger, rpc_handlers={})
    return loop_min, ctx, conn, backlog_id


@pytest.fixture
def mission_and_run_fixture(conn, clock):
    """`missions`+`improvement_backlog`+`improvement_runs` の最小行を作り
    `(mission_id, run_id, backlog_id)` を返す (slot 無し = 手動 one-shot 相当)。

    D-10 是正 (M7 pin 案、検収 3-b): 素朴に 1 件ずつ作ると
    `mission_id == run_id == 1` に縮退し、`reconcile_report_outbox` の
    part path キーが `row['mission_id']` か `row['id']` (run id) かを
    区別できなくなる (10.9 M7 が SURVIVED した根本原因)。捨て mission を
    1 件先に `missions` へ挿入して mission_id をずらす —
    `improvement_runs` は別テーブルの自動採番なので run_id には影響しない
    (`mission_id=2, run_id=1` になる)。"""
    _ = missions_store.start(
        conn, "improve", "codex", "gpt-5", clock.now(), commit=False)
    mission_id = missions_store.start(
        conn, "improve", "codex", "gpt-5", clock.now(), commit=False)
    backlog_id = backlog_store.add(conn, "idea", "user", clock.now())
    run_id = improve_runs_store.start(
        conn, None, clock.now(), mission_id=mission_id, commit=False)
    conn.commit()
    return mission_id, run_id, backlog_id


@pytest.fixture
def mission_and_run_fixture_with_slot(conn, clock):
    """`mission_and_run_fixture` に加え、wave/slot を作って claim 済みに
    した `(mission_id, run_id, backlog_id, slot_key)` を返す。"""
    period_key = "2026-W34"
    improve_waves.create_wave_and_slots(
        conn, period_key=period_key, now=clock.now(), expected=1, commit=False)
    mission_id = missions_store.start(
        conn, "improve", "codex", "gpt-5", clock.now(), commit=False)
    claimed = improve_waves.claim_slot(
        conn, period_key=period_key, k=0, mission_id=mission_id,
        now=clock.now(), commit=False)
    assert claimed
    backlog_id = backlog_store.add(conn, "idea", "user", clock.now())
    run_id = improve_runs_store.start(
        conn, None, clock.now(), mission_id=mission_id, commit=False)
    conn.commit()
    return mission_id, run_id, backlog_id, (period_key, 0)


@pytest.fixture
def conn_with_approved_strategy(conn, clock):
    """10.7 節の baseline 照合 (`approval_requests.status='approved'` の
    最新行での近似、統合裁定 R-i12) が読む承認済み plugin 行を 1 件作る。
    `approvals` テーブルの列名は Task 8 の詳細節が正 — ここでは
    `store/approvals.py::create` をそのまま使う。"""
    from agentic_fx.store import approvals as approvals_store

    approvals_store.create(
        conn, kind="plugin",
        payload={"name": "baseline_strategy", "kind": "strategy",
                 "content_hash": "baseline-hash"},
        now=clock.now(), commit=False)
    conn.execute(
        "UPDATE approval_requests SET status='approved' WHERE id="
        "(SELECT id FROM approval_requests ORDER BY id DESC LIMIT 1)")
    conn.commit()
    return conn


def _prepare_wave_slot(conn, *, period_key: str, k: int, now, expected: int = 1):
    """wave+slot を `reserved` のまま用意する (claim 前状態が要るテスト用)。"""
    improve_waves.create_wave_and_slots(
        conn, period_key=period_key, now=now, expected=expected, commit=True)
    return period_key, k
