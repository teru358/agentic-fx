"""signals ストアのテスト (プラン 7 Task 7)。

signals は 4 状態 (pending/claimed/consumed/abandoned) のキュー。§5 の
「3 段階」は正常系遷移 (pending → claimed → consumed) の呼称で、abandoned
は requeue 上限超過 / 鮮度切れの終端状態。

コントローラ解決 (task-7-brief.md 添付) の骨子:
- 格納値は isoformat ('T' 区切り)。SQLite の datetime() は 'T' 区切りを
  受理するが返り値はスペース区切りなので、鮮度・lease 判定は両辺を
  datetime() で正規化して比較する ('T' vs ' ' 文字列比較の罠)。
- claim_oldest の freshness_bars=None は鮮度条件そのものを WHERE から
  外す (ゲート無効)。
- CASE 式 (timeframe→分) は PLUGIN_TIMEFRAMES と同期必須 — 同期テストを
  必ず置く。
- requeue の上限判定は「現在の requeue_count >= max_requeue なら
  abandoned (増分なし)、未満なら pending + requeue_count+1」
  (controller 解決 #6 の逐語)。reclaim_expired も同じ判定を通す。

**Task 13 (プラン9 束D、設計書 D5)**: claimed_by_mission_id に
missions(id) への FK が付いたため、claim_oldest に渡す mission_id は
実在する missions 行でなければならない。以前はダミー整数リテラル
(1, 2, 3, ...) を使っていたが、`_mid(conn)` で実在する missions 行を
作ってその id を渡す。consume() の mismatch 比較や、naive now を拒否する
テストのように SQL の UPDATE が実行されない (=書き込みが起きない) 箇所は
FK の影響を受けないため変更していない。
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentic_fx.backtest.timeframes import PLUGIN_TIMEFRAMES
from agentic_fx.store import missions, signals
from agentic_fx.store.db import connect, init_db

NOW = datetime(2026, 8, 3, 12, 0, tzinfo=timezone.utc)


def _conn(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    return conn


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _add(conn, *, bar_ts: datetime, content_hash="h1", pair="USDJPY",
         timeframe="1h", kind="strategy", payload=None, now=NOW):
    return signals.add(
        conn, plugin="p.py", content_hash=content_hash, pair=pair,
        timeframe=timeframe, bar_ts=_iso(bar_ts), kind=kind,
        payload=payload or {"x": 1}, now=now,
        contract_version="executable_v1" if kind == "strategy" else None)


def _mid(conn) -> int:
    """テスト用に実在する missions 行を 1 つ作り、その id を返す
    (Task 13: claim_oldest が書き込む mission id は missions テーブルに
    実在しないと sqlite3.IntegrityError になる)。"""
    return missions.start(conn, "trade", "local", "m", NOW)


# ---------------------------------------------------------------------
# ① 重複キー 2 回目 None
# ---------------------------------------------------------------------
def test_add_duplicate_key_returns_none_on_second_insert(tmp_path):
    conn = _conn(tmp_path)
    bar_ts = NOW
    first = _add(conn, bar_ts=bar_ts)
    second = _add(conn, bar_ts=bar_ts)
    assert isinstance(first, int)
    assert second is None
    rows = conn.execute("SELECT COUNT(*) c FROM signals").fetchone()
    assert rows["c"] == 1


# ---------------------------------------------------------------------
# ② content_hash 違いは別行
# ---------------------------------------------------------------------
def test_add_different_content_hash_is_separate_row(tmp_path):
    conn = _conn(tmp_path)
    bar_ts = NOW
    first = _add(conn, bar_ts=bar_ts, content_hash="h1")
    second = _add(conn, bar_ts=bar_ts, content_hash="h2")
    assert isinstance(first, int) and isinstance(second, int)
    assert first != second
    rows = conn.execute("SELECT COUNT(*) c FROM signals").fetchone()
    assert rows["c"] == 2


# ---------------------------------------------------------------------
# ③ claim_oldest が bar_ts 最古
# ---------------------------------------------------------------------
def _decide(conn, signal_id, status):
    if status == "pending":
        return
    assert signals.claim_oldest(
        conn, mission_id=_mid(conn), now=NOW, freshness_bars=None)["id"] == signal_id
    if status == "consumed":
        mid = conn.execute("SELECT claimed_by_mission_id FROM signals WHERE id=?",
                           (signal_id,)).fetchone()[0]
        signals.consume(conn, signal_id, mission_id=mid, now=NOW)
    elif status == "abandoned":
        signals.abandon_claimed(conn, signal_id, now=NOW, reason="source_inactive")


@pytest.mark.parametrize(("status", "added"), [
    ("pending", True), ("claimed", True), ("abandoned", True), ("consumed", False)])
def test_add_skips_a_bar_another_version_already_decided(tmp_path, status, added):
    conn = _conn(tmp_path)
    bar = NOW - timedelta(hours=1)
    _decide(conn, _add(conn, bar_ts=bar), status)

    assert (_add(conn, bar_ts=bar, content_hash="h2") is not None) is added
    assert signals.decided_by_other_version(
        conn, plugin="p.py", content_hash="h2", pair="USDJPY",
        timeframe="1h", bar_ts=_iso(bar)) is not added


@pytest.mark.parametrize("change", [
    {"plugin": "q.py"}, {"pair": "EURUSD"}, {"timeframe": "15m"},
    {"bar_ts": _iso(NOW)}])
def test_add_keeps_other_strategies_pairs_timeframes_and_bars(tmp_path, change):
    conn = _conn(tmp_path)
    bar = NOW - timedelta(hours=1)
    _decide(conn, _add(conn, bar_ts=bar), "consumed")
    key = {"plugin": "p.py", "content_hash": "h2", "pair": "USDJPY",
           "timeframe": "1h", "bar_ts": _iso(bar), **change}

    assert signals.add(conn, **key, kind="strategy", payload={}, now=NOW,
                       contract_version="executable_v1") is not None
    assert signals.decided_by_other_version(conn, **key) is False


def test_add_compares_the_bar_as_an_instant(tmp_path):
    conn = _conn(tmp_path)
    bar = NOW - timedelta(hours=1)
    _decide(conn, _add(conn, bar_ts=bar), "consumed")

    assert _add(conn, bar_ts=bar.astimezone(timezone(timedelta(hours=9))),
                content_hash="h2") is None


def test_the_version_that_decided_the_bar_is_not_another_version(tmp_path):
    conn = _conn(tmp_path)
    bar = NOW - timedelta(hours=1)
    _decide(conn, _add(conn, bar_ts=bar), "consumed")

    assert _add(conn, bar_ts=bar) is None
    assert signals.decided_by_other_version(
        conn, plugin="p.py", content_hash="h1", pair="USDJPY",
        timeframe="1h", bar_ts=_iso(bar)) is False


def test_claim_oldest_picks_oldest_bar_ts_even_if_inserted_later(tmp_path):
    """新しい bar_ts を先に INSERT する (id ASC だけでは正しい行を選べない
    ことを保証する — ORDER BY datetime(bar_ts) が効いているかの killer)。"""
    conn = _conn(tmp_path)
    newer_id = _add(conn, bar_ts=datetime(2026, 8, 3, 11, 0, tzinfo=timezone.utc),
                    content_hash="newer")
    older_id = _add(conn, bar_ts=datetime(2026, 8, 3, 9, 0, tzinfo=timezone.utc),
                    content_hash="older")
    assert newer_id < older_id  # id 順は逆 (先に入れた方が古い bar_ts)

    m1 = _mid(conn)
    claimed = signals.claim_oldest(conn, mission_id=m1, now=NOW,
                                    freshness_bars=None)
    assert claimed is not None
    assert claimed["id"] == older_id
    assert claimed["status"] == "claimed"
    assert claimed["claimed_by_mission_id"] == m1


# ---------------------------------------------------------------------
# ④ 2 連続 claim は別行
# ---------------------------------------------------------------------
def test_two_consecutive_claims_return_different_rows(tmp_path):
    conn = _conn(tmp_path)
    id1 = _add(conn, bar_ts=datetime(2026, 8, 3, 9, 0, tzinfo=timezone.utc),
              content_hash="a")
    id2 = _add(conn, bar_ts=datetime(2026, 8, 3, 10, 0, tzinfo=timezone.utc),
              content_hash="b")
    c1 = signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                              freshness_bars=None)
    c2 = signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                              freshness_bars=None)
    assert {c1["id"], c2["id"]} == {id1, id2}
    assert c1["id"] != c2["id"]
    c3 = signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                              freshness_bars=None)
    assert c3 is None  # もう pending は無い


# ---------------------------------------------------------------------
# ⑤ consume の mission_id 不一致拒否
# ---------------------------------------------------------------------
def test_consume_rejects_mismatched_mission_id(tmp_path):
    conn = _conn(tmp_path)
    _add(conn, bar_ts=NOW)
    claimed = signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                                    freshness_bars=None)
    with pytest.raises(ValueError, match="not claimed"):
        # 999 は claimed_by_mission_id へ書き込まれない (WHERE の比較にしか
        # 使われない) ため実在の missions 行である必要は無い。
        signals.consume(conn, claimed["id"], mission_id=999, now=NOW)
    row = conn.execute("SELECT status FROM signals WHERE id=?",
                       (claimed["id"],)).fetchone()
    assert row["status"] == "claimed"  # 拒否されたので状態不変


def test_consume_succeeds_with_matching_mission_id(tmp_path):
    conn = _conn(tmp_path)
    _add(conn, bar_ts=NOW)
    m1 = _mid(conn)
    claimed = signals.claim_oldest(conn, mission_id=m1, now=NOW,
                                    freshness_bars=None)
    signals.consume(conn, claimed["id"], mission_id=m1, now=NOW)
    row = conn.execute("SELECT status FROM signals WHERE id=?",
                       (claimed["id"],)).fetchone()
    assert row["status"] == "consumed"


def test_consume_rejects_non_claimed_status(tmp_path):
    """pending のまま consume しようとすると拒否 (fail closed)。"""
    conn = _conn(tmp_path)
    sid = _add(conn, bar_ts=NOW)
    with pytest.raises(ValueError, match="not claimed"):
        signals.consume(conn, sid, mission_id=1, now=NOW)


# ---------------------------------------------------------------------
# ⑥ requeue 上限超過 abandoned (境界を厳密にピン: >= max_requeue で
#    abandoned、増分なし。未満は pending + requeue_count+1)
# ---------------------------------------------------------------------
def test_requeue_boundary_table(tmp_path):
    conn = _conn(tmp_path)
    max_requeue = 2
    sid = _add(conn, bar_ts=NOW)

    signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                         freshness_bars=None)
    status = signals.requeue(conn, sid, now=NOW, max_requeue=max_requeue)
    assert status == "pending"
    row = conn.execute("SELECT requeue_count FROM signals WHERE id=?",
                       (sid,)).fetchone()
    assert row["requeue_count"] == 1

    signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                         freshness_bars=None)
    status = signals.requeue(conn, sid, now=NOW, max_requeue=max_requeue)
    assert status == "pending"
    row = conn.execute("SELECT requeue_count FROM signals WHERE id=?",
                       (sid,)).fetchone()
    assert row["requeue_count"] == 2

    signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                         freshness_bars=None)
    status = signals.requeue(conn, sid, now=NOW, max_requeue=max_requeue)
    assert status == "abandoned"  # requeue_count(2) >= max_requeue(2)
    row = conn.execute(
        "SELECT status, requeue_count, claimed_by_mission_id, claimed_at "
        "FROM signals WHERE id=?", (sid,)).fetchone()
    assert row["status"] == "abandoned"
    assert row["requeue_count"] == 2  # abandoned 分岐では増分しない
    assert row["claimed_by_mission_id"] is None
    assert row["claimed_at"] is None


def test_requeue_rejects_non_claimed_status(tmp_path):
    conn = _conn(tmp_path)
    sid = _add(conn, bar_ts=NOW)
    with pytest.raises(ValueError, match="is not claimed"):
        signals.requeue(conn, sid, now=NOW, max_requeue=2)


def test_abandon_claimed_ends_the_signal_without_spending_a_requeue(tmp_path):
    conn = _conn(tmp_path)
    sid = _add(conn, bar_ts=NOW)
    signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW, freshness_bars=None)

    signals.abandon_claimed(conn, sid, now=NOW, reason="freshness_expired")

    row = conn.execute("SELECT status, requeue_count, claimed_by_mission_id, claimed_at "
                       "FROM signals WHERE id=?", (sid,)).fetchone()
    assert tuple(row) == ("abandoned", 0, None, None)
    with pytest.raises(ValueError, match="is not claimed"):
        signals.abandon_claimed(conn, sid, now=NOW, reason="freshness_expired")


# ---------------------------------------------------------------------
# ⑦ reclaim_expired: 期限内は不変・期限切れは requeue_count 増・
#    上限超過 abandoned。lease 境界 <= を厳密にピン。
# ---------------------------------------------------------------------
def test_reclaim_expired_boundary_and_transitions(tmp_path):
    conn = _conn(tmp_path)
    lease_min = 15
    max_requeue = 2

    # 期限内 (claimed_at == now - 14min, cutoff は now - 15min): 不変
    within_id = _add(conn, bar_ts=NOW, content_hash="within")
    signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                         freshness_bars=None)
    within_claimed_at = NOW - timedelta(minutes=14)
    conn.execute("UPDATE signals SET claimed_at=? WHERE id=?",
                (within_claimed_at.isoformat(), within_id))

    # ちょうど境界 (claimed_at == now - 15min): <= なので回収対象
    boundary_id = _add(conn, bar_ts=NOW, content_hash="boundary")
    signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                         freshness_bars=None)
    boundary_claimed_at = NOW - timedelta(minutes=15)
    conn.execute("UPDATE signals SET claimed_at=? WHERE id=?",
                (boundary_claimed_at.isoformat(), boundary_id))

    # 期限切れ・requeue_count=1 で上限未満 → pending + count=2
    expired_id = _add(conn, bar_ts=NOW, content_hash="expired")
    signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                         freshness_bars=None)
    conn.execute(
        "UPDATE signals SET claimed_at=?, requeue_count=1 WHERE id=?",
        ((NOW - timedelta(hours=2)).isoformat(), expired_id))

    # 期限切れ・requeue_count=2 (>= max_requeue) → abandoned・増分なし
    over_id = _add(conn, bar_ts=NOW, content_hash="over")
    signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                         freshness_bars=None)
    conn.execute(
        "UPDATE signals SET claimed_at=?, requeue_count=2 WHERE id=?",
        ((NOW - timedelta(hours=2)).isoformat(), over_id))
    conn.commit()

    result = signals.reclaim_expired(conn, now=NOW, lease_min=lease_min,
                                     max_requeue=max_requeue)
    assert sorted(result) == sorted(["pending", "pending", "abandoned"])

    def _row(sid):
        return dict(conn.execute(
            "SELECT status, requeue_count, claimed_by_mission_id, claimed_at "
            "FROM signals WHERE id=?", (sid,)).fetchone())

    within = _row(within_id)
    assert within["status"] == "claimed"  # 不変
    assert within["requeue_count"] == 0

    boundary = _row(boundary_id)
    assert boundary["status"] == "pending"  # 境界含む (<=)
    assert boundary["requeue_count"] == 1

    expired = _row(expired_id)
    assert expired["status"] == "pending"
    assert expired["requeue_count"] == 2
    assert expired["claimed_by_mission_id"] is None

    over = _row(over_id)
    assert over["status"] == "abandoned"
    assert over["requeue_count"] == 2  # 増分なし
    assert over["claimed_by_mission_id"] is None


# ---------------------------------------------------------------------
# ⑧ abandoned は claim 対象外
# ---------------------------------------------------------------------
def test_abandoned_is_not_claimable(tmp_path):
    conn = _conn(tmp_path)
    sid = _add(conn, bar_ts=NOW)
    signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                         freshness_bars=None)
    signals.requeue(conn, sid, now=NOW, max_requeue=0)  # 即 abandoned
    row = conn.execute("SELECT status FROM signals WHERE id=?",
                       (sid,)).fetchone()
    assert row["status"] == "abandoned"
    claimed = signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                                   freshness_bars=None)
    assert claimed is None


# ---------------------------------------------------------------------
# ⑨ expire_stale: freshness 超過の pending が abandoned・以内は残る・
#    claimed には触れない
# ---------------------------------------------------------------------
def test_expire_stale_only_touches_stale_pending(tmp_path):
    conn = _conn(tmp_path)
    freshness_bars = 2  # 1h × 2 = 120min cutoff

    stale_id = _add(conn, bar_ts=datetime(2026, 8, 3, 9, 0, tzinfo=timezone.utc),
                    content_hash="stale")  # 3h 前 -> stale
    fresh_id = _add(conn, bar_ts=datetime(2026, 8, 3, 11, 0, tzinfo=timezone.utc),
                    content_hash="fresh")  # 1h 前 -> fresh
    claimed_stale_id = _add(
        conn, bar_ts=datetime(2026, 8, 3, 9, 0, tzinfo=timezone.utc),
        content_hash="claimed_stale")  # stale だが claimed 済み → 触れない
    # claim_oldest は bar_ts 最古優先で stale_id (同じ bar_ts だが id が
    # 若い) を選んでしまうため、対象行を直接 claimed にする (このテストは
    # claim_oldest の選択ロジックではなく expire_stale の対象範囲を見る)。
    # Task 13: claimed_by_mission_id には実在する mission id が要る。
    m1 = _mid(conn)
    conn.execute("UPDATE signals SET status='claimed', "
                "claimed_by_mission_id=?, claimed_at=? WHERE id=?",
                (m1, NOW.isoformat(), claimed_stale_id))
    conn.commit()
    row = conn.execute("SELECT status FROM signals WHERE id=?",
                       (claimed_stale_id,)).fetchone()
    assert row["status"] == "claimed"

    result = signals.expire_stale(conn, now=NOW, freshness_bars=freshness_bars)
    assert result.total == 1
    assert result.invalid_timeframe == ()

    assert conn.execute("SELECT status FROM signals WHERE id=?",
                        (stale_id,)).fetchone()["status"] == "abandoned"
    assert conn.execute("SELECT status FROM signals WHERE id=?",
                        (fresh_id,)).fetchone()["status"] == "pending"
    assert conn.execute("SELECT status FROM signals WHERE id=?",
                        (claimed_stale_id,)).fetchone()["status"] == "claimed"


# ---------------------------------------------------------------------
# ⑩ 1h/4h/1d 混在の pending で timeframe 別 cutoff が SQL 内で正しく効く
#    (codex R3 C1 killer)
# ---------------------------------------------------------------------
def test_expire_stale_mixed_timeframes_cutoff(tmp_path):
    conn = _conn(tmp_path)
    freshness_bars = 2
    # 1h の 3 バー前 (3h 前) = stale (cutoff 2*60=120min)
    h1_id = _add(conn, bar_ts=datetime(2026, 8, 3, 9, 0, tzinfo=timezone.utc),
                content_hash="h1", timeframe="1h")
    # 4h の 3 バー前 相当 (12h 前と見せかけて実際は 3h 前 = fresh。
    # cutoff は 2*240=480min=8h なので 3h 前は fresh)
    h4_id = _add(conn, bar_ts=datetime(2026, 8, 3, 9, 0, tzinfo=timezone.utc),
                content_hash="h4", timeframe="4h")
    # 1d の 3 時間前 = fresh (cutoff 2*1440=2880min=48h)
    d1_id = _add(conn, bar_ts=datetime(2026, 8, 3, 9, 0, tzinfo=timezone.utc),
                content_hash="d1", timeframe="1d")

    result = signals.expire_stale(conn, now=NOW, freshness_bars=freshness_bars)
    assert result.total == 1  # 1h の行だけ stale
    assert result.invalid_timeframe == ()

    assert conn.execute("SELECT status FROM signals WHERE id=?",
                        (h1_id,)).fetchone()["status"] == "abandoned"
    assert conn.execute("SELECT status FROM signals WHERE id=?",
                        (h4_id,)).fetchone()["status"] == "pending"
    assert conn.execute("SELECT status FROM signals WHERE id=?",
                        (d1_id,)).fetchone()["status"] == "pending"


# ---------------------------------------------------------------------
# 未知 timeframe の pending は「claim も expire もされない不死身の
# pending」にならず、expire_stale で abandoned へ落ちる (`_TF_MINUTES_CASE`
# が NULL を返す行 = 通常経路の cutoff 判定ができない行を無条件 stale
# 扱いにする)。理由付き通知に必要な行情報を呼び出し側へ返す。
# ---------------------------------------------------------------------
def test_expire_stale_abandons_unknown_timeframe_pending(tmp_path):
    conn = _conn(tmp_path)
    valid_id = _add(conn, bar_ts=datetime(2026, 8, 3, 11, 0, tzinfo=timezone.utc),
                    content_hash="valid")  # fresh (1h 前)
    unknown_id = _add(conn, bar_ts=datetime(2026, 8, 3, 11, 0, tzinfo=timezone.utc),
                      content_hash="unknown")
    conn.execute("UPDATE signals SET timeframe='9x' WHERE id=?", (unknown_id,))
    conn.commit()

    result = signals.expire_stale(conn, now=NOW, freshness_bars=2)
    assert result.total == 1
    assert len(result.invalid_timeframe) == 1
    abandoned = result.invalid_timeframe[0]
    assert abandoned.id == unknown_id
    assert abandoned.plugin == "p.py"
    assert abandoned.timeframe == "9x"

    assert conn.execute("SELECT status FROM signals WHERE id=?",
                        (unknown_id,)).fetchone()["status"] == "abandoned"
    assert conn.execute("SELECT status FROM signals WHERE id=?",
                        (valid_id,)).fetchone()["status"] == "pending"


def test_expire_stale_works_on_connection_without_row_factory(tmp_path):
    conn = _conn(tmp_path)
    unknown_id = _add(conn, bar_ts=datetime(2026, 8, 3, 11, 0, tzinfo=timezone.utc),
                      content_hash="unknown")
    conn.execute("UPDATE signals SET timeframe='9x' WHERE id=?", (unknown_id,))
    conn.commit()
    conn.row_factory = None  # 素の sqlite3.Connection (tuple 行)

    result = signals.expire_stale(conn, now=NOW, freshness_bars=2)
    assert result.total == 1
    assert result.invalid_timeframe == (
        signals.AbandonedRow(id=unknown_id, plugin="p.py", timeframe="9x"),)


# ---------------------------------------------------------------------
# ⑪ expire_stale を呼ばずに claim_oldest だけ呼んでも stale 行は claim
#    されない (claim 側の鮮度条件ピン)
# ---------------------------------------------------------------------
def test_claim_oldest_skips_stale_row_without_expire_stale(tmp_path):
    conn = _conn(tmp_path)
    freshness_bars = 2
    # stale (bar_ts が古い方) と fresh (新しい方) の 2 行。bar_ts 最古優先
    # だけを見ると stale の方が選ばれてしまう — 鮮度ゲートが効いているかの
    # killer。
    stale_id = _add(conn, bar_ts=datetime(2026, 8, 3, 9, 0, tzinfo=timezone.utc),
                    content_hash="stale")  # 3h 前 -> stale (1h tf, cutoff 2h)
    fresh_id = _add(conn, bar_ts=datetime(2026, 8, 3, 11, 30,
                                          tzinfo=timezone.utc),
                    content_hash="fresh")  # 30min 前 -> fresh

    claimed = signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                                   freshness_bars=freshness_bars)
    assert claimed is not None
    assert claimed["id"] == fresh_id  # stale はスキップされ fresh が選ばれる

    # stale 行はまだ pending のまま (claim も expire もされていない)
    row = conn.execute("SELECT status FROM signals WHERE id=?",
                       (stale_id,)).fetchone()
    assert row["status"] == "pending"


# ---------------------------------------------------------------------
# claim 経路でも timeframe 別 cutoff が効くことをピン (⑩ は expire_stale
# 経由、⑪ は 1h のみでの claim 経路だったため、claim が「行ごとの
# timeframe」で cutoff を計算していることを直接見るテストが無かった —
# advisor 指摘)。
# ---------------------------------------------------------------------
def test_claim_oldest_computes_cutoff_per_row_timeframe(tmp_path):
    conn = _conn(tmp_path)
    freshness_bars = 2
    # 1h, bar_ts が古い方 (3h 前) -> stale (cutoff 2*60=120min)。bar_ts が
    # 最古なので鮮度ゲートが無ければこちらが選ばれてしまう。
    stale_1h_id = _add(
        conn, bar_ts=datetime(2026, 8, 3, 9, 0, tzinfo=timezone.utc),
        content_hash="stale_1h", timeframe="1h")
    # 4h, 同じく 3h 前だが cutoff は 2*240=480min=8h なので fresh。
    fresh_4h_id = _add(
        conn, bar_ts=datetime(2026, 8, 3, 9, 0, tzinfo=timezone.utc),
        content_hash="fresh_4h", timeframe="4h")

    claimed = signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                                   freshness_bars=freshness_bars)
    assert claimed is not None
    assert claimed["id"] == fresh_4h_id  # stale な 1h 行はスキップされる

    row = conn.execute("SELECT status FROM signals WHERE id=?",
                       (stale_1h_id,)).fetchone()
    assert row["status"] == "pending"  # stale 行はまだ触れられていない


# ---------------------------------------------------------------------
# claim_oldest の freshness_bars=None はゲート無効 (stale でも claim 対象)
# ---------------------------------------------------------------------
def test_claim_oldest_freshness_none_disables_gate(tmp_path):
    conn = _conn(tmp_path)
    stale_id = _add(conn, bar_ts=datetime(2026, 8, 1, 0, 0, tzinfo=timezone.utc))
    claimed = signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                                   freshness_bars=None)
    assert claimed is not None
    assert claimed["id"] == stale_id


# ---------------------------------------------------------------------
# CASE 式 (_TF_MINUTES_CASE) の PLUGIN_TIMEFRAMES との同期テスト
# ---------------------------------------------------------------------
def test_tf_minutes_case_synced_with_plugin_timeframes():
    case_tfs = set(re.findall(r"WHEN '([^']+)'", signals._TF_MINUTES_CASE))
    assert case_tfs == set(PLUGIN_TIMEFRAMES)


# ---------------------------------------------------------------------
# add(): timeframe は PLUGIN_TIMEFRAMES 限定 (CASE が NULL を返す組み合わせ
# を db に入れさせない — 入ってしまうと鮮度判定不能な不死身 pending になる)
# ---------------------------------------------------------------------
def test_add_rejects_timeframe_outside_plugin_timeframes(tmp_path):
    conn = _conn(tmp_path)
    with pytest.raises(ValueError, match="timeframe"):
        signals.add(conn, plugin="p.py", content_hash="h", pair="USDJPY",
                    timeframe="5m", bar_ts=_iso(NOW), kind="signal",
                    payload={}, now=NOW)


# ---------------------------------------------------------------------
# pending_exists / recent
# ---------------------------------------------------------------------
def test_pending_exists(tmp_path):
    conn = _conn(tmp_path)
    assert signals.pending_exists(conn, now=NOW, freshness_bars=1) is False
    _add(conn, bar_ts=NOW)
    assert signals.pending_exists(conn, now=NOW, freshness_bars=1) is True


def test_only_executable_strategy_is_claimable_and_reference_payload_is_cleaned(
        tmp_path):
    conn = _conn(tmp_path)
    reference = _add(conn, bar_ts=NOW - timedelta(hours=4), kind="signal",
                     content_hash="reference")
    legacy = _add(conn, bar_ts=NOW - timedelta(hours=3), kind="strategy",
                  content_hash="legacy")
    executable = _add(conn, bar_ts=NOW - timedelta(hours=2), kind="strategy",
                      content_hash="executable")
    conn.execute("UPDATE signals SET contract_version=NULL WHERE id=?", (legacy,))
    conn.execute("UPDATE signals SET contract_version='executable_v1' WHERE id=?",
                 (executable,))
    conn.commit()

    assert signals.pending_exists(conn, now=NOW, freshness_bars=None)
    claimed = signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                                   freshness_bars=None)
    assert claimed["id"] == executable

    result = signals.expire_stale(conn, now=NOW, freshness_bars=1)
    assert result.total == 2
    rows = {r["id"]: dict(r) for r in conn.execute(
        "SELECT id,status,abandon_reason FROM signals")}
    assert rows[reference]["abandon_reason"] == "ineligible_cleanup"
    assert rows[legacy]["abandon_reason"] == "ineligible_cleanup"


def test_consume_in_tx_and_finish_in_tx_rollback_together(tmp_path):
    conn = _conn(tmp_path)
    sid = _add(conn, bar_ts=NOW, kind="strategy", content_hash="executable")
    conn.execute("UPDATE signals SET contract_version='executable_v1' WHERE id=?", (sid,))
    conn.commit()
    mid = _mid(conn)
    signals.claim_oldest(conn, mission_id=mid, now=NOW, freshness_bars=None)

    conn.execute("BEGIN")
    signals.consume_in_tx(conn, sid, mission_id=mid, now=NOW)
    assert missions.finish_system_filtered_in_tx(conn, mid, None, [], NOW)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO signals (plugin,content_hash,pair,timeframe,bar_ts,kind,"
                     "payload_json,status,created_at) VALUES ('bad','x','USDJPY','1h',"
                     "'not-a-date','signal','{}','oops','bad')")
    conn.rollback()

    assert conn.execute("SELECT status FROM signals WHERE id=?", (sid,)
                        ).fetchone()["status"] == "claimed"
    assert conn.execute("SELECT status FROM missions WHERE id=?", (mid,)
                        ).fetchone()["status"] == "running"


def test_producer_daily_signal_max_deduplicates_strategy_identity_and_pairs():
    strategies = [
        SimpleNamespace(name="fifteen", content_hash="a", kind="strategy",
                        pairs=("USDJPY", "EURUSD", "XAUUSD"), timeframe="15m"),
        SimpleNamespace(name="fifteen", content_hash="a", kind="strategy",
                        pairs=("USDJPY",), timeframe="15m"),
        SimpleNamespace(name="hourly", content_hash="b", kind="strategy",
                        pairs=("EURUSD",), timeframe="1h"),
        SimpleNamespace(name="reference", content_hash="c", kind="signal",
                        pairs=("USDJPY",), timeframe="15m"),
    ]
    assert signals.producer_daily_signal_max(strategies, ("USDJPY", "EURUSD")) == 216


def test_human_aggregate_separates_cleanup_from_abandoned_counts(tmp_path):
    conn = _conn(tmp_path)
    eligible = _add(conn, bar_ts=NOW, content_hash="eligible")
    cleanup = _add(conn, bar_ts=NOW - timedelta(hours=4), kind="signal",
                   content_hash="reference")
    mid = _mid(conn)
    claimed = signals.claim_oldest(conn, mission_id=mid, now=NOW,
                                   freshness_bars=None)
    signals.consume(conn, claimed["id"], mission_id=mid, now=NOW)
    conn.execute(
        "INSERT INTO signal_decisions (mission_id,signal_id,trade_intent_id,"
        "decision,actor,reject_code,decided_at) VALUES (?,?,NULL,'reject',"
        "'system','econ_window',?)", (mid, eligible, NOW.isoformat()))
    conn.commit()
    signals.expire_stale(conn, now=NOW, freshness_bars=1)

    report = signals.human_signal_aggregates(
        conn, since=NOW - timedelta(days=1), until=NOW + timedelta(days=1))
    assert report["decisions"] == [{
        "plugin": "p.py", "decision": "reject", "actor": "system",
        "reject_code": "econ_window", "count": 1}]
    assert report["abandoned"] == {}
    assert report["cleanup"] == 1


def test_recent_filters_by_pair_and_bar_ts_since(tmp_path):
    """recent() は bar_ts を鮮度軸に使う (claim/freshness/staleness と同じ
    時間軸)。created_at (格納時刻) が新しくても bar_ts が古ければ「recent」
    には含めない — 取引 loop に古いバー由来のシグナルを「最近」として
    見せない (advisor 判断)。"""
    conn = _conn(tmp_path)
    old_bar = _add(conn, bar_ts=datetime(2026, 8, 1, 0, 0, tzinfo=timezone.utc),
                   content_hash="old", pair="USDJPY", now=NOW)
    new_bar = _add(conn, bar_ts=datetime(2026, 8, 3, 11, 0, tzinfo=timezone.utc),
                   content_hash="new", pair="USDJPY", now=NOW)
    other_pair = _add(conn, bar_ts=datetime(2026, 8, 3, 11, 0,
                                            tzinfo=timezone.utc),
                      content_hash="other", pair="EURUSD", now=NOW)

    since = datetime(2026, 8, 2, 0, 0, tzinfo=timezone.utc)
    rows = signals.recent(conn, "USDJPY", since=since)
    ids = {r["id"] for r in rows}
    assert ids == {new_bar}
    assert old_bar not in ids
    assert other_pair not in ids


# ---------------------------------------------------------------------
# fix round 1 F1 (codex/sonnet 一致 Important): add() が bar_ts を検証
# せず、不正値が不死身 pending になる。
# ---------------------------------------------------------------------
def test_add_rejects_unparseable_bar_ts(tmp_path):
    conn = _conn(tmp_path)
    with pytest.raises(ValueError, match="bar_ts is not a valid"):
        signals.add(conn, plugin="p.py", content_hash="h", pair="USDJPY",
                    timeframe="1h", bar_ts="not-a-date", kind="signal",
                    payload={}, now=NOW)
    assert conn.execute(
        "SELECT COUNT(*) c FROM signals").fetchone()["c"] == 0


def test_add_rejects_naive_bar_ts(tmp_path):
    """F2: naive な bar_ts は SQLite が黙って UTC 扱いし、時差分ズレて
    鮮度・lease 判定が誤動作する — F1 と同じ関数で拒否する。"""
    conn = _conn(tmp_path)
    naive_bar_ts = datetime(2026, 8, 3, 12, 0).isoformat()  # tz 無し
    with pytest.raises(ValueError, match="bar_ts is naive"):
        signals.add(conn, plugin="p.py", content_hash="h", pair="USDJPY",
                    timeframe="1h", bar_ts=naive_bar_ts, kind="signal",
                    payload={}, now=NOW)
    assert conn.execute(
        "SELECT COUNT(*) c FROM signals").fetchone()["c"] == 0


# ---------------------------------------------------------------------
# fix round 1 F2 (codex Important): naive now/since が SQLite に黙って
# UTC として解釈され、鮮度/lease 判定が時差分ズレる。SQL 内で日時比較を
# 行う公開関数の入口ですべて拒否することをピンする。
#
# Task 13 注記: 以下の claim_oldest(mission_id=1, now=NAIVE_NOW, ...) は
# _require_aware(now, ...) が UPDATE 文の実行前に例外を送出するため、
# claimed_by_mission_id への書き込みは一切発生しない。よってダミー整数 1
# のままで FK の影響を受けず、変更不要。
# ---------------------------------------------------------------------
NAIVE_NOW = datetime(2026, 8, 3, 12, 0)  # tz 無し


def test_naive_now_rejected_across_sql_comparison_functions(tmp_path):
    conn = _conn(tmp_path)

    with pytest.raises(ValueError, match="now is naive"):
        signals.add(conn, plugin="p.py", content_hash="h", pair="USDJPY",
                    timeframe="1h", bar_ts=_iso(NOW), kind="signal",
                    payload={}, now=NAIVE_NOW)
    with pytest.raises(ValueError, match="now is naive"):
        signals.claim_oldest(conn, mission_id=1, now=NAIVE_NOW,
                             freshness_bars=None)
    with pytest.raises(ValueError, match="now is naive"):
        signals.expire_stale(conn, now=NAIVE_NOW, freshness_bars=2)
    with pytest.raises(ValueError, match="now is naive"):
        signals.reclaim_expired(conn, now=NAIVE_NOW, lease_min=15,
                                max_requeue=2)
    with pytest.raises(ValueError, match="since is naive"):
        signals.recent(conn, "USDJPY", since=NAIVE_NOW)

    # どの呼び出しも DB に副作用を残していない (fail closed)
    assert conn.execute(
        "SELECT COUNT(*) c FROM signals").fetchone()["c"] == 0


# ---------------------------------------------------------------------
# fix round 1 F3 (sonnet 変異生存): reclaim_expired の status='claimed'
# フィルタを外す変異が既存テスト全 green で生存した。consume() は
# claimed_at をクリアしない設計 (監査情報として残す) のため、consumed 行
# の claimed_at を backdate しても reclaim_expired が触れないことを直接
# ピンする (consume() の動作は変更しない)。
# ---------------------------------------------------------------------
def test_reclaim_expired_does_not_touch_consumed_rows(tmp_path):
    conn = _conn(tmp_path)
    sid = _add(conn, bar_ts=NOW)
    m1 = _mid(conn)
    signals.claim_oldest(conn, mission_id=m1, now=NOW, freshness_bars=None)
    signals.consume(conn, sid, mission_id=m1, now=NOW)

    old_claimed_at = NOW - timedelta(hours=5)  # lease (15min) を大きく超過
    conn.execute("UPDATE signals SET claimed_at=? WHERE id=?",
                (old_claimed_at.isoformat(), sid))
    conn.commit()

    result = signals.reclaim_expired(conn, now=NOW, lease_min=15,
                                     max_requeue=2)
    assert result == []  # consumed 行は対象外なので何も回収されない

    row = conn.execute(
        "SELECT status, claimed_by_mission_id, requeue_count "
        "FROM signals WHERE id=?", (sid,)).fetchone()
    assert row["status"] == "consumed"  # pending に戻っていない
    assert row["claimed_by_mission_id"] == m1  # 監査情報は残る (仕様どおり)
    assert row["requeue_count"] == 0


# ---------------------------------------------------------------------
# fix round 2 F5 (再レビュー変異生存): _validate_bar_ts の層 3 (SQLite
# 受理性チェック) を削除する変異が既存 24 テスト全 green で生存した。
# "+0000" (コロン無しオフセット) は Python fromisoformat は tz-aware
# として受理する (層1・層2 を通過) が、SQLite の datetime() は NULL を
# 返す — 層 3 だけが防ぐ実在の入力。
# ---------------------------------------------------------------------
def test_add_rejects_bar_ts_python_parseable_but_sqlite_null(tmp_path):
    conn = _conn(tmp_path)
    bar_ts = "2026-08-03T12:00:00+0000"  # tz-aware だが SQLite が NULL を返す形式
    with pytest.raises(ValueError, match="not accepted by SQLite"):
        signals.add(conn, plugin="p.py", content_hash="h", pair="USDJPY",
                    timeframe="1h", bar_ts=bar_ts, kind="signal",
                    payload={}, now=NOW)
    assert conn.execute(
        "SELECT COUNT(*) c FROM signals").fetchone()["c"] == 0


# ---------------------------------------------------------------------
# 最古 1 件の定義: bar_ts を時刻として比較し、同時刻は id の小さい方。
# 鮮度の境界は fresh_until ちょうどまで claim できる。
# ---------------------------------------------------------------------
def test_claim_oldest_breaks_bar_ts_tie_by_lower_id(tmp_path):
    conn = _conn(tmp_path)
    bar = datetime(2026, 8, 3, 10, 0, tzinfo=timezone.utc)
    first = _add(conn, bar_ts=bar, content_hash="first")
    second = _add(conn, bar_ts=bar, content_hash="second")
    assert first < second

    claimed = signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                                   freshness_bars=3)

    assert claimed["id"] == first


def test_claim_oldest_compares_bar_ts_as_instants_across_utc_offsets(tmp_path):
    """+09:00 表記の 19:00 (= 10:00Z) は 10:30Z より古い。文字列順でも
    id 順でも 10:30Z が先に来る並びにしておく。"""
    conn = _conn(tmp_path)
    utc_1030 = _add(conn, bar_ts=datetime(2026, 8, 3, 10, 30, tzinfo=timezone.utc),
                    content_hash="utc")
    jst_1900 = _add(conn, bar_ts=datetime(2026, 8, 3, 19, 0,
                                          tzinfo=timezone(timedelta(hours=9))),
                    content_hash="jst")
    assert utc_1030 < jst_1900

    claimed = signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                                   freshness_bars=3)

    assert claimed["id"] == jst_1900


def test_freshness_window_requires_int_freshness_bars(tmp_path):
    """settings.plugin.signal_freshness_bars は int 必須 (config.py
    `Field(ge=1)`) なので `freshness_window` に None を渡す経路は本番に
    存在しない。`freshness_window` は int 専用の算術のみを行い、None を
    渡すと失敗することをピンする。"""
    bar = datetime(2026, 8, 3, 10, 0, tzinfo=timezone.utc)
    with pytest.raises(TypeError):
        signals.freshness_window("1h", bar.isoformat(), None)


def test_claim_oldest_accepts_row_exactly_at_fresh_until_and_not_after(tmp_path):
    conn = _conn(tmp_path)
    bar = datetime(2026, 8, 3, 10, 0, tzinfo=timezone.utc)
    sid = _add(conn, bar_ts=bar)
    _, fresh_until = signals.freshness_window("1h", bar.isoformat(), 2)
    assert fresh_until == NOW.isoformat()

    assert signals.claim_oldest(conn, mission_id=_mid(conn),
                                now=NOW + timedelta(seconds=1),
                                freshness_bars=2) is None
    claimed = signals.claim_oldest(conn, mission_id=_mid(conn), now=NOW,
                                   freshness_bars=2)
    assert claimed["id"] == sid


@pytest.mark.parametrize("timeframe,bars", [("15m", 96), ("1h", 24), ("4h", 6),
                                            ("1d", 1)])
def test_producer_daily_signal_max_formula_per_timeframe(timeframe, bars):
    strategy = SimpleNamespace(name="s", content_hash="h", kind="strategy",
                               pairs=("USDJPY", "EURUSD", "GBPUSD"),
                               timeframe=timeframe)
    assert signals.producer_daily_signal_max(
        [strategy], ("USDJPY", "EURUSD")) == 2 * bars
    assert signals.producer_daily_signal_max(
        [strategy, strategy], ("USDJPY", "EURUSD")) == 2 * bars


def test_producer_daily_signal_max_counts_a_new_hash_as_a_new_identity():
    old = SimpleNamespace(name="s", content_hash="h1", kind="strategy",
                          pairs=("USDJPY",), timeframe="1h")
    new = SimpleNamespace(name="s", content_hash="h2", kind="strategy",
                          pairs=("USDJPY",), timeframe="1h")
    other = SimpleNamespace(name="t", content_hash="h1", kind="strategy",
                            pairs=("USDJPY",), timeframe="1h")
    assert signals.producer_daily_signal_max([old, new], ("USDJPY",)) == 48
    assert signals.producer_daily_signal_max([old, other], ("USDJPY",)) == 48
    assert signals.producer_daily_signal_max([], ("USDJPY",)) == 0


def test_reference_kind_with_a_contract_version_is_still_cleaned_up(tmp_path):
    conn = _conn(tmp_path)
    sid = _add(conn, bar_ts=NOW - timedelta(hours=4), kind="signal",
               content_hash="ref")
    conn.execute("UPDATE signals SET contract_version='executable_v1' WHERE id=?",
                 (sid,))
    conn.commit()
    assert signals.pending_exists(conn, now=NOW, freshness_bars=None) is False
    signals.expire_stale(conn, now=NOW, freshness_bars=1)
    assert conn.execute("SELECT abandon_reason FROM signals WHERE id=?", (sid,)
                        ).fetchone()[0] == "ineligible_cleanup"


def test_cleanup_rows_decisions_are_not_in_the_decision_population(tmp_path):
    conn = _conn(tmp_path)
    legacy = _add(conn, bar_ts=NOW, content_hash="legacy")
    conn.execute("UPDATE signals SET contract_version=NULL WHERE id=?", (legacy,))
    mid = _mid(conn)
    conn.execute(
        "INSERT INTO signal_decisions (mission_id,signal_id,trade_intent_id,"
        "decision,actor,reject_code,decided_at) VALUES (?,?,NULL,'reject',"
        "'system','econ_window',?)", (mid, legacy, NOW.isoformat()))
    conn.commit()
    report = signals.human_signal_aggregates(
        conn, since=NOW - timedelta(days=1), until=NOW + timedelta(days=1))
    assert report["decisions"] == []


def test_consume_wrapper_commits_so_a_later_rollback_keeps_it(tmp_path):
    conn = _conn(tmp_path)
    sid = _add(conn, bar_ts=NOW, content_hash="x")
    mid = _mid(conn)
    signals.claim_oldest(conn, mission_id=mid, now=NOW, freshness_bars=None)
    signals.consume(conn, sid, mission_id=mid, now=NOW)
    conn.rollback()
    assert conn.execute("SELECT status FROM signals WHERE id=?", (sid,)
                        ).fetchone()[0] == "consumed"


def test_a_decided_bar_does_not_stop_a_plugin_that_only_informs(tmp_path):
    """同じ名前の plugin が、採否を伴わない kind='signal' に変わった場合。"""
    conn = connect(tmp_path / "informs.db")
    init_db(conn)
    key = {"plugin": "sig", "pair": "USDJPY", "timeframe": "1h",
           "bar_ts": "2026-07-22T12:00:00+00:00", "payload": {},
           "now": datetime(2026, 7, 22, 13, 1, tzinfo=timezone.utc)}
    first = signals.add(conn, content_hash="old", kind="strategy", **key)
    conn.execute("UPDATE signals SET status='consumed' WHERE id=?", (first,))
    conn.commit()
    assert signals.add(conn, content_hash="new", kind="strategy", **key) is None
    assert signals.add(conn, content_hash="new", kind="signal", **key) is not None
